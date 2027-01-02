"""Reaper and ``delete_tree`` behaviour (#402 Steps 1-2).

Every test is in-memory or a tiny tree under ``tmp_path``; nothing touches the
real ``/tmp/rootcoz`` and nothing sleeps for more than 1 s.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from rootcoz.temp_paths import (
    ABANDON,
    CleanupOutcome,
    PathState,
    PathStateUnknown,
    cleanup_off_loop,
    cleanup_path_off_loop,
    delete_marker,
    delete_tree,
    is_private_owned_dir,
    is_rename_safe_parent,
    reusable_path_lock,
)
from rootcoz.temp_paths import logger as reaper_logger

try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX platforms
    resource = None  # type: ignore[assignment]


async def _tick_until(coro_done: asyncio.Future[object], interval: float = 0.01) -> int:
    """Count loop ticks while ``coro_done`` is pending."""
    ticks = 0
    while not coro_done.done():
        await asyncio.sleep(interval)
        ticks += 1
    return ticks


def _fail_unlink_of(names: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    real_unlink = os.unlink

    def unlink(name, *args, **kwargs):
        if os.path.basename(os.fspath(name)) in names:
            raise PermissionError(errno.EACCES, "denied", str(name))
        return real_unlink(name, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)


def _cleanup_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]


def _abandoning_reap_graph(job_id: str, workspace: Path) -> object:
    return ABANDON


@contextmanager
def _builder_holding(path: Path) -> Iterator[None]:
    """Hold ``path``'s workspace install lock in another thread, as a builder does."""
    from concurrent.futures import ThreadPoolExecutor

    from rootcoz.temp_paths import workspace_lock

    entered, release = threading.Event(), threading.Event()

    def build() -> None:
        with workspace_lock(path.resolve()):
            entered.set()
            assert release.wait(3)

    with ThreadPoolExecutor(max_workers=1) as pool:
        builder = pool.submit(build)
        assert entered.wait(2)
        try:
            yield
        finally:
            release.set()
        builder.result(timeout=2)


# -- Step 1: one reaper, off the loop -------------------------------------


async def test_cleanup_steps_run_off_loop_and_in_order() -> None:
    """Steps execute sequentially on the reaper worker thread, never on the loop."""
    seen_threads: list[str] = []
    order: list[int] = []

    def record(idx: int) -> None:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        seen_threads.append(threading.current_thread().name)
        order.append(idx)

    await cleanup_off_loop("job-1", *(partial(record, i) for i in range(4)))

    assert order == [0, 1, 2, 3]
    assert set(seen_threads) == {"rootcoz-reaper_0"}


async def test_a_failing_step_does_not_lose_the_rest_and_scrubs_secrets(caplog) -> None:
    """Failing steps neither stop subsequent steps nor leak URLs; non-errno logs call site."""
    ran: list[str] = []
    secret = "https://x-token-auth:s3cr3t@example.com/repo"  # pragma: allowlist secret

    def boom() -> None:
        raise OSError(errno.EACCES, f"cannot remove {secret}")

    def _exploding_step() -> None:
        raise RuntimeError("nothing an errno could explain")

    await cleanup_off_loop(
        "job-1",
        lambda: ran.append("first"),
        boom,
        _exploding_step,
        lambda: ran.append("last"),
    )

    assert ran == ["first", "last"]
    log = caplog.text
    assert "cleanup_failed what=job-1 step=boom error=PermissionError errno=13" in log
    assert "_exploding_step" in log and "temp_paths.py:" in log
    assert "example.com" not in log
    assert "s3cr3t" not in log


async def test_a_cancelled_caller_loses_neither_the_delete_nor_the_session_revoke() -> (
    None
):
    """Post-cancel ordering: the delete is shielded, and so is the revoke after it."""
    submitted = threading.Event()
    deleted = threading.Event()
    session_calls: list[str] = []

    def slow_delete() -> None:
        submitted.set()
        time.sleep(0.3)
        deleted.set()

    async def fake_cleanup_ai_session(auth_header: str) -> None:
        session_calls.append(auth_header)

    async def body() -> None:
        try:
            await asyncio.sleep(10)
        finally:
            try:
                await cleanup_off_loop("job-1", slow_delete)
            finally:
                await asyncio.shield(
                    asyncio.create_task(fake_cleanup_ai_session("Bearer token"))
                )

    task = asyncio.create_task(body())
    await asyncio.sleep(0.05)
    task.cancel()
    assert await asyncio.to_thread(submitted.wait, 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)

    assert await asyncio.to_thread(deleted.wait, 1)
    for _ in range(100):
        if session_calls:
            break
        await asyncio.sleep(0.01)
    assert session_calls == ["Bearer token"]


# -- Steps 1-2: per-path lock and the partial-delete marker ---------------


async def test_create_waits_for_a_queued_delete_of_the_same_path(tmp_path) -> None:
    path = tmp_path / "chat-job" / "alice"
    (path / "repo").mkdir(parents=True)
    (path / "repo" / "file.txt").write_text("x" * 10)

    started = time.monotonic()
    delete_task = asyncio.create_task(
        cleanup_path_off_loop("job-1", path, partial(time.sleep, 0.3))
    )
    await asyncio.sleep(0.05)
    async with reusable_path_lock("job-1", path):
        waited = time.monotonic() - started
        tree_visible = path.exists()
    await delete_task

    assert waited >= 0.25, "the creator did not wait for the queued delete"
    assert tree_visible is False, "the creator saw a half-deleted tree"
    assert not path.exists()


