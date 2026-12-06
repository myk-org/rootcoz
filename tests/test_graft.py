"""Bounded Graft snapshots and read-only query routing."""

import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from rootcoz import temp_paths
from rootcoz.engine import graft
from tests.conftest import capture_main_logs


@pytest.fixture
def graft_tree(tmp_path: Path) -> tuple[Path, Path]:
    """A workspace, its sibling graph root and one snapshot, as a build leaves them.

    One definition for every reaper test: the graph root's layout (a sibling of
    the workspace, never inside it) is what those tests are about.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = graft._root(workspace)
    root.mkdir()
    (root / "snapshot.py").write_text("source")
    return workspace, root


@contextmanager
def _builder_holding(workspace: Path) -> Iterator[threading.Event]:
    """Hold ``workspace``'s install lock from another thread, as a live build does.

    Yields the release event so a test can decide when the builder finishes; the
    lock is released and the thread joined on the way out.
    """
    from concurrent.futures import ThreadPoolExecutor

    from rootcoz.temp_paths import workspace_lock

    entered, release = threading.Event(), threading.Event()

    def build() -> None:
        with workspace_lock(workspace):
            entered.set()
            assert release.wait(3)

    with ThreadPoolExecutor(max_workers=1) as pool:
        builder = pool.submit(build)
        assert entered.wait(2)
        try:
            yield release
        finally:
            release.set()
            builder.result(timeout=2)


def deterministic_disk_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """Budget synthetic graphs by payload plus fixed directory cost, not host metadata."""

    def size(
        path: Path,
        deadline: float | None = None,
        *,
        limit: int | None = None,
        reject_symlinks: bool = True,
    ) -> int:
        total = 0
        for directory, dirs, files in os.walk(path, followlinks=False):
            for name in dirs + files:
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("graph deadline")
                entry = Path(directory) / name
                if entry.is_symlink():
                    if reject_symlinks:
                        raise ValueError("graph contains symlink")
                    continue
                total += 20 if entry.is_dir() else len(entry.read_bytes())
                if limit and total > limit:
                    return total
        return total

    monkeypatch.setattr(graft, "_disk_size", size)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _commit(repo: Path, message: str = "commit") -> str:
    git(repo, "add", "-A", "-f")
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            message,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=repo, text=True
    ).strip()


def test_index_only_git_visible_files_and_external_graph(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / ".gitignore").write_text("ignored.py\n")
    (repo / "tracked.py").write_text("def tracked(): pass\n")
    (repo / "ignored.py").write_text("secret\n")
    (repo / "untracked.py").write_text("def untracked(): pass\n")
    (repo / "link.py").symlink_to(repo / "tracked.py")
    git(repo, "add", "tracked.py", ".gitignore")
    calls = []

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        calls.append((argv, cwd, timeout))
        if "build" in argv:
            (graft._root(workspace) / "code" / "graph").mkdir()
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"hits": [{"file": "tracked.py"}]}), ""
        )

    monkeypatch.setattr(graft, "_run", fake_run)
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "indexed"
    )
    snapshot = graft._root(workspace) / "code" / "snapshot"
    assert sorted(p.name for p in snapshot.iterdir()) == [
        ".gitignore",
        "tracked.py",
        "untracked.py",
    ]
    assert not snapshot.is_relative_to(workspace)
    assert calls[0][0][1] == "--dir"
    assert calls[0][1] == snapshot
    result = graft.query_repo(workspace, "code", "find_code", {"query": "tracked"})
    assert result == {"status": "ok", "result": {"hits": [{"file": "tracked.py"}]}}
    assert "--no-refresh" in calls[1][0]
    # Freshness moved off `check` (now a learnings diff) to `build --check` upstream.
    graft.query_repo(workspace, "code", "check_freshness", {})
    assert calls[-1][0][3:6] == ["build", "--check", "--json"]
    assert "--no-refresh" not in calls[-1][0]


def test_rejects_outside_results_and_invalid_commands(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "ok.py").write_text("pass")

    def fake_run(argv, **kwargs):
        if "build" in argv:
            (graft._root(workspace) / "code" / "graph").mkdir()
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"hits": [{"file": "../escape.py"}]}), ""
        )

    monkeypatch.setattr(graft, "_run", fake_run)
    graft.index_repositories(workspace, {"code": repo})
    assert (
        graft.query_repo(workspace, "code", "find_code", {"query": "x"})["status"]
        == "failed"
    )
    assert graft.query_repo(workspace, "../bad", "repo_map", {})["status"] == "skipped"
    assert (
        graft.query_repo(
            workspace, "code", "trace_calls", {"symbol": "x", "depth": "all"}
        )["status"]
        == "failed"
    )
    assert graft.query_repo(workspace, "code", "unknown", {})["status"] == "skipped"
    # The graft_ prefix is stripped at the HTTP route; query_repo takes bare names only.
    for tool in (
        "graft_find_code",
        "graft_find_all",
        "graft_file_api",
        "graft_trace_calls",
        "graft_check_freshness",
        "graft_repo_map",
    ):
        assert graft.query_repo(workspace, "code", tool, {}) == {
            "status": "skipped",
            "reason": "unknown tool",
        }


def test_colon_filename_and_line_suffix(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a:b.py").write_text("pass")

    def fake_run(argv, **kwargs):
        if "build" in argv:
            (graft._root(workspace) / "code" / "graph").mkdir()
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps({"hits": [{"file": "a:b.py"}, {"pointer": "a:b.py:3"}]}),
            "",
        )

    monkeypatch.setattr(graft, "_run", fake_run)
    graft.index_repositories(workspace, {"code": repo})
    assert graft.query_repo(workspace, "code", "find_code", {"query": "a"}) == {
        "status": "ok",
        "result": {"hits": [{"file": "a:b.py"}, {"pointer": "a:b.py:3"}]},
    }


def test_dedup_and_source_invalidation(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("old")
    builds = []

    def fake_run(argv, **kwargs):
        if "build" in argv:
            builds.append(argv)
            (graft._root(workspace) / "code" / "graph").mkdir()
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"hits": [{"file": "a.py:1"}]}), ""
        )

    monkeypatch.setattr(graft, "_run", fake_run)
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "indexed"
    )
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "unchanged"
    )
    assert len(builds) == 1
    (repo / "a.py").write_text("new")  # same size, possibly same mtime
    assert (
        graft.query_repo(workspace, "code", "find_code", {"query": "a"})["status"]
        == "stale"
    )
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "indexed"
    )
    assert len(builds) == 2
    (repo / "added.py").write_text("more")
    assert graft.query_repo(workspace, "code", "repo_map", {})["status"] == "stale"


def test_failed_build_retry_and_marker(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    source = repo / "a.py"
    source.write_text("old")
    builds = []

    def failing_run(argv, **kwargs):
        builds.append(argv)
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(graft, "_run", failing_run)
    roots = {"code": repo}
    assert graft.index_repositories(workspace, roots)["code"]["status"] == "failed"
    marker = graft._root(workspace) / "code" / "failed.json"
    failed = json.loads(marker.read_text())
    assert failed["manifest"] == graft._sources(repo)
    assert failed["retry_after"] > time.time()
    assert not (marker.parent / "graph").exists()
    assert graft.roots_needing_index(workspace, roots) == {}
    assert len(builds) == 1

    source.write_text("new")
    assert graft.roots_needing_index(workspace, roots) == roots
    assert graft.index_repositories(workspace, roots)["code"]["status"] == "failed"
    assert len(builds) == 2
    assert graft.roots_needing_index(workspace, roots) == {}
    marker.unlink()
    assert graft.roots_needing_index(workspace, roots) == roots


def test_workspace_size_ignores_disappearing_peer_graph(tmp_path, monkeypatch):
    root = tmp_path / "graphs"
    peer = root / "peer"
    peer.mkdir(parents=True)
    transient = peer / "graph"
    transient.write_text("old")
    original_lstat = Path.lstat

    def lstat(path, *args, **kwargs):
        if path == transient and transient.exists():
            transient.unlink()  # Peer rebuild removes its old graph during the scan.
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert graft._workspace_graph_size(root) >= 0
    transient.write_text("old")
    assert graft._disk_size(peer, limit=0, reject_symlinks=False) >= 0


def test_parallel_builds_and_isolation(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repos = {}
    for name in ("a", "b", "c"):
        repo = workspace / name
        repo.mkdir(parents=True)
        git(repo, "init")
        (repo / "source.py").write_text(name)
        repos[name] = repo
    active = 0
    peak = 0
    lock = threading.Lock()
    overlapping = threading.Barrier(2)
    started = 0

    def fake_run(argv, **kwargs):
        nonlocal active, peak, started
        with lock:
            active += 1
            started += 1
            peak = max(peak, active)
            first_pair = started <= 2
        if first_pair:
            overlapping.wait(timeout=2)
        time.sleep(0.05)
        Path(argv[2]).mkdir()
        with lock:
            active -= 1
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", fake_run)
    assert all(
        item["status"] == "indexed"
        for item in graft.index_repositories(workspace, repos).values()
    )
    # The width is an implementation detail; what matters is that builds
    # actually overlap (analysis waits on this before its first AI call).
    assert peak >= 2, peak


def test_effective_repositories_all_indexed_discoverable_and_refreshable(
    tmp_path, monkeypatch
):
    from rootcoz.engine.core import clone_additional_repos
    from rootcoz.models import AdditionalRepo
    from rootcoz.sources.base import setup_analysis_workspace

    class Manager:
        def create_workspace(self):
            path = tmp_path / "workspace"
            path.mkdir()
            return path

        def clone_into(self, url, target, **kwargs):
            target.mkdir(parents=True)
            git(target, "init")
            (target / "a.py").write_text("pass")

    manager = Manager()
    initial = [
        AdditionalRepo(name=f"initial-{i}", url=f"https://example.com/initial-{i}")
        for i in range(13)
    ]
    effective = [
        AdditionalRepo(name=f"effective-{i}", url=f"https://example.com/effective-{i}")
        for i in range(13)
    ]

    async def exercise():
        setup, _ = await setup_analysis_workspace(
            manager,
            tests_repo_url="https://example.com/tests",
            tests_repo_ref="",
            tests_repo_token="",
            additional_repos=initial,
            extract_path=None,
            artifacts_context="",
            job_id="test",
        )
        assert len(setup.cloned_repos) == 1
        cloned, _ = await clone_additional_repos(manager, effective, setup.repo_path)
        setup.cloned_repos.update(cloned)
        return setup

    import asyncio

    setup = asyncio.run(exercise())

    def fake_run(argv, **kwargs):
        if "build" in argv:
            Path(argv[2]).mkdir()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", fake_run)
    roots = setup.cloned_repos
    assert len(roots) == 14
    assert {effective_repo.name for effective_repo in effective} <= roots.keys()
    assert graft.roots_needing_index(setup.repo_path, roots) == roots
    assert {
        name: result["status"]
        for name, result in graft.index_repositories(setup.repo_path, roots).items()
    } == dict.fromkeys(roots, "indexed")
    assert graft.indexed_roots(setup.repo_path) == roots
    assert graft.roots_needing_index(setup.repo_path, roots) == {}
    for repo in roots.values():
        (repo / "a.py").write_text("changed")
    assert graft.roots_needing_index(setup.repo_path, roots) == roots
    refreshed = graft.index_repositories(setup.repo_path, roots)
    assert {
        name: result["status"] for name, result in refreshed.items()
    } == dict.fromkeys(roots, "indexed"), refreshed
    assert graft.indexed_roots(setup.repo_path) == roots
    assert graft.roots_needing_index(setup.repo_path, roots) == {}


def test_all_repositories_indexed_and_unrelated_workspaces(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def index(workspace, root, name, repo, *args):
        calls.append(name)
        if workspace.name == "slow":
            entered.set()
            assert release.wait(3)
        return {"status": "indexed"}

    monkeypatch.setattr(graft, "_index_one", index)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(graft.index_repositories, tmp_path / "slow", {"a": tmp_path})
        assert entered.wait(2)
        fast = pool.submit(
            graft.index_repositories,
            tmp_path / "fast",
            {str(i): tmp_path for i in range(14)},
        )
        try:
            result = fast.result(timeout=2)
            assert len(result) == 14
            assert all(r["status"] == "indexed" for r in result.values())
        finally:
            release.set()
        slow.result(timeout=2)
    assert len(calls) == 15


def test_budget_skip_on_rebuild_preserves_graph_and_retries_on_expiry(
    tmp_path, monkeypatch
):
    deterministic_disk_size(monkeypatch)
    workspace = tmp_path / "workspace"
    repos = {}
    for name in ("a", "b"):
        repo = workspace / name
        repo.mkdir(parents=True)
        git(repo, "init")
        (repo / "a.py").write_text("old")
        repos[name] = repo

    def run(argv, **kwargs):
        graph = Path(argv[2])
        graph.mkdir()
        (graph / "data").write_bytes(b"x" * 400)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", run)
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 2200)
    assert all(
        v["status"] == "indexed"
        for v in graft.index_repositories(workspace, repos).values()
    )
    (repos["a"] / "a.py").write_text("new")
    # Two 400-byte graphs already fill a 400-byte budget, so the rebuild of a is
    # refused and its existing graph is preserved.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 400)
    assert (
        graft.index_repositories(workspace, {"a": repos["a"]})["a"]["reason"]
        == "workspace graph budget"
    )
    destination = graft._root(workspace) / "a"
    assert (destination / "graph").is_dir()
    assert graft.query_repo(workspace, "a", "repo_map", {})["status"] == "stale"
    assert graft.roots_needing_index(workspace, {"a": repos["a"]}) == {}
    marker = destination / "budget.json"
    state = json.loads(marker.read_text())
    state["retry_after"] = 0
    marker.write_text(json.dumps(state))
    assert graft.roots_needing_index(workspace, {"a": repos["a"]}) == {"a": repos["a"]}


def test_malformed_other_graph_does_not_block_build(tmp_path, monkeypatch):
    deterministic_disk_size(monkeypatch)
    workspace = tmp_path / "workspace"
    repo = workspace / "good"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("pass")
    bad = graft._root(workspace) / "bad"
    bad.mkdir(parents=True)
    (bad / "data").write_bytes(b"x" * 100)
    (bad / "link").symlink_to(tmp_path / "outside")

    def run(argv, **kwargs):
        Path(argv[2]).mkdir()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", run)
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 1000)
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 2000)
    outcome = graft.index_repositories(workspace, {"good": repo})["good"]
    assert outcome["status"] == "indexed", outcome
    assert (bad / "link").is_symlink()
    assert (bad / "data").exists()


def test_symlink_in_own_graph_is_rejected_without_following_it(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "bad"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("pass")
    destination = graft._root(workspace) / "bad"
    destination.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    (destination / "link").symlink_to(outside)
    monkeypatch.setattr(
        graft,
        "_run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not build")),
    )
    assert (
        graft.index_repositories(workspace, {"bad": repo})["bad"]["status"] == "failed"
    )
    assert outside.read_text() == "untouched"


def test_same_workspace_builds_do_not_overlap(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    entered = threading.Event()
    release = threading.Event()
    active = 0
    peak = 0

    def index(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        entered.set()
        assert release.wait(3)
        active -= 1
        return {"status": "indexed"}

    monkeypatch.setattr(graft, "_index_one", index)
    workspace = tmp_path / "work"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(graft.index_repositories, workspace, {"a": tmp_path})
        assert entered.wait(2)
        second = pool.submit(graft.index_repositories, workspace, {"a": tmp_path})
        try:
            time.sleep(0.05)
            assert peak == 1
        finally:
            release.set()
        assert first.result(timeout=2) == second.result(timeout=2)
    assert peak == 1


def test_query_waits_for_reindex_and_uses_new_snapshot(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("first")

    def run(argv, **kwargs):
        if "build" in argv:
            (graft._root(workspace) / "code" / "graph").mkdir()
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(graft, "_run", run)
    graft.index_repositories(workspace, {"code": repo})
    (repo / "a.py").write_text("second")
    entered = threading.Event()
    release = threading.Event()
    original = graft._index_one

    def paused(*args):
        result = original(*args)
        entered.set()
        assert release.wait(3)
        return result

    monkeypatch.setattr(graft, "_index_one", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(graft.index_repositories, workspace, {"code": repo})
        assert entered.wait(2)
        reader = pool.submit(graft.query_repo, workspace, "code", "repo_map", {})
        try:
            time.sleep(0.05)
            assert not reader.done()
        finally:
            release.set()
        assert writer.result(timeout=2)["code"]["status"] == "indexed"
        assert reader.result(timeout=2)["status"] == "ok"


def test_indexed_roots_waits_for_reindex(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("first")

    def run(argv, **kwargs):
        if "build" in argv:
            (graft._root(workspace) / "code" / "graph").mkdir()
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(graft, "_run", run)
    graft.index_repositories(workspace, {"code": repo})
    (repo / "a.py").write_text("second")
    entered = threading.Event()
    release = threading.Event()
    original = graft._index_one

    def paused(*args):
        result = original(*args)
        entered.set()
        assert release.wait(3)
        return result

    monkeypatch.setattr(graft, "_index_one", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(graft.index_repositories, workspace, {"code": repo})
        assert entered.wait(2)
        reader = pool.submit(graft.indexed_roots, workspace)
        try:
            time.sleep(0.05)
            assert not reader.done()
        finally:
            release.set()
        writer.result(timeout=2)
        assert reader.result(timeout=2) == {"code": repo}


def test_query_lock_deadline_boundary_returns_timeout(tmp_path, monkeypatch):
    import fcntl

    from rootcoz import temp_paths

    workspace = tmp_path / "workspace"
    (workspace / "code").mkdir(parents=True)
    git(workspace / "code", "init")
    graft._root(workspace).mkdir()
    monkeypatch.setattr(temp_paths.tempfile, "gettempdir", lambda: str(tmp_path))
    path = temp_paths._workspace_lock_path(workspace)
    path.parent.mkdir(mode=0o700)
    with path.open("a+") as holder:
        path.chmod(0o600)
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        calls = 0

        def clock():
            nonlocal calls
            calls += 1
            return 99.99 if calls == 1 else 100.01

        def sleep(seconds):
            if seconds < 0:
                raise ValueError("sleep length must be non-negative")

        monkeypatch.setattr(temp_paths.time, "monotonic", clock)
        monkeypatch.setattr(temp_paths.time, "sleep", sleep)
        assert graft.query_repo(workspace, "code", "repo_map", {}, deadline=100.0) == {
            "status": "failed",
            "reason": "TimeoutError",
            "truncated": False,
        }
        assert calls == 2


def test_query_lock_wait_is_bounded(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    workspace = tmp_path / "workspace"
    (workspace / "code").mkdir(parents=True)
    git(workspace / "code", "init")
    graft._root(workspace).mkdir()
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(graft, "QUERY_SECONDS", 0.05)

    def hold():
        from rootcoz.temp_paths import workspace_lock

        with workspace_lock(workspace):
            entered.set()
            assert release.wait(3)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold)
        assert entered.wait(2)
        try:
            start = time.monotonic()
            result = graft.query_repo(workspace, "code", "repo_map", {})
            assert time.monotonic() - start < 0.5
            assert result["reason"] == "TimeoutError"
        finally:
            release.set()
        holder.result(timeout=2)


def test_reap_graph_abandons_the_delete_while_a_builder_holds_the_lock(
    graft_tree, monkeypatch, caplog
):
    """A live build owns the tree: the reaper logs, deletes nothing, returns None."""
    workspace, root = graft_tree
    monkeypatch.setattr(graft, "graph_lock_seconds", lambda: 0.05)
    deleted: list[Path] = []

    def record_delete(path: Path) -> tuple[int, int]:
        deleted.append(path)
        return (0, 0)

    monkeypatch.setattr(graft, "delete_tree", record_delete)

    with (
        _builder_holding(workspace),
        capture_main_logs(caplog, logging.WARNING, logger=graft.logger),
    ):
        assert graft.reap_graph("job-1", workspace) is temp_paths.ABANDON

    assert deleted == []
    assert root.exists()
    assert "graph-lock-timeout job_id=job-1" in caplog.text


def test_reap_graph_deletes_after_the_builder_releases_the_lock(
    graft_tree, monkeypatch
):
    workspace, root = graft_tree
    monkeypatch.setattr(graft, "graph_lock_seconds", lambda: 0.05)

    with _builder_holding(workspace):
        assert graft.reap_graph("job-2", workspace) is temp_paths.ABANDON

    nbytes, _entries, _failed = graft.reap_graph("job-2", workspace)
    assert nbytes > 0
    assert not root.exists()


def test_cleanup_graph_without_a_deadline_still_waits_and_succeeds(graft_tree):
    """The default keeps the old blocking contract for direct callers."""
    workspace, root = graft_tree

    with _builder_holding(workspace) as release:
        timer = threading.Timer(0.2, release.set)
        timer.start()
        try:
            started = time.monotonic()
            nbytes, _entries, _failed = graft.cleanup_graph(workspace)
            waited = time.monotonic() - started
        finally:
            timer.cancel()

    assert waited >= 0.1
    assert nbytes > 0
    assert not root.exists()


def test_index_outcome_logs_are_sanitized():
    """The rendered line names the job and never leaks a path, and is returned.

    Asserting on the return value keeps this independent of logging plumbing
    (propagate=False plus a duplicate filter made handler-based assertions
    order-dependent).
    """
    line = graft.log_index_outcomes(
        job_id="job-abc",
        outcomes={
            "code": {"status": "indexed", "files": 1},
            "/private/token": {"status": "failed", "reason": "/secret/path"},
            "limited": {"status": "failed", "reason": "_Limit", "truncated": True},
        },
    )
    assert line is not None
    assert "job=job-abc" in line
    assert "code:indexed:none" in line
    assert "invalid:failed:error" in line
    assert "limited:failed:limit" in line
    assert "/private" not in line and "/secret" not in line


def test_query_deadline_covers_scans(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("pass")

    def fake_run(argv, **kwargs):
        if "build" in argv:
            (graft._root(workspace) / "code" / "graph").mkdir()
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(graft, "_run", fake_run)
    graft.index_repositories(workspace, {"code": repo})
    monkeypatch.setattr(graft, "QUERY_SECONDS", -1)
    assert (
        graft.query_repo(workspace, "code", "repo_map", {})["reason"] == "TimeoutError"
    )


def test_query_deadline_includes_graph_disk_walk(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("pass")

    def run(argv, **kwargs):
        if "build" in argv:
            (graft._root(workspace) / "code" / "graph").mkdir()
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(graft, "_run", run)
    graft.index_repositories(workspace, {"code": repo})
    original = graft._disk_size

    def slow_walk(path, deadline=None, **kwargs):
        if deadline is not None:
            time.sleep(0.06)
        return original(path, deadline, **kwargs)

    monkeypatch.setattr(graft, "_disk_size", slow_walk)
    monkeypatch.setattr(graft, "QUERY_SECONDS", 0.05)
    assert (
        graft.query_repo(workspace, "code", "repo_map", {})["reason"] == "TimeoutError"
    )


def test_rejects_pointer_symlink_and_scrubs_errors(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("pass")
    result = {"hits": [{"file": "a.py", "pointer": "/private/host:1"}]}

    def fake_run(argv, **kwargs):
        if "build" in argv:
            (graft._root(workspace) / "code" / "graph").mkdir()
        return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

    monkeypatch.setattr(graft, "_run", fake_run)
    graft.index_repositories(workspace, {"code": repo})
    assert (
        graft.query_repo(workspace, "code", "find_code", {"query": "a"})["status"]
        == "failed"
    )
    assert (
        graft.query_repo(workspace, "code", "file_api", {"path": "../a.py"})["status"]
        == "failed"
    )
    (repo / "a.py").unlink()
    (repo / "a.py").symlink_to(tmp_path / "secret")
    assert graft.query_repo(workspace, "code", "repo_map", {})["status"] == "stale"
    monkeypatch.setattr(
        graft,
        "_run",
        lambda *a, **k: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, "secret", output="/private/host")
        ),
    )
    (repo / "a.py").unlink()
    (repo / "a.py").write_text("pass")
    response = graft.query_repo(workspace, "code", "repo_map", {})
    assert "/private" not in str(response) and "secret" not in str(response)


def test_bounded_subprocess_and_no_telemetry(tmp_path, monkeypatch):
    import sys

    import pytest

    monkeypatch.setattr(graft, "MAX_OUTPUT", 32)
    with pytest.raises(ValueError):
        graft._bounded(
            [sys.executable, "-c", "print('x' * 1000)"], cwd=tmp_path, timeout=2
        )
    assert (
        graft._bounded(
            [sys.executable, "-c", "import os; print(os.environ['DO_NOT_TRACK'])"],
            cwd=tmp_path,
            timeout=2,
        ).strip()
        == b"1"
    )


def test_rejects_symlinked_graph_root(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "source.py").write_text("pass")
    outside = tmp_path / "outside"
    outside.mkdir()
    graft._root(workspace).symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(
        graft,
        "_run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("Graft must not run")
        ),
    )
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "failed"
    )
    assert graft.query_repo(workspace, "code", "repo_map", {})["status"] == "skipped"
    assert list(outside.iterdir()) == []


def test_workspace_budget_is_a_hard_bound(tmp_path, monkeypatch):
    """The budget is the only graph size cap, and it is a hard bound.

    One repository per scenario: with several, the post-build check counts the
    graphs its peers just wrote, so the outcome depends on worker scheduling —
    the test would then be timing-dependent, which is exactly what it must not be.
    """
    workspace = tmp_path / "workspace"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("pass")

    def run(argv, **kwargs):
        if "build" in argv:
            graph = Path(argv[2])
            graph.mkdir(parents=True, exist_ok=True)
            (graph / "data").write_bytes(b"x" * 400)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(graft, "_run", run)

    # Room for the graph: indexed.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 100_000)
    assert graft.index_repositories(workspace, {"repo": repo})["repo"]["status"] == (
        "indexed"
    )

    # No room: a fresh workspace, so a build is actually attempted. The estimate
    # that admits it (a few source bytes) fits, the graph that comes out does not,
    # so it is dropped, nothing is left behind, and the reason says why.
    tight = tmp_path / "tight"
    tight_repo = tight / "repo"
    tight_repo.mkdir(parents=True)
    git(tight_repo, "init")
    (tight_repo / "a.py").write_text("pass")
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 200)
    outcome = graft.index_repositories(tight, {"repo": tight_repo})["repo"]
    assert outcome == {"status": "skipped", "reason": "workspace graph budget"}
    # The only residual is the budget.json retry marker (~55 bytes); the graph
    # itself must be gone, so the workspace holds no index.
    graph_root = graft._root(tight)
    assert not (graph_root / "repo" / "graph").exists()
    assert (graph_root / "repo" / "budget.json").exists()


def test_excludes_vendored_dependency_and_build_trees_from_sources_and_snapshot(
    tmp_path, monkeypatch
):
    """Vendored/dependency/build/cache directories are skipped everywhere; basenames stay."""
    workspace = tmp_path / "workspace"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    git(repo, "init")
    files = {
        ".gitignore": "*.tmp\n",
        "build": "#!/bin/sh\necho ok\n",
        "main.go": "package main\nfunc Main() {}\n",
        "pkg/vendor.go": "package pkg\nfunc Helper() {}\n",
        "vendor/dep/lib.go": "package dep\nfunc Vendored() {}\n",
        "pkg/sub/vendor/nested.go": "package nested\n",
        "frontend/node_modules/pkg/index.js": "export const x = 1;\n",
        "dist/bundle.js": "console.log(1);\n",
        "__pycache__/mod.cpython-314.pyc": "bytecode",
    }
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _commit(repo, "initial")

    sources = graft._sources(repo)
    assert set(sources) == {".gitignore", "build", "main.go", "pkg/vendor.go"}

    def fake_run(argv, **kwargs):
        if "build" in argv:
            Path(argv[2]).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(graft, "_run", fake_run)
    outcome = graft.index_repositories(workspace, {"repo": repo})["repo"]
    assert outcome["status"] == "indexed"
    assert outcome["files"] == 4

    snapshot = graft._root(workspace) / "repo" / "snapshot"
    snapshot_files = sorted(
        str(p.relative_to(snapshot)) for p in snapshot.rglob("*") if p.is_file()
    )
    assert snapshot_files == [".gitignore", "build", "main.go", "pkg/vendor.go"]

    stamp_before = graft._source_stamp(repo)
    (repo / "vendor/dep/lib.go").write_text("package dep\nfunc Changed() {}\n")
    assert graft._source_stamp(repo) == stamp_before
    assert graft._sources(repo) == sources


def test_sources_opens_each_file_once_on_cache_miss(tmp_path, monkeypatch):
    """Cold _sources() opens each regular file once and hashes from that handle."""
    import hashlib

    workspace = tmp_path / "workspace"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    git(repo, "init")
    payload = {"a.py": b"def alpha():\n    return 1\n", "b.py": b"x = 42\n"}
    for name, content in payload.items():
        (repo / name).write_bytes(content)
    _commit(repo, "initial")

    graft._HASH_CACHE.clear()
    opens: dict[Path, int] = {}
    original_os_open = os.open

    def counting_open(path, flags, *args, **kwargs):
        resolved = Path(path).resolve()
        opens[resolved] = opens.get(resolved, 0) + 1
        return original_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(graft.os, "open", counting_open)
    manifest = graft._sources(repo)

    for name, content in payload.items():
        assert manifest[name] == hashlib.sha256(content).hexdigest()
        assert opens.get((repo / name).resolve(), 0) == 1


def test_head_keyed_budget_marker_backoff_and_resets(tmp_path, monkeypatch):
    """Budget refusals hold 24h on unchanged HEAD and reset on raised budget or new commit;
    shared-clock deadline refusals keep 300s TTL and reset immediately on new commit."""
    workspace = tmp_path / "workspace"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "main.go").write_text("package main\n" + "x" * 200)
    c1 = _commit(repo, "c1")

    now = 1_700_000_000.0
    monkeypatch.setattr(graft.time, "time", lambda: now)

    # 1. Workspace graph budget refusal at C1
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 160)
    monkeypatch.setattr(
        graft,
        "_run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not build")),
    )
    outcome = graft.index_repositories(workspace, {"repo": repo})["repo"]
    assert outcome == {"status": "skipped", "reason": "workspace graph budget"}
    dest = graft._root(workspace) / "repo"
    marker = json.loads((dest / "budget.json").read_text())
    assert marker["head"] == c1
    assert marker["budget_limit"] == 160
    assert marker["retry_after"] > now + graft.FAILED_RETRY_SECONDS

    # Past 5 minutes on unchanged C1: still withheld.
    now += graft.FAILED_RETRY_SECONDS + 60
    assert graft.budget_marker_reason(dest, repo=repo) == "workspace graph budget"
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}

    # Raising workspace budget clears the refusal immediately even at C1.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**6)
    assert graft.budget_marker_reason(dest, repo=repo) is None
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {"repo": repo}

    # Re-trigger budget refusal at C1, then advance HEAD to C2 -> resets immediately.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 160)
    graft.index_repositories(workspace, {"repo": repo})
    assert graft.budget_marker_reason(dest, repo=repo) == "workspace graph budget"
    (repo / "main.go").write_text("package main\n// c2\n" + "x" * 200)
    c2 = _commit(repo, "c2")
    assert c2 != c1
    assert graft.budget_marker_reason(dest, repo=repo) is None
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {"repo": repo}

    # 2. Deadline firing during _sources() records HEAD, keeps 300s TTL, resets on C3.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**9)
    fired = {"on": False}
    monkeypatch.setattr(
        graft, "_deadline_fired", lambda deadline: fired["on"] and deadline is not None
    )
    original_sources = graft._sources

    def timeout_sources(_path, deadline=None):
        fired["on"] = True
        raise TimeoutError("source scan timed out")

    monkeypatch.setattr(graft, "_sources", timeout_sources)
    deadline_out = graft.index_repositories(
        workspace, {"repo": repo}, deadline=time.monotonic() + 3600
    )["repo"]
    assert deadline_out == {"status": "skipped", "reason": "deadline"}
    deadline_marker = json.loads((dest / "budget.json").read_text())
    assert deadline_marker["reason"] == "deadline"
    assert deadline_marker["head"] == c2
    assert now < deadline_marker["retry_after"] <= now + graft.FAILED_RETRY_SECONDS + 5

    monkeypatch.setattr(graft, "_sources", original_sources)
    monkeypatch.setattr(graft, "_deadline_fired", lambda deadline: False)
    assert graft.budget_marker_reason(dest, repo=repo) == "deadline"
    (repo / "main.go").write_text("package main\n// c3\n" + "x" * 200)
    _commit(repo, "c3")
    assert graft.budget_marker_reason(dest, repo=repo) is None
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {"repo": repo}

    # 3. Temporary sibling/peer budget squeeze (estimate < budget) keeps short 300s TTL.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 1000)
    monkeypatch.setattr(graft, "_workspace_graph_size", lambda _root: 950)
    squeeze_out = graft.index_repositories(workspace, {"repo": repo})["repo"]
    assert squeeze_out == {"status": "skipped", "reason": "workspace graph budget"}
    squeeze_marker = json.loads((dest / "budget.json").read_text())
    assert now < squeeze_marker["retry_after"] <= now + graft.FAILED_RETRY_SECONDS + 5

    # 4. Already-expired deadline does not spawn git in _repo_head (timeout=0.0).
    monkeypatch.setattr(
        graft,
        "_bounded",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("git subprocess spawned after deadline expired")
        ),
    )
    assert graft._repo_head(repo, timeout=0.0) is None
    monkeypatch.setattr(graft, "_deadline_fired", lambda deadline: deadline is not None)
    monkeypatch.setattr(graft, "_sources", timeout_sources)
    assert graft.index_repositories(
        workspace, {"repo": repo}, deadline=time.monotonic() - 1
    )["repo"] == {"status": "skipped", "reason": "deadline"}

    # 5. Expired marker short-circuits before calling _repo_head.
    monkeypatch.setattr(
        graft,
        "_repo_head",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("_repo_head called for expired marker")
        ),
    )
    (dest / "budget.json").write_text(
        json.dumps(
            {
                "budget_used": 0,
                "retry_after": now - 1,
                "reason": "deadline",
                "head": c2,
            }
        )
    )
    assert graft.budget_marker_reason(dest, repo=repo) is None


def test_head_keyed_failed_marker_skips_rescan_on_unchanged_head_and_resets_on_new_commit(
    tmp_path, monkeypatch
):
    """Per-repo timeout failure skips _source_stamp, backs off 24h on unchanged HEAD,
    avoids rescanning during backoff, and resets immediately on a new commit;
    transient build/race errors keep short 300s TTL and retry on uncommitted fixes."""
    workspace = tmp_path / "workspace"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("x = 1\n")
    c1 = _commit(repo, "c1")

    now = 1_700_000_000.0
    monkeypatch.setattr(graft.time, "time", lambda: now)
    original_sources = graft._sources

    def timeout_sources(_path, deadline=None):
        raise TimeoutError("source scan timed out")

    def forbidden_stamp(_path):
        raise AssertionError("_source_stamp must not run when HEAD is known")

    monkeypatch.setattr(graft, "_sources", timeout_sources)
    monkeypatch.setattr(graft, "_source_stamp", forbidden_stamp)

    outcome = graft.index_repositories(workspace, {"repo": repo})["repo"]
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "TimeoutError"

    failed = json.loads((graft._root(workspace) / "repo" / "failed.json").read_text())
    assert failed["head"] == c1
    assert failed["stamp"] is None
    assert failed["retry_after"] > now + graft.FAILED_RETRY_SECONDS

    # Past 5 minutes on unchanged C1: skipped without calling _sources or _source_stamp.
    now += graft.FAILED_RETRY_SECONDS + 60
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}

    # New commit C2 immediately resets eligibility.
    (repo / "a.py").write_text("x = 2\n")
    c2 = _commit(repo, "c2")
    assert c2 != c1
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {"repo": repo}

    # Transient build failure (CalledProcessError) keeps 300s TTL and retries immediately
    # on an uncommitted tracked edit or new untracked file while HEAD stays at C2.
    monkeypatch.setattr(graft, "_sources", original_sources)
    monkeypatch.setattr(
        graft,
        "_run",
        lambda argv, **k: (_ for _ in ()).throw(subprocess.CalledProcessError(1, argv)),
    )
    build_fail = graft.index_repositories(workspace, {"repo": repo})["repo"]
    assert build_fail["status"] == "failed"
    failed_build = json.loads(
        (graft._root(workspace) / "repo" / "failed.json").read_text()
    )
    assert failed_build["head"] == c2
    assert now < failed_build["retry_after"] <= now + graft.FAILED_RETRY_SECONDS + 5
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}

    # Uncommitted edit without advancing HEAD triggers immediate retry.
    (repo / "a.py").write_text("x = 3\n")
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {"repo": repo}

    # New untracked file without advancing HEAD also triggers immediate retry.
    graft.index_repositories(workspace, {"repo": repo})
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}
    (repo / "untracked_fix.py").write_text("y = 1\n")
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {"repo": repo}

    # Build-time _Limit failure records budget_limit, backs off 24h on unchanged
    # budget/HEAD, and resets immediately when max_workspace_graph_bytes() rises.
    c3 = _commit(repo, "c3")
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 1000)
    monkeypatch.setattr(
        graft,
        "_run",
        lambda argv, **k: (_ for _ in ()).throw(graft._Limit("workspace graph budget")),
    )
    limit_fail = graft.index_repositories(workspace, {"repo": repo})["repo"]
    assert limit_fail["status"] == "failed"
    assert limit_fail["truncated"] is True
    failed_limit = json.loads(
        (graft._root(workspace) / "repo" / "failed.json").read_text()
    )
    assert failed_limit["head"] == c3
    assert failed_limit["budget_limit"] == 1000
    assert failed_limit["retry_after"] > now + graft.FAILED_RETRY_SECONDS
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}

    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 2000)
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {"repo": repo}

    # Non-budget _Limit (e.g. missing graph directory) must NOT record budget_limit
    # or retry when the workspace graph budget increases.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 1000)
    monkeypatch.setattr(
        graft,
        "_run",
        lambda argv, **k: (_ for _ in ()).throw(graft._Limit("graph disk limit")),
    )
    graft.index_repositories(workspace, {"repo": repo})
    failed_disk = json.loads(
        (graft._root(workspace) / "repo" / "failed.json").read_text()
    )
    assert "budget_limit" not in failed_disk
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 2000)
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}


def test_repo_head_ignores_inherited_git_dir_and_symlinks_and_budget_withheld_validates(
    tmp_path, monkeypatch
):
    """_repo_head strips GIT_DIR and refuses symlinks; _budget_withheld validates repos."""
    from rootcoz.engine import session_tools

    workspace = tmp_path / "workspace"
    real_repo = workspace / "repo"
    real_repo.mkdir(parents=True)
    git(real_repo, "init")
    (real_repo / "a.py").write_text("x = 1\n")
    c1 = _commit(real_repo, "c1")
    assert graft._repo_head(real_repo) == c1

    fake_repo = workspace / "fake"
    (fake_repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("GIT_DIR", str(real_repo / ".git"))
    assert graft._repo_head(fake_repo) is None
    monkeypatch.delenv("GIT_DIR")

    sym_repo = workspace / "sym_repo"
    sym_repo.symlink_to(real_repo, target_is_directory=True)
    assert graft._repo_head(sym_repo) is None

    sym_git = workspace / "sym_git"
    sym_git.mkdir()
    (sym_git / ".git").symlink_to(real_repo / ".git", target_is_directory=True)
    assert graft._repo_head(sym_git) is None

    dest = graft._root(workspace) / "repo"
    dest.mkdir(parents=True)
    (dest / "budget.json").write_text(
        json.dumps(
            {
                "budget_used": 0,
                "retry_after": time.time() + 300,
                "reason": "deadline",
                "head": c1,
            }
        )
    )
    assert session_tools._budget_withheld(
        workspace, {"repo": real_repo, "sym_repo": sym_repo, "../bad": real_repo}
    ) == {"repo": "deadline"}

    (real_repo / "a.py").write_text("x = 2\n")
    _commit(real_repo, "c2")
    assert session_tools._budget_withheld(workspace, {"repo": real_repo}) == {}


def test_compact_freshness_valid_and_edge_cases() -> None:
    """Compaction keeps only strict verdict and counts, with lazy pending and optional context."""
    dirty = {
        "graph": {
            "ok": False,
            "missing": False,
            "nodes": 100,
            "added": ["a.py", "b.py"],
            "removed": ["c.py"],
            "changed": ["d.py", "e.py", "f.py"],
            "stale": ["g.py"],
            "pending": 4,
            # Must not be inspected when ``pending`` is already an int.
            "pendingIds": "ignored-because-pending-present",
        },
        "context": {
            "ok": True,
            "missing": False,
            "contentDrift": ["h.py"],
            "removed": ["i.py", "j.py"],
            "coverage": ["k.py"],
            "indexDrift": ["l.py", "m.py", "n.py"],
        },
    }
    assert graft._compact_freshness(dirty) == {
        "fresh": False,
        "graph": {
            "ok": False,
            "missing": False,
            "nodes": 100,
            "added": 2,
            "removed": 1,
            "changed": 3,
            "stale": 1,
            "pending": 4,
        },
        "context": {
            "ok": True,
            "missing": False,
            "content_drift": 1,
            "removed": 2,
            "coverage": 1,
            "index_drift": 3,
        },
    }

    # Omitted ``context`` is omitted from output; ``pending`` falls back to ``pendingIds``.
    no_context = {
        "graph": {
            "ok": True,
            "missing": False,
            "nodes": None,
            "added": None,
            "pendingIds": ["a.py#f", "b.py#g"],
        }
    }
    compact_no_ctx = graft._compact_freshness(no_context)
    assert "context" not in compact_no_ctx
    assert compact_no_ctx == {
        "fresh": True,
        "graph": {
            "ok": True,
            "missing": False,
            "nodes": 0,
            "added": 0,
            "removed": 0,
            "changed": 0,
            "stale": 0,
            "pending": 2,
        },
    }

    # ``ok=True`` with ``missing=True`` is not fresh; absent ``pending`` and ``pendingIds`` -> 0.
    missing_graph = {"graph": {"ok": True, "missing": True}}
    assert graft._compact_freshness(missing_graph)["fresh"] is False
    assert graft._compact_freshness(missing_graph)["graph"]["pending"] == 0


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "not-a-dict",
        {},
        {"graph": None},
        {"graph": []},
        {"graph": {"missing": False}},
        {"graph": {"ok": True}},
        {"graph": {"ok": "false", "missing": False}},
        {"graph": {"ok": 1, "missing": False}},
        {"graph": {"ok": True, "missing": "false"}},
        {"graph": {"ok": True, "missing": 0}},
        {"graph": {"ok": True, "missing": False, "nodes": True}},
        {"graph": {"ok": True, "missing": False, "nodes": -1}},
        {"graph": {"ok": True, "missing": False, "nodes": 1.5}},
        {"graph": {"ok": True, "missing": False, "nodes": "5"}},
        {"graph": {"ok": True, "missing": False, "nodes": []}},
        {"graph": {"ok": True, "missing": False, "pending": False}},
        {"graph": {"ok": True, "missing": False, "pending": -1}},
        {"graph": {"ok": True, "missing": False, "pending": []}},
        {"graph": {"ok": True, "missing": False, "added": True}},
        {"graph": {"ok": True, "missing": False, "added": -1}},
        {"graph": {"ok": True, "missing": False, "added": "2"}},
        {"graph": {"ok": True, "missing": False, "pendingIds": "bad"}},
        {"graph": {"ok": True, "missing": False, "pendingIds": True}},
        {"graph": {"ok": True, "missing": False, "pendingIds": -1}},
        {"graph": {"ok": True, "missing": False}, "context": None},
        {"graph": {"ok": True, "missing": False}, "context": []},
        {"graph": {"ok": True, "missing": False}, "context": {"ok": True}},
        {
            "graph": {"ok": True, "missing": False},
            "context": {"ok": "false", "missing": False},
        },
        {
            "graph": {"ok": True, "missing": False},
            "context": {"ok": True, "missing": 1},
        },
    ],
)
def test_compact_freshness_rejects_invalid_payloads(payload) -> None:
    with pytest.raises(ValueError, match="invalid freshness payload"):
        graft._compact_freshness(payload)


def test_check_freshness_large_payload_and_output_limits(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """check_freshness accepts >1 MiB raw output, fails closed >16 MiB, and keeps 1 MiB for other tools."""
    workspace = tmp_path / "workspace"
    repo = workspace / "code"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("def alpha():\n    return 1\n")

    seen_limits: list[tuple[str, int | None]] = []
    next_stdout = {"value": "{}"}

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        if "build" in argv and "--check" not in argv:
            (graft._root(workspace) / "code" / "graph").mkdir(
                parents=True, exist_ok=True
            )
            return subprocess.CompletedProcess(argv, 0, "", "")
        tool_flag = "check_freshness" if "--check" in argv else argv[3]
        seen_limits.append((tool_flag, max_output))
        return subprocess.CompletedProcess(argv, 0, next_stdout["value"], "")

    monkeypatch.setattr(graft, "_run", fake_run)
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "indexed"
    )

    # 1. >1 MiB freshness payload succeeds and compacts without logging paths.
    sample_symbol = "pkg/internal/sample_symbol_name.py#Func"
    big_ids = [f"{sample_symbol}_{i:05d}" for i in range(25_000)]
    big_payload = json.dumps(
        {
            "graph": {
                "ok": True,
                "missing": False,
                "nodes": len(big_ids),
                "added": [],
                "removed": [],
                "changed": [],
                "stale": [],
                "pending": len(big_ids),
                "pendingIds": big_ids,
            }
        }
    )
    raw_bytes = len(big_payload.encode("utf-8"))
    assert raw_bytes > graft.MAX_OUTPUT
    assert raw_bytes < graft._FRESHNESS_MAX_OUTPUT
    next_stdout["value"] = big_payload

    with capture_main_logs(caplog, logging.DEBUG, logger=graft.logger):
        res = graft.query_repo(workspace, "code", "check_freshness", {})

    assert res == {
        "status": "ok",
        "result": {
            "fresh": True,
            "graph": {
                "ok": True,
                "missing": False,
                "nodes": 25_000,
                "added": 0,
                "removed": 0,
                "changed": 0,
                "stale": 0,
                "pending": 25_000,
            },
        },
    }
    assert seen_limits[-1] == ("check_freshness", graft._FRESHNESS_MAX_OUTPUT)
    assert any(
        f"Compacted check_freshness payload ({raw_bytes} raw bytes)" in rec.message
        for rec in caplog.records
    )
    assert all(sample_symbol not in rec.message for rec in caplog.records)

    # 2. >16 MiB freshness payload fails closed with truncated=True.
    oversized_freshness = (
        '{"graph":{"ok":true,"missing":false,"nodes":1,"pendingIds":["'
        + ("x" * (graft._FRESHNESS_MAX_OUTPUT + 64))
        + '"]}}'
    )
    next_stdout["value"] = oversized_freshness
    assert graft.query_repo(workspace, "code", "check_freshness", {}) == {
        "status": "failed",
        "reason": "_Limit",
        "truncated": True,
    }

    # 3. Non-freshness query keeps the 1 MiB MAX_OUTPUT cap.
    next_stdout["value"] = json.dumps(
        {"hits": [{"file": "a.py", "pad": "y" * graft.MAX_OUTPUT}]}
    )
    assert graft.query_repo(workspace, "code", "find_code", {"query": "alpha"}) == {
        "status": "failed",
        "reason": "_Limit",
        "truncated": True,
    }
    assert seen_limits[-1] == ("ask", graft.MAX_OUTPUT)


def test_process_wide_graft_build_concurrency_cap_across_jobs(tmp_path, monkeypatch):
    """Concurrent index_repositories() calls share one process-wide build slot limit."""
    from concurrent.futures import ThreadPoolExecutor

    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    repos1 = {}
    repos2 = {}
    for idx in range(3):
        r1 = ws1 / f"repo{idx}"
        r1.mkdir(parents=True)
        git(r1, "init")
        (r1 / "a.py").write_text(f"x = {idx}\n")
        _commit(r1, "init")
        repos1[f"repo{idx}"] = r1

        r2 = ws2 / f"repo{idx}"
        r2.mkdir(parents=True)
        git(r2, "init")
        (r2 / "b.py").write_text(f"y = {idx}\n")
        _commit(r2, "init")
        repos2[f"repo{idx}"] = r2

    monkeypatch.setattr(graft, "max_concurrent_graft_builds", lambda: 2)
    lock = threading.Lock()
    active = 0
    peak = 0
    active_scans = 0
    peak_scans = 0
    both_entered = threading.Event()
    calls = 0
    real_sources = graft._sources

    def counting_sources(repo, deadline=None):
        nonlocal active_scans, peak_scans
        with lock:
            active_scans += 1
            peak_scans = max(peak_scans, active_scans)
        try:
            time.sleep(0.03)
            return real_sources(repo, deadline)
        finally:
            with lock:
                active_scans -= 1

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        nonlocal active, peak, calls
        with lock:
            active += 1
            calls += 1
            peak = max(peak, active)
            if active == 2:
                both_entered.set()
        try:
            time.sleep(0.08)
            Path(argv[2]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(argv, 0, "", "")
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(graft, "_sources", counting_sources)
    monkeypatch.setattr(graft, "_run", fake_run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(graft.index_repositories, ws1, repos1)
        f2 = pool.submit(graft.index_repositories, ws2, repos2)
        out1 = f1.result(timeout=10)
        out2 = f2.result(timeout=10)

    assert both_entered.is_set()
    assert calls == 6
    assert peak == 2
    assert peak_scans <= 2
    assert all(v["status"] == "indexed" for v in out1.values())
    assert all(v["status"] == "indexed" for v in out2.values())
    assert graft._active_builds == 0
    assert graft._build_waiters == []


def test_post_slot_timeout_is_not_consumed_by_queue_wait(tmp_path, monkeypatch):
    """A queued build reads graft_build_timeout_seconds AFTER slot acquisition
    and receives its full timeout without subtracting queue wait time."""
    from concurrent.futures import ThreadPoolExecutor

    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    r1 = ws1 / "first"
    r2 = ws2 / "second"
    for repo in (r1, r2):
        repo.mkdir(parents=True)
        git(repo, "init")
        (repo / "a.py").write_text("x = 1\n")
        _commit(repo, "init")

    timeout_setting = {"value": 42}
    monkeypatch.setattr(graft, "max_concurrent_graft_builds", lambda: 1)
    monkeypatch.setattr(
        graft, "graph_build_timeout_seconds", lambda: timeout_setting["value"]
    )
    first_started = threading.Event()
    release_first = threading.Event()
    observed_timeouts: dict[str, float] = {}
    second_started_at: list[float] = []

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        name = Path(argv[2]).parent.name
        observed_timeouts[name] = timeout
        if name == "first":
            first_started.set()
            assert release_first.wait(timeout=5)
        else:
            second_started_at.append(time.monotonic())
        Path(argv[2]).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", fake_run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(graft.index_repositories, ws1, {"first": r1})
        assert first_started.wait(timeout=5)
        submitted_at = time.monotonic()
        f2 = pool.submit(graft.index_repositories, ws2, {"second": r2})
        # Wait until "second" is genuinely queued in _acquire_build_slot while timeout is still 42.
        wait_deadline = time.monotonic() + 5.0
        while not graft._build_waiters and time.monotonic() < wait_deadline:
            time.sleep(0.01)
        assert graft._build_waiters, "second build never entered the build-slot queue"
        time.sleep(0.15)
        # Mutate the timeout setting while "second" is queued, BEFORE releasing "first".
        # If the timeout were read pre-slot, "second" would see 42 instead of 99.
        timeout_setting["value"] = 99
        release_first.set()
        assert f1.result(timeout=5)["first"]["status"] == "indexed"
        assert f2.result(timeout=5)["second"]["status"] == "indexed"

    assert second_started_at and second_started_at[0] - submitted_at >= 0.15
    assert observed_timeouts == {"first": 42, "second": 99}
    assert graft._active_builds == 0
    assert graft._build_waiters == []


def test_deadline_expiry_while_waiting_for_build_slot_skips_without_running_trail(
    tmp_path, monkeypatch, caplog
):
    """A caller deadline expiring in the build-slot queue skips without launching trail."""
    from concurrent.futures import ThreadPoolExecutor

    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    r1 = ws1 / "holder"
    r2 = ws2 / "waiter"
    for repo in (r1, r2):
        repo.mkdir(parents=True)
        git(repo, "init")
        (repo / "a.py").write_text("x = 1\n")
        _commit(repo, "init")

    monkeypatch.setattr(graft, "max_concurrent_graft_builds", lambda: 1)
    holder_started = threading.Event()
    release_holder = threading.Event()
    launched: list[str] = []

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        name = Path(argv[2]).parent.name
        launched.append(name)
        if name == "holder":
            holder_started.set()
            assert release_holder.wait(timeout=5)
        Path(argv[2]).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", fake_run)

    with (
        ThreadPoolExecutor(max_workers=2) as pool,
        capture_main_logs(caplog, logging.INFO, logger=graft.logger),
    ):
        f1 = pool.submit(graft.index_repositories, ws1, {"holder": r1})
        assert holder_started.wait(timeout=5)
        try:
            waiter_out = graft.index_repositories(
                ws2, {"waiter": r2}, deadline=time.monotonic() + 0.15
            )
        finally:
            release_holder.set()
        assert f1.result(timeout=5)["holder"]["status"] == "indexed"

    assert waiter_out["waiter"] == {"status": "skipped", "reason": "deadline"}
    assert launched == ["holder"]
    assert "trail build not started" in caplog.text
    assert graft._active_builds == 0


def test_runtime_increase_of_max_concurrent_graft_builds_wakes_queued_build(
    tmp_path, monkeypatch
):
    """Raising max_concurrent_graft_builds wakes a waiting deadline=None build promptly."""
    from concurrent.futures import ThreadPoolExecutor

    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    r1 = ws1 / "holder"
    r2 = ws2 / "waiter"
    for repo in (r1, r2):
        repo.mkdir(parents=True)
        git(repo, "init")
        (repo / "a.py").write_text("x = 1\n")
        _commit(repo, "init")

    limit = {"value": 1}
    monkeypatch.setattr(graft, "max_concurrent_graft_builds", lambda: limit["value"])
    holder_started = threading.Event()
    waiter_started = threading.Event()
    release_holder = threading.Event()

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        name = Path(argv[2]).parent.name
        if name == "holder":
            holder_started.set()
            assert release_holder.wait(timeout=5)
        else:
            waiter_started.set()
        Path(argv[2]).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", fake_run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(graft.index_repositories, ws1, {"holder": r1})
        assert holder_started.wait(timeout=5)
        f2 = pool.submit(graft.index_repositories, ws2, {"waiter": r2})
        # Let waiter enter the condition wait while limit is still 1.
        time.sleep(0.15)
        assert not waiter_started.is_set()

        raised_at = time.monotonic()
        limit["value"] = 2
        try:
            assert waiter_started.wait(timeout=1.5), (
                "queued build did not wake promptly after raising max_concurrent_graft_builds"
            )
            elapsed = time.monotonic() - raised_at
            assert elapsed <= 1.5
            assert f2.result(timeout=5)["waiter"]["status"] == "indexed"
        finally:
            release_holder.set()
        assert f1.result(timeout=5)["holder"]["status"] == "indexed"

    assert graft._active_builds == 0
    assert graft._build_waiters == []


def test_runtime_increase_speeds_up_already_running_single_job(tmp_path, monkeypatch):
    """Raising max_concurrent_graft_builds wakes queued repos within the SAME job."""
    from concurrent.futures import ThreadPoolExecutor

    workspace = tmp_path / "ws"
    repos = {}
    for name in ("repo_a", "repo_b"):
        repo = workspace / name
        repo.mkdir(parents=True)
        git(repo, "init")
        (repo / "a.py").write_text(f"name = {name!r}\n")
        _commit(repo, "init")
        repos[name] = repo

    limit = {"value": 1}
    monkeypatch.setattr(graft, "max_concurrent_graft_builds", lambda: limit["value"])
    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()
    order_lock = threading.Lock()
    started_names: list[str] = []

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        name = Path(argv[2]).parent.name
        with order_lock:
            is_first = len(started_names) == 0
            started_names.append(name)
        if is_first:
            first_started.set()
            assert release_first.wait(timeout=5)
        else:
            second_started.set()
        Path(argv[2]).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", fake_run)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(graft.index_repositories, workspace, repos)
        assert first_started.wait(timeout=5)
        wait_deadline = time.monotonic() + 5.0
        while not graft._build_waiters and time.monotonic() < wait_deadline:
            time.sleep(0.01)
        assert graft._build_waiters, "second repo in same job did not reach _build_slot"
        assert not second_started.is_set()

        limit["value"] = 2
        try:
            assert second_started.wait(timeout=1.5), (
                "second repo in already-running job did not wake after raising limit"
            )
        finally:
            release_first.set()
        outcomes = fut.result(timeout=5)

    assert all(v["status"] == "indexed" for v in outcomes.values())
    assert graft._active_builds == 0
    assert graft._build_waiters == []


def test_bounded_deadline_build_prioritized_over_queued_unbounded_analysis(
    tmp_path, monkeypatch
):
    """Interactive bounded-deadline builds (chat) are admitted ahead of queued
    unbounded analysis builds when a slot frees, and same-class waiters run FIFO."""
    from concurrent.futures import ThreadPoolExecutor

    workspaces = {}
    for label in ("holder", "analysis_1", "analysis_2", "chat"):
        ws = tmp_path / f"ws_{label}"
        repo = ws / label
        repo.mkdir(parents=True)
        git(repo, "init")
        (repo / "a.py").write_text(f"label = {label!r}\n")
        _commit(repo, "init")
        workspaces[label] = (ws, {label: repo})

    monkeypatch.setattr(graft, "max_concurrent_graft_builds", lambda: 1)
    holder_started = threading.Event()
    release_holder = threading.Event()
    admission_order: list[str] = []
    order_lock = threading.Lock()

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        name = Path(argv[2]).parent.name
        with order_lock:
            admission_order.append(name)
        if name == "holder":
            holder_started.set()
            assert release_holder.wait(timeout=5)
        Path(argv[2]).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(graft, "_run", fake_run)

    def wait_for_waiters(count: int) -> None:
        deadline = time.monotonic() + 5.0
        while len(graft._build_waiters) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(graft._build_waiters) >= count

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_holder = pool.submit(graft.index_repositories, *workspaces["holder"])
        assert holder_started.wait(timeout=5)

        f_a1 = pool.submit(graft.index_repositories, *workspaces["analysis_1"])
        wait_for_waiters(1)

        f_a2 = pool.submit(graft.index_repositories, *workspaces["analysis_2"])
        wait_for_waiters(2)

        f_chat = pool.submit(
            graft.index_repositories,
            *workspaces["chat"],
            deadline=time.monotonic() + 30.0,
        )
        wait_for_waiters(3)

        release_holder.set()
        for fut in (f_holder, f_a1, f_a2, f_chat):
            out = fut.result(timeout=5)
            assert all(v["status"] == "indexed" for v in out.values())

    assert admission_order == ["holder", "chat", "analysis_1", "analysis_2"]
    assert graft._active_builds == 0
    assert graft._build_waiters == []


def test_graph_lock_seconds_scales_and_caps_at_max(monkeypatch):
    """graph_lock_seconds() tracks 2 * graft_build_timeout_seconds, capped at 600s."""
    monkeypatch.setattr(graft, "graph_build_timeout_seconds", lambda: 120)
    assert graft.graph_lock_seconds() == 240

    monkeypatch.setattr(graft, "graph_build_timeout_seconds", lambda: 250)
    assert graft.graph_lock_seconds() == 500

    monkeypatch.setattr(graft, "graph_build_timeout_seconds", lambda: 1800)
    assert graft.graph_lock_seconds() == graft.MAX_GRAPH_LOCK_SECONDS == 600


def test_raising_graft_build_timeout_retries_timed_out_build_immediately(
    tmp_path, monkeypatch
):
    """Build TimeoutError stamps build_timeout; raising timeout bypasses 24h backoff."""
    workspace = tmp_path / "workspace"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    git(repo, "init")
    (repo / "a.py").write_text("x = 1\n")
    head = _commit(repo, "init")

    timeout_val = {"value": 120}
    monkeypatch.setattr(
        graft, "graph_build_timeout_seconds", lambda: timeout_val["value"]
    )
    monkeypatch.setattr(
        graft,
        "_run",
        lambda argv, **k: (_ for _ in ()).throw(TimeoutError("trail build timed out")),
    )

    outcome = graft.index_repositories(workspace, {"repo": repo})["repo"]
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "TimeoutError"

    failed = json.loads((graft._root(workspace) / "repo" / "failed.json").read_text())
    assert failed["head"] == head
    assert failed["build_timeout"] == 120
    # Same timeout -> still backed off.
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}

    # Lowering or keeping timeout equal -> still backed off.
    timeout_val["value"] = 60
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}

    # Raising timeout -> immediately eligible for retry on the same HEAD.
    timeout_val["value"] = 300
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {"repo": repo}

    # Non-build TimeoutError (e.g. _sources timeout) must NOT stamp build_timeout.
    def timeout_sources(_path, deadline=None):
        raise TimeoutError("source scan timed out")

    monkeypatch.setattr(graft, "_sources", timeout_sources)
    graft.index_repositories(workspace, {"repo": repo})
    failed_sources = json.loads(
        (graft._root(workspace) / "repo" / "failed.json").read_text()
    )
    assert "build_timeout" not in failed_sources
    timeout_val["value"] = 600
    assert graft.roots_needing_index(workspace, {"repo": repo}) == {}