async def test_marker_outside_the_tree_decides_recreation(tmp_path) -> None:
    path = tmp_path / "chat-job" / "alice"
    path.mkdir(parents=True)
    (path / "session.json").write_text("live session")

    async with reusable_path_lock("job-1", path):
        pass
    assert (path / "session.json").read_text() == "live session"

    marker = delete_marker(path)
    assert marker.parent == path.parent
    assert marker.name == f".{path.name}.rootcoz-deleting"
    marker.write_text("")
    async with reusable_path_lock("job-1", path):
        assert not path.exists()
    assert not marker.exists()


async def test_a_failed_reusable_delete_leaves_the_marker(
    tmp_path, monkeypatch
) -> None:
    """A delete that dies mid-tree keeps the marker, so the next create re-clones."""
    path = tmp_path / "chat-job" / "alice"
    (path / "repo").mkdir(parents=True)
    (path / "repo" / "keep.txt").write_text("stuck")
    (path / "repo" / "gone.txt").write_text("x" * 10)
    _fail_unlink_of({"keep.txt"}, monkeypatch)

    await cleanup_path_off_loop("job-1", path)

    assert delete_marker(path).exists()
    assert not (path / "repo" / "gone.txt").exists()

    monkeypatch.undo()
    async with reusable_path_lock("job-1", path):
        assert not path.exists()
    assert not delete_marker(path).exists()


async def test_path_lock_evicts_idle_entries_and_preserves_pending_waiters(
    tmp_path,
) -> None:
    """Idle lock entries are dropped; held or waiter-referenced entries survive handoff."""
    from rootcoz import temp_paths

    held_path = tmp_path / "busy"
    held_key, held = temp_paths._lock_for(held_path)
    await held.lock.acquire()
    try:
        for i in range(512):
            key, entry = temp_paths._lock_for(tmp_path / f"chat-{i}")
            temp_paths._drop_lock(key, entry)
        assert len(temp_paths._path_locks) == 1
        assert temp_paths._path_locks[os.path.realpath(held_path)] is held

        waiter_key, queued = temp_paths._lock_for(held_path)
        assert queued is held
        waiter = asyncio.create_task(held.lock.acquire())
        await asyncio.sleep(0.01)

        temp_paths._release_path_lock(held_key, held)
        assert temp_paths._path_locks[held_key] is held
        await waiter
        assert temp_paths._path_locks[held_key] is held
        temp_paths._release_path_lock(waiter_key, queued)
        assert held_key not in temp_paths._path_locks
    finally:
        if held.lock.locked():
            held.lock.release()
        temp_paths._path_locks.clear()


async def test_a_cancelled_waiter_does_not_leak_its_path_lock(tmp_path) -> None:
    """A waiter cancelled before acquiring the lock still drops its reference."""
    from rootcoz import temp_paths

    path = tmp_path / "chat-job" / "alice"
    (path / "repo").mkdir(parents=True)
    key = os.path.realpath(path)
    gate = threading.Event()

    holder = asyncio.create_task(
        cleanup_path_off_loop("job-cancel", path, partial(gate.wait, 5))
    )
    try:
        for _ in range(200):
            entry = temp_paths._path_locks.get(key)
            if entry is not None and entry.lock.locked():
                break
            await asyncio.sleep(0.01)
        waiter = asyncio.create_task(cleanup_path_off_loop("job-cancel", path))
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    finally:
        gate.set()
    await holder

    assert key not in temp_paths._path_locks


async def test_a_queued_waiter_keeps_its_lock_across_the_handoff(tmp_path) -> None:
    """Delete then create of one path: same lock object, no overlap under map churn."""
    from rootcoz import temp_paths

    path = tmp_path / "chat-job" / "alice"
    (path / "repo").mkdir(parents=True)
    (path / "repo" / "file.txt").write_text("x")
    key = os.path.realpath(path)
    gate = threading.Event()
    same_lock: list[bool] = []
    overlapped: list[bool] = []

    holder = asyncio.create_task(
        cleanup_path_off_loop("job-1", path, partial(gate.wait, 5))
    )
    entry = None
    for _ in range(200):
        entry = temp_paths._path_locks.get(key)
        if entry is not None and entry.lock.locked():
            break
        await asyncio.sleep(0.01)
    assert entry is not None
    held_lock = entry.lock

    async def creator() -> None:
        async with reusable_path_lock("job-1", path):
            same_lock.append(temp_paths._path_locks[key].lock is held_lock)
            overlapped.append(path.exists())

    waiter = asyncio.create_task(creator())
    try:
        await asyncio.sleep(0.05)
        for i in range(512):
            other_key, other = temp_paths._lock_for(tmp_path / f"chat-{i}")
            temp_paths._drop_lock(other_key, other)
        assert temp_paths._path_locks[key].lock is held_lock
    finally:
        gate.set()
    await asyncio.gather(holder, waiter)

    assert same_lock == [True]
    assert overlapped == [False]
    assert key not in temp_paths._path_locks


async def test_an_abandoned_step_keeps_the_unrelated_always_steps() -> None:
    """ABANDON protects the builder's tree, not every other path in the job."""
    ran: list[str] = []

    await cleanup_off_loop(
        "job-always",
        lambda: ABANDON,
        lambda: ran.append("repo_manager.cleanup"),
        always=(lambda: ran.append("source.cleanup"),),
    )

    assert ran == ["source.cleanup"]


async def test_two_steps_do_not_swallow_each_other_in_the_log(caplog) -> None:
    """Per-step results are formatted before logging so DuplicateFilter keeps both."""
    from simple_logger.logger import DuplicateFilter

    def boom() -> None:
        raise OSError(errno.EACCES, "denied")

    def bang() -> None:
        raise OSError(errno.EACCES, "denied")

    keeper = DuplicateFilter()
    reaper_logger.addFilter(keeper)
    try:
        with caplog.at_level(logging.INFO):
            await cleanup_off_loop(
                "job-dedupe", boom, bang, lambda: (10, 1), lambda: (20, 2)
            )
    finally:
        reaper_logger.removeFilter(keeper)

    assert "step=boom" in caplog.text and "step=bang" in caplog.text
    assert "reclaimed=10" in caplog.text and "reclaimed=20" in caplog.text


# -- Step 2: delete_tree ---------------------------------------------------


def test_delete_tree_reports_size_entries_and_clean_noop(tmp_path, caplog) -> None:
    assert delete_tree(tmp_path / "never-existed") == (0, 0, 0)

    root = tmp_path / "tree"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "file.bin").write_text("x" * 200)
    (root / "top.txt").write_text("y" * 50)

    assert delete_tree(root) == (250, 5, 0)
    assert not root.exists()
    assert caplog.records == []


def test_delete_tree_never_follows_a_symlink_out_of_the_root(tmp_path) -> None:
    root = tmp_path / "tree"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "keep.txt").write_text("keep me")
    (root / "link").symlink_to(outside)
    (root / "file.txt").write_text("hello")

    delete_tree(root)

    assert (outside / "keep.txt").read_text() == "keep me"
    assert not root.exists()


def test_delete_tree_unlinks_a_symlinked_root_without_its_target(tmp_path) -> None:
    """A symlinked workspace root is the link's problem, not its target's."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep me")
    link = tmp_path / "workspace"
    link.symlink_to(outside)

    nbytes, entries, failed = delete_tree(link)

    assert (outside / "keep.txt").read_text() == "keep me"
    assert not link.is_symlink()
    assert (nbytes, entries, failed) == (len(os.fspath(outside)), 1, 0)


def test_a_directory_swapped_for_a_symlink_is_not_followed(
    tmp_path, monkeypatch, caplog
) -> None:
    """Check-then-use: a dir replaced by a link mid-walk must not redirect the walk."""
    root = tmp_path / "tree"
    victim = root / "victim"
    victim.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep me")
    real_open = os.open
    swapped: list[str] = []

    def swapping_open(name, flags, *args, **kwargs):
        if not swapped and os.fspath(name) == victim.name:
            swapped.append(victim.name)
            victim.rmdir()
            victim.symlink_to(outside)
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)
    delete_tree(root)
    monkeypatch.undo()

    assert swapped == [victim.name]
    assert (outside / "keep.txt").read_text() == "keep me"
    assert victim.is_symlink()
    assert any(f"errno={code}" in caplog.text for code in (errno.ENOTDIR, errno.ELOOP))

    delete_tree(root)
    assert not root.exists()
    assert (outside / "keep.txt").read_text() == "keep me"


def test_a_file_that_vanished_mid_walk_is_not_reported_as_undeleted(
    tmp_path, monkeypatch, caplog
) -> None:
    """A live agent deleting in its own workspace is not a failed reaper."""
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "gone.txt").write_text("x")
    real_unlink = os.unlink

    def unlink(name, *args, **kwargs):
        if os.path.basename(os.fspath(name)) == "gone.txt":
            real_unlink(name, *args, **kwargs)
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", name)
        return real_unlink(name, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    nbytes, entries, failed = delete_tree(root)
    monkeypatch.undo()

    assert not root.exists()
    assert (nbytes, entries, failed) == (0, 2, 0)
    reaper_logger.info("capture control reached caplog")
    assert "capture control reached caplog" in caplog.text
    assert "paths not deleted" not in caplog.text


@pytest.mark.parametrize("failure_stage", ["open", "scandir"])
def test_unreadable_or_unscannable_dir_does_not_abandon_the_tree(
    tmp_path, monkeypatch, caplog, failure_stage: str
) -> None:
    """An unreadable or unscannable directory still allows siblings to be deleted."""
    root = tmp_path / "tree"
    poisoned = root / "poisoned"
    poisoned.mkdir(parents=True)
    (poisoned / "stuck.txt").write_text("z")
    sibling = root / "sibling"
    sibling.mkdir()
    (sibling / "file.txt").write_text("x" * 100)

    if failure_stage == "open":
        real_open = os.open

        def open_dir(name, flags, *args, **kwargs):
            if os.fspath(name) == poisoned.name:
                raise PermissionError(errno.EACCES, "denied", str(name))
            return real_open(name, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_dir)
        expected_errno = errno.EACCES
    else:
        real_scandir = os.scandir
        poisoned_id = (poisoned.stat().st_dev, poisoned.stat().st_ino)

        def scandir(target):
            if isinstance(target, int):
                st = os.fstat(target)
                if (st.st_dev, st.st_ino) == poisoned_id:
                    raise OSError(errno.EIO, "cannot scan")
            return real_scandir(target)

        monkeypatch.setattr(os, "scandir", scandir)
        expected_errno = errno.EIO

    nbytes, entries, failed = delete_tree(root)
    monkeypatch.undo()

    assert not sibling.exists()
    assert (poisoned / "stuck.txt").exists()
    assert (nbytes, entries) == (100, 2)
    assert failed
    assert caplog.text.count(f"errno={expected_errno}") == 1
    assert "1 directory not descended" in caplog.text


@pytest.mark.parametrize(
    ("layout", "stuck_names", "expected_reclaimed", "expected_failed"),
    [
        pytest.param(
            {"good/file.txt": "x" * 100, "stuck.txt": "y" * 7},
            {"stuck.txt"},
            (100, 2),
            2,
            id="distinct-errnos-exclude-stuck-from-reclaimed",
        ),
        pytest.param(
            {"stuck-a.txt": "a", "stuck-b.txt": "b"},
            {"stuck-a.txt", "stuck-b.txt"},
            (0, 0),
            3,
            id="repeated-errnos-counted-once",
        ),
        pytest.param(
            {"a/b/c/stuck.txt": "x"},
            {"stuck.txt"},
            (0, 0),
            2,
            id="nested-ancestors-collapse-to-deepest-dir",
        ),
    ],
)
def test_failed_deletes_emit_one_aggregated_warning_per_walk(
    tmp_path,
    monkeypatch,
    caplog,
    layout: dict[str, str],
    stuck_names: set[str],
    expected_reclaimed: tuple[int, int],
    expected_failed: int,
) -> None:
    """Partial failures count only reclaimed entries and emit a single summary warning."""
    root = tmp_path / "tree"
    for rel, content in layout.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _fail_unlink_of(stuck_names, monkeypatch)

    nbytes, entries, failed = delete_tree(root)
    monkeypatch.undo()

    assert (nbytes, entries) == expected_reclaimed
    assert failed == expected_failed
    warnings = _cleanup_warnings(caplog)
    assert len(warnings) == 1, warnings
    assert f"errno={errno.EACCES}" in warnings[0]
    assert f"errno={errno.ENOTEMPTY}" in warnings[0]


# -- Analysis & chat abandon / recovery -----------------------------------


async def test_an_abandoning_graph_step_skips_repo_manager_and_tree_delete(
    tmp_path, monkeypatch, caplog
) -> None:
    """The analysis caller keeps ``repo_manager.cleanup`` behind an abandon signal."""
    from rootcoz import temp_paths
    from rootcoz.engine import graft

    workspace = tmp_path / "workspace"
    (workspace / "repo").mkdir(parents=True)
    (workspace / "repo" / "file.txt").write_text("x")
    deleted: list[Path] = []
    repo_calls: list[str] = []
    monkeypatch.setattr(
        temp_paths, "delete_tree", lambda path: deleted.append(path) or (0, 0)
    )
    monkeypatch.setattr(graft, "reap_graph", _abandoning_reap_graph)

    def repo_cleanup() -> None:
        repo_calls.append("repo_manager.cleanup")

    await cleanup_off_loop(
        "job-abandon", partial(graft.reap_graph, "job-abandon", workspace), repo_cleanup
    )
    await cleanup_path_off_loop(
        "job-abandon",
        workspace,
        partial(graft.reap_graph, "job-abandon", workspace),
        repo_cleanup,
    )

    assert deleted == []
    assert repo_calls == []
    assert workspace.exists()
    assert (
        "cleanup_abandoned what=job-abandon step=_abandoning_reap_graph" in caplog.text
    )


@pytest.mark.parametrize("clear", ["repos", "workspace"])
async def test_the_chat_clear_path_abandons_without_deleting(
    tmp_path, monkeypatch, clear
) -> None:
    """Both chat clear steps return ABANDON, so the queued tree delete is skipped."""
    from rootcoz import temp_paths
    from rootcoz.engine import chat, graft

    workspace = tmp_path / "chat-job"
    (workspace / "repo").mkdir(parents=True)
    (workspace / "repo" / "file.txt").write_text("x")
    deleted: list[Path] = []
    monkeypatch.setattr(
        temp_paths, "delete_tree", lambda path: deleted.append(path) or (0, 0)
    )
    monkeypatch.setattr(graft, "reap_graph", _abandoning_reap_graph)
    monkeypatch.setattr(chat, "get_chat_workspace", lambda *args, **kwargs: workspace)
    step = chat.cleanup_chat_repos if clear == "repos" else chat.cleanup_chat_workspace

    assert step("job-abandon") is ABANDON
    await cleanup_path_off_loop("job-abandon", workspace, partial(step, "job-abandon"))

    assert deleted == []
    assert workspace.exists()
    assert delete_marker(workspace).exists()


async def test_the_normal_path_deletes_and_clearing_missing_chat_is_clean_noop(
    tmp_path, caplog
) -> None:
    """Normal delete logs reclaimed bytes; clearing a never-created chat is a clean noop."""
    path = tmp_path / "chat-job"
    (path / "repo").mkdir(parents=True)
    (path / "repo" / "file.txt").write_text("x" * 10)

    def graph() -> tuple[int, int]:
        return (10, 1)

    with caplog.at_level(logging.INFO):
        await cleanup_path_off_loop("job-normal", path, graph)

    assert not path.exists()
    assert "cleanup what=job-normal step=graph reclaimed=10" in caplog.text
    assert not delete_marker(path).exists()

    never_created = tmp_path / "chat-job-never" / "alice"
    outcome = await cleanup_path_off_loop("job-never", never_created)
    assert outcome is CleanupOutcome.CLEAN
    assert "could not write the delete marker" not in caplog.text
    assert not never_created.parent.exists()


async def test_recovery_refuses_while_builder_holds_lock_then_reaps_tree_and_graph(
    tmp_path, monkeypatch
) -> None:
    """Active builder blocks recovery and keeps marker; after release, tree + graph are reaped."""
    from rootcoz import temp_paths
    from rootcoz.engine import graft
    from rootcoz.engine.graft import _root

    path = tmp_path / "chat-job" / "alice"
    (path / "repo").mkdir(parents=True)
    (path / "repo" / "file.txt").write_text("x")
    graph = _root(path)
    (graph / "snapshot").mkdir(parents=True)
    (graph / "snapshot" / "source.py").write_text("x")
    monkeypatch.setattr(graft, "graph_lock_seconds", lambda: 0.05)

    # An abandoned cleanup leaves the marker behind.
    with monkeypatch.context() as mp:
        mp.setattr(graft, "reap_graph", _abandoning_reap_graph)
        await cleanup_path_off_loop(
            "job-recover", path, partial(graft.reap_graph, "job-recover", path)
        )
    assert path.exists() and delete_marker(path).exists()

    # While a builder holds the lock, recovery refuses and does not delete.
    with _builder_holding(path):
        with pytest.raises(PathStateUnknown):
            async with reusable_path_lock("job-recover", path):
                pytest.fail("a live builder's tree was handed to the caller")
        assert temp_paths.reap_reusable_path("job-recover", path) is ABANDON
        assert path.exists() and delete_marker(path).exists()

    # Once released, recovery reaps both the workspace and its sibling graph tree.
    async with reusable_path_lock("job-recover", path) as state:
        assert state is PathState.NOT_REUSABLE
        assert not path.exists()
    assert not graph.exists()
    assert not delete_marker(path).exists()


async def test_chat_workspace_recovery_handles_clean_and_partial_deletes(
    tmp_path, monkeypatch, caplog
) -> None:
    """Clean recovery yields NOT_REUSABLE; partial recovery raises PathStateUnknown."""
    from rootcoz.engine import chat

    clean = tmp_path / "chat-clean" / "alice"
    (clean / "repo").mkdir(parents=True)
    (clean / "repo" / "old.txt").write_text("x")
    delete_marker(clean).write_text("", encoding="utf-8")
    monkeypatch.setattr(chat, "get_chat_workspace", lambda *a, **k: clean)

    async with chat.chat_workspace_lock("job-clean", "alice") as state:
        assert state is PathState.NOT_REUSABLE
        assert not clean.exists()
    assert not delete_marker(clean).exists()

    partial_ws = tmp_path / "chat-partial" / "alice"
    (partial_ws / "repo").mkdir(parents=True)
    (partial_ws / "repo" / "leftover.txt").write_text("stale")
    (partial_ws / "repo" / "stuck.txt").write_text("x")
    delete_marker(partial_ws).write_text("", encoding="utf-8")
    monkeypatch.setattr(chat, "get_chat_workspace", lambda *a, **k: partial_ws)
    _fail_unlink_of({"stuck.txt"}, monkeypatch)
    reached: list[object] = []

    with pytest.raises(PathStateUnknown):
        async with chat.chat_workspace_lock("job-partial", "alice") as state:
            reached.append(state)
    monkeypatch.undo()

    assert reached == []
    assert (partial_ws / "repo" / "stuck.txt").exists()
    assert f"errno={errno.EACCES}" in caplog.text
    assert "failed=2" in caplog.text


async def test_unwritable_delete_marker_aborts_delete_without_leaking_secrets(
    tmp_path, monkeypatch, caplog
) -> None:
    """No marker, no delete — and a PermissionError carrying a URL logs no token."""
    from rootcoz import temp_paths

    path = tmp_path / "chat-job" / "alice"
    (path / "repo").mkdir(parents=True)
    (path / "repo" / "file.txt").write_text("x")

    # Case 1: missing parent prevents writing marker.
    with monkeypatch.context() as mp:
        mp.setattr(
            temp_paths,
            "delete_marker",
            lambda target: tmp_path / "missing-parent" / f".{target.name}.marker",
        )
        outcome = await cleanup_path_off_loop("job-mark", path)
    assert outcome is CleanupOutcome.INCOMPLETE
    assert (path / "repo" / "file.txt").read_text() == "x"
    assert "could not write the delete marker" in caplog.text

    # Case 2: PermissionError carrying an authenticated URL never logs the token.
    secret = "https://x-token-auth:s3cr3t@example.com/repo"  # pragma: allowlist secret

    class _RefusedMarker:
        def write_text(self, *_args: object, **_kwargs: object) -> None:
            raise PermissionError(errno.EACCES, f"Permission denied: '{secret}'")

    monkeypatch.setattr(temp_paths, "delete_marker", lambda _target: _RefusedMarker())
    outcome = await cleanup_path_off_loop("job-secret", path)
    assert outcome is CleanupOutcome.INCOMPLETE
    assert "s3cr3t" not in caplog.text
    assert "x-token-auth" not in caplog.text
    assert "error=PermissionError" in caplog.text
    assert "_mark_deleting" in caplog.text


# -- Analysis finally blocks do not stall the event loop ------------------


async def test_ci_source_analysis_finally_does_not_block_the_loop(
    temp_db_path: Path, monkeypatch
) -> None:
    """``main.py`` analysis ``finally``: a slow delete must not stall the loop."""
    from rootcoz import storage
    from rootcoz.main import _process_ci_source_analysis
    from rootcoz.models import UnifiedAnalyzeRequest
    from rootcoz.sources.base import CISource, CISourceResult

    monkeypatch.setattr(CISource, "cleanup", lambda self: time.sleep(0.4))
    monkeypatch.setattr(storage, "DB_PATH", temp_db_path)

    body = UnifiedAnalyzeRequest(
        type="jenkins",
        job_name="my-job",
        build_number=1,
        ai_provider="claude",
        ai_model="test-model",
    )
    with (
        patch.object(storage, "DB_PATH", temp_db_path),
        patch(
            "rootcoz.sources.jenkins_source.JenkinsSource.fetch",
            new_callable=AsyncMock,
            return_value=CISourceResult(
                failures=[], skip_analysis=True, identity={"job_name": "my-job"}
            ),
        ),
        patch("rootcoz.main.safe_update_progress", new_callable=AsyncMock),
        patch(
            "rootcoz.main._preflight_sidecar_check",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        await storage.init_db()
        await storage.save_result("job-lag", "", "pending", {"job_name": "my-job"})
        task = asyncio.create_task(
            _process_ci_source_analysis(
                job_id="job-lag",
                body=body,
                merged=type("M", (), {"model_dump": lambda self: {}})(),
                display_name="my-job",
                ai_provider="claude",
                ai_model="test-model",
                peer_ai_configs=None,
                tests_repo_url="",
                tests_repo_ref="",
                resolved_tests_repo_token="",
                additional_repos_list=[],
                base_url="",
            )
        )
        ticks = await _tick_until(task)
        await task

    assert ticks >= 10


async def test_reanalyze_finally_does_not_block_the_loop(tmp_path, monkeypatch) -> None:
    """``main.py`` re-analyze ``finally``: same guarantee, second site."""
    from rootcoz import storage
    from rootcoz.main import _reanalyze_failure_background

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "loop-lag.db")

    with (
        patch("rootcoz.main.RepositoryManager") as manager,
        patch(
            "rootcoz.main._create_ai_auth_header",
            new_callable=AsyncMock,
            return_value="",
        ),
    ):
        manager.return_value.create_workspace.return_value = tmp_path / "workspace"
        manager.return_value.clone_into.return_value = None
        manager.return_value.cleanup.side_effect = lambda: time.sleep(0.4)
        await storage.init_db()
        await storage.save_result(
            "job-lag-2",
            "",
            "completed",
            {"failures": [{"id": "failure-id", "reanalysis_status": "running"}]},
        )
        task = asyncio.create_task(
            _reanalyze_failure_background(
                "job-lag-2",
                "failure-id",
                {},
                "claude",
                "opus",
                None,
                "",
                None,
                0,
                "https://example.com/tests",
                "main",
                "",
                None,
                "admin",
                1,
            )
        )
        ticks = await _tick_until(task)
        await task

    assert manager.return_value.cleanup.called
    assert ticks >= 10


def test_legacy_http_tools_dump_cleanup_unlinks_regular_files_only(tmp_path) -> None:
    """Pre-#622 ``.*.rootcoz-http-tools.json`` dumps are purged safely without following symlinks."""
    from rootcoz.temp_paths import purge_legacy_http_tools_dumps

    dump = tmp_path / ".workspace-old.rootcoz-http-tools.json"
    dump.write_text('{"tools": []}', encoding="utf-8")
    keep = tmp_path / ".workspace-old.rootcoz-deleting"
    keep.write_text("", encoding="utf-8")

    secret_target = tmp_path / "outside.json"
    secret_target.write_text("keep", encoding="utf-8")
    symlink_dump = tmp_path / ".workspace-link.rootcoz-http-tools.json"
    symlink_dump.symlink_to(secret_target)
    dir_dump = tmp_path / ".workspace-dir.rootcoz-http-tools.json"
    dir_dump.mkdir()

    real_dir = tmp_path / "real-parent"
    real_dir.mkdir()
    real_dump = real_dir / ".nested.rootcoz-http-tools.json"
    real_dump.write_text("{}", encoding="utf-8")
    link_dir = tmp_path / "link-parent"
    link_dir.symlink_to(real_dir)

    assert purge_legacy_http_tools_dumps(link_dir) == 0
    assert purge_legacy_http_tools_dumps(tmp_path / "missing-dir") == 0
    assert purge_legacy_http_tools_dumps(tmp_path) == 1
    assert not dump.exists()
    assert purge_legacy_http_tools_dumps(tmp_path) == 0
    assert keep.exists()
    assert symlink_dump.is_symlink()
    assert secret_target.read_text(encoding="utf-8") == "keep"
    assert dir_dump.is_dir()
    assert real_dump.exists()


def test_clear_dir_fd_skips_top_level_only_and_handles_emfile(
    tmp_path, monkeypatch, caplog
) -> None:
    """``clear_dir_fd`` skips ``skip_names`` at top level only, keeps ``dir_fd`` open, and survives ``EMFILE``."""
    from rootcoz.temp_paths import clear_dir_fd

    root = tmp_path / "staging"
    nested = root / "sub" / "deep"
    nested.mkdir(parents=True)
    (root / ".lock").write_bytes(b"keep-top")
    (nested / ".lock").write_bytes(b"remove-nested")
    (nested / "payload.bin").write_bytes(b"x" * 10)
    emfile_dir = root / "fd-exhausted"
    emfile_dir.mkdir()
    (emfile_dir / "file.txt").write_bytes(b"y")

    real_open = os.open

    def fail_emfile(name, flags, *args, **kwargs):
        if os.fspath(name) == emfile_dir.name:
            raise OSError(errno.EMFILE, "Too many open files", str(name))
        return real_open(name, flags, *args, **kwargs)

    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        monkeypatch.setattr(os, "open", fail_emfile)
        result = clear_dir_fd(dir_fd, root, skip_names=(".lock",))
        monkeypatch.undo()

        # Caller-owned dir_fd must remain open.
        assert os.fstat(dir_fd).st_ino == root.stat().st_ino
    finally:
        os.close(dir_fd)

    assert (root / ".lock").read_bytes() == b"keep-top"
    assert not (root / "sub").exists()
    assert emfile_dir.is_dir()
    assert result.nbytes == len(b"remove-nested") + 10
    assert result.entries == 4  # nested/.lock, payload.bin, deep, sub
    assert result.failed == 1
    assert any(
        r.levelno == logging.WARNING and r.name == reaper_logger.name
        for r in caplog.records
    )


def test_clear_dir_fd_enforces_max_walk_fd_depth(tmp_path, caplog) -> None:
    """``clear_dir_fd`` caps open directory FD nesting at ``max_depth``."""
    from rootcoz import temp_paths

    root = tmp_path / "deep-root"
    deep_file = root / "a" / "b" / "c" / "file.txt"
    deep_file.parent.mkdir(parents=True)
    deep_file.write_text("payload", encoding="utf-8")

    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        result = temp_paths.clear_dir_fd(dir_fd, root, max_depth=2)
    finally:
        os.close(dir_fd)

    assert result.failed > 0
    assert any(
        r.levelno == logging.WARNING and r.name == reaper_logger.name
        for r in caplog.records
    )
    assert deep_file.exists()


def test_delete_tree_removes_tree_deeper_than_128_levels(tmp_path: Path) -> None:
    """``delete_tree`` removes trees deeper than 128 levels without a ``soft // 2`` cap."""
    from rootcoz import temp_paths

    depth = 135
    root = tmp_path / "very-deep-root"
    cur = root
    for i in range(depth):
        cur = cur / f"d{i}"
    cur.mkdir(parents=True)
    (cur / "leaf.txt").write_text("deep-payload", encoding="utf-8")

    orig_rlimit: tuple[int, int] | None = None
    if resource is not None:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        try:
            open_fds = len(os.listdir("/proc/self/fd"))
        except OSError:
            open_fds = 32
        if (
            soft >= 256
            and (hard == resource.RLIM_INFINITY or hard >= 256)
            and open_fds + depth + 10 <= 256
        ):
            resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
            orig_rlimit = (soft, hard)
    try:
        result = temp_paths.delete_tree(root)
    finally:
        if orig_rlimit is not None and resource is not None:
            resource.setrlimit(resource.RLIMIT_NOFILE, orig_rlimit)

    assert result.failed == 0
    assert not root.exists()
    assert result.entries >= depth + 1


def test_clear_dir_fd_default_unlimited_and_explicit_max_depth(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``clear_dir_fd`` walks past 128 levels by default and enforces explicit ``max_depth``."""
    from rootcoz import temp_paths

    depth = 135
    unlimited_root = tmp_path / "clear-unlimited"
    cur = unlimited_root
    for i in range(depth):
        cur = cur / f"d{i}"
    cur.mkdir(parents=True)
    (cur / "leaf.txt").write_text("deep-payload", encoding="utf-8")

    dir_fd = os.open(unlimited_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        res_unlimited = temp_paths.clear_dir_fd(dir_fd, unlimited_root)
    finally:
        os.close(dir_fd)

    assert res_unlimited.failed == 0
    assert list(unlimited_root.iterdir()) == []
    assert res_unlimited.entries >= depth + 1

    capped_root = tmp_path / "clear-capped"
    cur = capped_root
    for i in range(depth):
        cur = cur / f"d{i}"
    cur.mkdir(parents=True)
    deep_leaf = cur / "leaf.txt"
    deep_leaf.write_text("deep-payload", encoding="utf-8")

    caplog.clear()
    dir_fd = os.open(capped_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        res_capped = temp_paths.clear_dir_fd(dir_fd, capped_root, max_depth=128)
    finally:
        os.close(dir_fd)

    assert res_capped.failed > 0
    assert any(
        r.levelno == logging.WARNING and r.name == reaper_logger.name
        for r in caplog.records
    )
    assert deep_leaf.exists()


@pytest.mark.parametrize(
    "lseek_errno",
    [
        pytest.param(None, id="lseek-succeeds"),
        pytest.param(errno.EINVAL, id="lseek-einval"),
    ],
)
def test_clear_dir_fd_rewinds_previously_scanned_fd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lseek_errno: int | None,
) -> None:
    """``clear_dir_fd`` rewinds a scanned ``dir_fd``, and still clears if that fails.

    Without a rewind, whether an already scanned fd lists a file added after the open
    depends on the filesystem (tmpfs does, btrfs does not), so the failing case adds
    its file before the open.
    """
    from rootcoz.temp_paths import DIR_OPEN_FLAGS, clear_dir_fd

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / ".keep").write_bytes(b"marker")
    archive = work_dir / "archive.db.gz"
    if lseek_errno is not None:
        archive.write_bytes(b"payload")

    dir_fd = os.open(work_dir, DIR_OPEN_FLAGS)
    events: list[tuple[object, ...]] = []
    real_lseek = os.lseek
    real_scandir = os.scandir

    def spy_lseek(fd: int, offset: int, whence: int) -> int:
        events.append(("lseek", fd, offset, whence))
        if lseek_errno is not None:
            raise OSError(lseek_errno, "Invalid argument")
        return real_lseek(fd, offset, whence)

    def spy_scandir(path=None):
        events.append(("scandir", path))
        return real_scandir(path)

    try:
        with os.scandir(dir_fd) as it:
            list(it)
        if lseek_errno is None:
            archive.write_bytes(b"payload")

        monkeypatch.setattr(os, "lseek", spy_lseek)
        monkeypatch.setattr(os, "scandir", spy_scandir)
        result = clear_dir_fd(dir_fd, work_dir, skip_names=(".keep",))
    finally:
        os.close(dir_fd)

    assert events == [
        ("lseek", dir_fd, 0, os.SEEK_SET),
        ("scandir", dir_fd),
    ]
    assert result.failed == 0
    assert result.entries == 1
    assert not archive.exists()
    assert (work_dir / ".keep").exists()


def _fake_stat(mode: int, uid: int) -> os.stat_result:
    return os.stat_result((mode, 0, 0, 0, uid, 0, 0, 0, 0, 0))


@pytest.mark.parametrize(
    ("mode", "uid", "euid", "expected"),
    [
        pytest.param(stat.S_IFDIR | 0o700, 1000, 1000, True, id="private-owned-dir"),
        pytest.param(stat.S_IFDIR | 0o750, 1000, 1000, False, id="group-bits-set"),
        pytest.param(stat.S_IFDIR | 0o705, 1000, 1000, False, id="other-bits-set"),
        pytest.param(stat.S_IFDIR | 0o700, 1001, 1000, False, id="wrong-uid"),
        pytest.param(stat.S_IFREG | 0o700, 1000, 1000, False, id="regular-file"),
    ],
)
def test_is_private_owned_dir(mode: int, uid: int, euid: int, expected: bool) -> None:
    assert is_private_owned_dir(_fake_stat(mode, uid), euid) is expected


@pytest.mark.parametrize(
    ("mode", "uid", "euid", "expected"),
    [
        pytest.param(stat.S_IFDIR | 0o700, 1000, 1000, True, id="owner-only-private"),
        pytest.param(stat.S_IFDIR | 0o755, 1000, 1000, True, id="owner-only-writable"),
        pytest.param(
            stat.S_IFDIR | 0o770, 1000, 1000, False, id="group-writable-no-sticky"
        ),
        pytest.param(
            stat.S_IFDIR | 0o777, 1000, 1000, False, id="world-writable-no-sticky"
        ),
        pytest.param(
            stat.S_IFDIR | stat.S_ISVTX | 0o777,
            0,
            1000,
            True,
            id="sticky-owned-by-root",
        ),
        pytest.param(
            stat.S_IFDIR | stat.S_ISVTX | 0o777,
            1000,
            1000,
            True,
            id="sticky-owned-by-euid",
        ),
        pytest.param(
            stat.S_IFDIR | stat.S_ISVTX | 0o777,
            2000,
            1000,
            False,
            id="sticky-owned-by-foreign-non-root",
        ),
        pytest.param(
            stat.S_IFDIR | 0o755,
            0,
            1000,
            False,
            id="non-sticky-owned-by-root",
        ),
        pytest.param(stat.S_IFREG | 0o700, 1000, 1000, False, id="regular-file"),
        pytest.param(
            stat.S_IFREG | stat.S_ISVTX | 0o777,
            0,
            1000,
            False,
            id="sticky-regular-file",
        ),
    ],
)
def test_is_rename_safe_parent(mode: int, uid: int, euid: int, expected: bool) -> None:
    assert is_rename_safe_parent(_fake_stat(mode, uid), euid) is expected


def test_bounded_workspace_lock_reaps_own_lock_file_on_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bounded workspace_lock releases reap their own idle lock file (#917)."""
    import tempfile
    import time

    from rootcoz.temp_paths import _workspace_lock_path, workspace_lock

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    ws = tmp_path / "bounded-reap-ws"
    ws.mkdir()
    lock_file = _workspace_lock_path(ws)

    with workspace_lock(ws, deadline=time.monotonic() + 5.0):
        assert lock_file.exists()

    assert not lock_file.exists()
