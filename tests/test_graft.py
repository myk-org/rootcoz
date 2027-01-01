"""Bounded Graft snapshots, read-only query routing, analysis wiring, and output shapes."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from rootcoz import temp_paths
from rootcoz.engine import core, graft, graft_http, session_tools
from rootcoz.models import FailedTest
from tests.conftest import capture_main_logs

_GRAFT_FIXTURES = Path(__file__).parent / "fixtures" / "graft"
_FIXTURE_MANIFEST = {
    "simple_logger/__init__.py",
    "simple_logger/logger.py",
    "simple_logger/tests/__init__.py",
    "simple_logger/tests/test_logger.py",
}
_GRAPH_TOOLS = [
    {"name": n, "description": "graph", "parameters": {}}
    for n in (
        "graft_find_code",
        "graft_find_all",
        "graft_file_api",
        "graft_trace_calls",
        "graft_check_freshness",
        "graft_repo_map",
    )
]


def _raise(exc: BaseException) -> Callable[..., object]:
    def _fn(*_args: object, **_kwargs: object) -> object:
        raise exc

    return _fn


@pytest.fixture
def graft_tree(tmp_path: Path) -> tuple[Path, Path]:
    """A workspace, its sibling graph root and one snapshot, as a build leaves them."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = graft._root(workspace)
    root.mkdir()
    (root / "snapshot.py").write_text("source")
    return workspace, root


@contextmanager
def _builder_holding(workspace: Path) -> Iterator[threading.Event]:
    """Hold ``workspace``'s install lock from another thread, as a live build does."""
    entered, release = threading.Event(), threading.Event()

    def build() -> None:
        with temp_paths.workspace_lock(workspace):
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
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-q",
        "-m",
        message,
    )
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=repo, text=True
    ).strip()


def _make_repo(
    workspace: Path,
    name: str = "code",
    files: dict[str, str | bytes] | None = None,
    *,
    commit: bool = False,
) -> Path:
    repo = workspace / name
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init")
    for rel, content in (files or {"a.py": "pass\n"}).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content)
    if commit:
        _commit(repo, "init")
    return repo


def _read_marker(workspace: Path, name: str, filename: str) -> dict:
    return json.loads((graft._root(workspace) / name / filename).read_text())


def _wait_for_waiters(count: int = 1) -> None:
    deadline = time.monotonic() + 5.0
    while len(graft._build_waiters) < count and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(graft._build_waiters) >= count


@pytest.fixture
def fake_trail(monkeypatch: pytest.MonkeyPatch):
    """Patch ``graft._run`` with a controllable fake ``trail`` subprocess."""

    def install(
        stdout: str | dict = "{}",
        *,
        build_bytes: int = 0,
        on_run: Callable | None = None,
    ) -> list[tuple[list[str], Path, float]]:
        calls: list[tuple[list[str], Path, float]] = []

        def _run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
            calls.append((argv, cwd, timeout))
            if on_run is not None:
                res = on_run(argv, cwd=cwd, timeout=timeout, max_output=max_output)
                if res is not None:
                    return res
            if "build" in argv and "--check" not in argv:
                graph = Path(argv[2])
                graph.mkdir(parents=True, exist_ok=True)
                if build_bytes:
                    (graph / "data").write_bytes(b"x" * build_bytes)
                return subprocess.CompletedProcess(argv, 0, "", "")
            body = stdout if isinstance(stdout, str) else json.dumps(stdout)
            return subprocess.CompletedProcess(argv, 0, body, "")

        monkeypatch.setattr(graft, "_run", _run)
        return calls

    return install


@pytest.fixture
def build_gate(monkeypatch: pytest.MonkeyPatch, fake_trail):
    """Install a 1-slot controllable build gate where the first repo blocks until released."""
    limit = {"value": 1}
    monkeypatch.setattr(graft, "max_concurrent_graft_builds", lambda: limit["value"])
    first_started, second_started = threading.Event(), threading.Event()
    release_first = threading.Event()
    lock = threading.Lock()
    order: list[str] = []
    timeouts: dict[str, float] = {}
    second_started_at: list[float] = []

    def on_run(argv, *, timeout, **_kwargs):
        name = Path(argv[2]).parent.name
        with lock:
            is_first = not order
            order.append(name)
            timeouts[name] = timeout
        if is_first:
            first_started.set()
            assert release_first.wait(timeout=5)
        else:
            second_started_at.append(time.monotonic())
            second_started.set()

    fake_trail(on_run=on_run)
    return {
        "limit": limit,
        "first_started": first_started,
        "second_started": second_started,
        "release": release_first,
        "order": order,
        "timeouts": timeouts,
        "second_started_at": second_started_at,
    }


@pytest.fixture
def captured_analysis(monkeypatch: pytest.MonkeyPatch):
    """Run one analysis and capture the prompt and kwargs the AI session receives."""
    seen: dict[str, object] = {}

    async def fake_call_ai_once(prompt, **kwargs):
        seen["prompt"] = prompt
        seen.update(kwargs)
        return core.AIResult(
            success=True,
            text=json.dumps({"classification": "CODE ISSUE", "details": "test"}),
        )

    monkeypatch.setattr(core, "call_ai_once", fake_call_ai_once)
    monkeypatch.setattr(core, "update_progress_phase", AsyncMock())

    async def run(tmp_path: Path) -> dict[str, object]:
        await core.run_single_ai_analysis(
            failures=[FailedTest(test_name="t", error_message="err", stack_trace="tb")],
            console_context="out",
            repo_path=tmp_path,
            ai_provider="gemini",
            ai_model="pro",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="job-1",
        )
        return seen

    return run


def test_index_only_git_visible_files_and_external_graph(tmp_path, fake_trail):
    workspace = tmp_path / "workspace"
    repo = _make_repo(
        workspace,
        files={
            ".gitignore": "ignored.py\n",
            "tracked.py": "def tracked(): pass\n",
            "ignored.py": "secret\n",
            "untracked.py": "def untracked(): pass\n",
            "a:b.py": "pass\n",
        },
    )
    (repo / "link.py").symlink_to(repo / "tracked.py")
    git(repo, "add", "tracked.py", ".gitignore")
    payload = {
        "hits": [{"file": "tracked.py"}, {"file": "a:b.py"}, {"pointer": "a:b.py:3"}]
    }
    calls = fake_trail(payload)

    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "indexed"
    )
    snapshot = graft._root(workspace) / "code" / "snapshot"
    assert sorted(p.name for p in snapshot.iterdir()) == [
        ".gitignore",
        "a:b.py",
        "tracked.py",
        "untracked.py",
    ]
    assert not snapshot.is_relative_to(workspace)
    assert calls[0][0][1] == "--dir" and calls[0][1] == snapshot
    assert graft.query_repo(workspace, "code", "find_code", {"query": "tracked"}) == {
        "status": "ok",
        "result": payload,
    }
    assert "--no-refresh" in calls[1][0]
    graft.query_repo(workspace, "code", "check_freshness", {})
    assert calls[-1][0][3:6] == ["build", "--check", "--json"]
    assert "--no-refresh" not in calls[-1][0]


def test_rejects_outside_results_and_invalid_commands(tmp_path, fake_trail):
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace, files={"ok.py": "pass"})
    fake_trail({"hits": [{"file": "../escape.py"}]})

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


def test_dedup_and_source_invalidation(tmp_path, fake_trail):
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace, files={"a.py": "old"})
    calls = fake_trail({"hits": [{"file": "a.py:1"}]})

    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "indexed"
    )
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "unchanged"
    )
    assert sum(1 for argv, _, _ in calls if "build" in argv) == 1
    (repo / "a.py").write_text("new")  # same size, possibly same mtime
    assert (
        graft.query_repo(workspace, "code", "find_code", {"query": "a"})["status"]
        == "stale"
    )
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "indexed"
    )
    assert sum(1 for argv, _, _ in calls if "build" in argv) == 2
    (repo / "added.py").write_text("more")
    assert graft.query_repo(workspace, "code", "repo_map", {})["status"] == "stale"


@pytest.mark.parametrize("committed", [False, True])
def test_failed_marker_backoff_and_reset(committed, tmp_path, monkeypatch):
    """Uncommitted repos key failed.json on manifest; committed repos key on HEAD
    and reset on new commit, uncommitted edits (transient), budget/timeout raises."""
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace, "repo", {"a.py": "x = 1\n"}, commit=committed)
    roots = {"repo": repo}

    def index() -> dict:
        return graft.index_repositories(workspace, roots)["repo"]

    def needing() -> dict[str, Path]:
        return graft.roots_needing_index(workspace, roots)

    if not committed:
        builds: list[list[str]] = []

        def failing_run(argv, **kwargs):
            builds.append(argv)
            raise subprocess.CalledProcessError(1, argv)

        monkeypatch.setattr(graft, "_run", failing_run)
        assert index()["status"] == "failed"
        marker = graft._root(workspace) / "repo" / "failed.json"
        failed = json.loads(marker.read_text())
        assert failed["manifest"] == graft._sources(repo)
        assert failed["retry_after"] > time.time()
        assert not (marker.parent / "graph").exists()
        assert needing() == {} and len(builds) == 1

        (repo / "a.py").write_text("x = 2\n")
        assert needing() == roots and index()["status"] == "failed"
        assert len(builds) == 2 and needing() == {}
        marker.unlink()
        assert needing() == roots
        return

    c1 = graft._repo_head(repo)
    now = 1_700_000_000.0
    monkeypatch.setattr(graft.time, "time", lambda: now)
    original_sources = graft._sources
    timeout_val = {"value": 120}
    monkeypatch.setattr(
        graft, "graph_build_timeout_seconds", lambda: timeout_val["value"]
    )

    # 1. _sources TimeoutError skips _source_stamp, holds 24h on C1, ignores
    #    build_timeout raise, and resets immediately on C2.
    monkeypatch.setattr(graft, "_sources", _raise(TimeoutError("scan timeout")))
    monkeypatch.setattr(
        graft, "_source_stamp", _raise(AssertionError("_source_stamp must not run"))
    )
    out = index()
    assert out["status"] == "failed" and out["reason"] == "TimeoutError"
    failed = _read_marker(workspace, "repo", "failed.json")
    assert failed["head"] == c1 and failed["stamp"] is None
    assert "build_timeout" not in failed
    assert failed["retry_after"] > now + graft.FAILED_RETRY_SECONDS

    now += graft.FAILED_RETRY_SECONDS + 60
    timeout_val["value"] = 600
    assert needing() == {}
    (repo / "a.py").write_text("x = 2\n")
    c2 = _commit(repo, "c2")
    assert c2 != c1 and needing() == roots

    # 2. Transient CalledProcessError keeps 300s TTL and retries on uncommitted edits.
    monkeypatch.setattr(graft, "_sources", original_sources)
    monkeypatch.setattr(
        graft, "_run", _raise(subprocess.CalledProcessError(1, ["trail"]))
    )
    assert index()["status"] == "failed"
    failed_build = _read_marker(workspace, "repo", "failed.json")
    assert failed_build["head"] == c2
    assert now < failed_build["retry_after"] <= now + graft.FAILED_RETRY_SECONDS + 5
    assert needing() == {}

    (repo / "a.py").write_text("x = 3\n")
    assert needing() == roots
    index()
    assert needing() == {}
    (repo / "untracked_fix.py").write_text("y = 1\n")
    assert needing() == roots

    # 3. Budget _Limit records budget_limit and resets when budget rises; non-budget does not.
    c3 = _commit(repo, "c3")
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 1000)
    monkeypatch.setattr(graft, "_run", _raise(graft._Limit("workspace graph budget")))
    limit_fail = index()
    assert limit_fail["status"] == "failed" and limit_fail["truncated"] is True
    failed_limit = _read_marker(workspace, "repo", "failed.json")
    assert failed_limit["head"] == c3 and failed_limit["budget_limit"] == 1000
    assert failed_limit["retry_after"] > now + graft.FAILED_RETRY_SECONDS
    assert needing() == {}
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 2000)
    assert needing() == roots

    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 1000)
    monkeypatch.setattr(graft, "_run", _raise(graft._Limit("graph disk limit")))
    index()
    assert "budget_limit" not in _read_marker(workspace, "repo", "failed.json")
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 2000)
    assert needing() == {}

    # 4. Build _run TimeoutError stamps build_timeout; raising it retries on same HEAD.
    (repo / "a.py").write_text("x = 4\n")
    c4 = _commit(repo, "c4")
    timeout_val["value"] = 120
    monkeypatch.setattr(graft, "_run", _raise(TimeoutError("trail build timed out")))
    build_to = index()
    assert build_to["status"] == "failed" and build_to["reason"] == "TimeoutError"
    failed_to = _read_marker(workspace, "repo", "failed.json")
    assert failed_to["head"] == c4 and failed_to["build_timeout"] == 120
    assert needing() == {}
    timeout_val["value"] = 60
    assert needing() == {}
    timeout_val["value"] = 300
    assert needing() == roots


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


def test_parallel_builds_and_isolation(tmp_path, fake_trail):
    workspace = tmp_path / "workspace"
    repos = {n: _make_repo(workspace, n, {"source.py": n}) for n in ("a", "b", "c")}
    active = peak = started = 0
    lock = threading.Lock()
    overlapping = threading.Barrier(2)

    def on_run(argv, **kwargs):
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

    fake_trail(on_run=on_run)
    assert all(
        item["status"] == "indexed"
        for item in graft.index_repositories(workspace, repos).values()
    )
    assert peak >= 2, peak


def test_effective_repositories_all_indexed_discoverable_and_refreshable(
    tmp_path, fake_trail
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
            _make_repo(target.parent, target.name)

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

    setup = asyncio.run(exercise())
    fake_trail()
    roots = setup.cloned_repos
    assert len(roots) == 14 and {r.name for r in effective} <= roots.keys()
    assert graft.roots_needing_index(setup.repo_path, roots) == roots
    expected_indexed = dict.fromkeys(roots, "indexed")
    assert {
        k: v["status"]
        for k, v in graft.index_repositories(setup.repo_path, roots).items()
    } == expected_indexed
    assert graft.indexed_roots(setup.repo_path) == roots
    assert graft.roots_needing_index(setup.repo_path, roots) == {}
    for repo in roots.values():
        (repo / "a.py").write_text("changed")
    assert graft.roots_needing_index(setup.repo_path, roots) == roots
    assert {
        k: v["status"]
        for k, v in graft.index_repositories(setup.repo_path, roots).items()
    } == expected_indexed
    assert graft.indexed_roots(setup.repo_path) == roots
    assert graft.roots_needing_index(setup.repo_path, roots) == {}


@pytest.mark.parametrize("same_workspace", [False, True])
def test_workspace_build_serialization_and_isolation(
    same_workspace, tmp_path, monkeypatch
):
    """Unrelated workspaces build independently; same workspace never overlaps."""
    entered, release = threading.Event(), threading.Event()
    active = peak = 0
    calls: list[str] = []

    def index(workspace, root, name, repo, *args):
        nonlocal active, peak
        calls.append(name)
        if same_workspace:
            active += 1
            peak = max(peak, active)
            entered.set()
            assert release.wait(3)
            active -= 1
        elif workspace.name == "slow":
            entered.set()
            assert release.wait(3)
        return {"status": "indexed"}

    monkeypatch.setattr(graft, "_index_one", index)
    ws1 = tmp_path / ("work" if same_workspace else "slow")
    ws2 = ws1 if same_workspace else tmp_path / "fast"
    roots2 = (
        {"a": tmp_path} if same_workspace else {str(i): tmp_path for i in range(14)}
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(graft.index_repositories, ws1, {"a": tmp_path})
        assert entered.wait(2)
        second = pool.submit(graft.index_repositories, ws2, roots2)
        try:
            if same_workspace:
                time.sleep(0.05)
                assert peak == 1
            else:
                res = second.result(timeout=2)
                assert len(res) == 14 and all(
                    r["status"] == "indexed" for r in res.values()
                )
        finally:
            release.set()
        first_res = first.result(timeout=2)
        if same_workspace:
            assert first_res == second.result(timeout=2) and peak == 1
        else:
            assert len(calls) == 15


@pytest.mark.parametrize(
    "scenario", ["fresh_drops_oversized", "rebuild_preserves_existing"]
)
def test_workspace_budget_hard_bound(scenario, tmp_path, monkeypatch, fake_trail):
    """Budget caps fresh builds (dropping oversized output) and rebuilds (preserving old graph)."""
    fake_trail(build_bytes=400)

    if scenario == "fresh_drops_oversized":
        workspace = tmp_path / "workspace"
        repo = _make_repo(workspace, "repo")
        monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 100_000)
        assert (
            graft.index_repositories(workspace, {"repo": repo})["repo"]["status"]
            == "indexed"
        )
        tight = tmp_path / "tight"
        tight_repo = _make_repo(tight, "repo")
        monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 200)
        assert graft.index_repositories(tight, {"repo": tight_repo})["repo"] == {
            "status": "skipped",
            "reason": "workspace graph budget",
        }
        assert not (graft._root(tight) / "repo" / "graph").exists()
        assert (graft._root(tight) / "repo" / "budget.json").exists()
        return

    deterministic_disk_size(monkeypatch)
    workspace = tmp_path / "workspace"
    repos = {n: _make_repo(workspace, n, {"a.py": "old"}) for n in ("a", "b")}
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 2200)
    assert all(
        v["status"] == "indexed"
        for v in graft.index_repositories(workspace, repos).values()
    )
    (repos["a"] / "a.py").write_text("new")
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 400)
    assert (
        graft.index_repositories(workspace, {"a": repos["a"]})["a"]["reason"]
        == "workspace graph budget"
    )
    dest = graft._root(workspace) / "a"
    assert (dest / "graph").is_dir()
    assert graft.query_repo(workspace, "a", "repo_map", {})["status"] == "stale"
    assert graft.roots_needing_index(workspace, {"a": repos["a"]}) == {}
    marker = dest / "budget.json"
    marker.write_text(json.dumps({**json.loads(marker.read_text()), "retry_after": 0}))
    assert graft.roots_needing_index(workspace, {"a": repos["a"]}) == {"a": repos["a"]}


def test_malformed_other_graph_does_not_block_build(tmp_path, monkeypatch, fake_trail):
    deterministic_disk_size(monkeypatch)
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace, "good")
    bad = graft._root(workspace) / "bad"
    bad.mkdir(parents=True)
    (bad / "data").write_bytes(b"x" * 100)
    (bad / "link").symlink_to(tmp_path / "outside")
    fake_trail()
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 2000)

    assert (
        graft.index_repositories(workspace, {"good": repo})["good"]["status"]
        == "indexed"
    )
    assert (bad / "link").is_symlink() and (bad / "data").exists()


def test_symlink_in_own_graph_is_rejected_without_following_it(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace, "bad")
    dest = graft._root(workspace) / "bad"
    dest.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    (dest / "link").symlink_to(outside)
    monkeypatch.setattr(graft, "_run", _raise(AssertionError("must not build")))
    assert (
        graft.index_repositories(workspace, {"bad": repo})["bad"]["status"] == "failed"
    )
    assert outside.read_text() == "untouched"


@pytest.mark.parametrize("reader", ["query_repo", "indexed_roots"])
def test_readers_wait_for_reindex(reader, tmp_path, monkeypatch, fake_trail):
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace, files={"a.py": "first"})
    fake_trail()
    graft.index_repositories(workspace, {"code": repo})
    (repo / "a.py").write_text("second")

    entered, release = threading.Event(), threading.Event()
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
        read_fut = (
            pool.submit(graft.query_repo, workspace, "code", "repo_map", {})
            if reader == "query_repo"
            else pool.submit(graft.indexed_roots, workspace)
        )
        try:
            time.sleep(0.05)
            assert not read_fut.done()
        finally:
            release.set()
        assert writer.result(timeout=2)["code"]["status"] == "indexed"
        out = read_fut.result(timeout=2)
        assert (
            out["status"] == "ok" if reader == "query_repo" else out == {"code": repo}
        )


@pytest.mark.parametrize(
    "mode",
    ["lock_clock_boundary", "lock_contention", "expired_scan", "slow_disk_walk"],
)
def test_query_deadline_enforced(mode, tmp_path, monkeypatch, fake_trail):
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace)

    if mode == "lock_clock_boundary":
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
            assert graft.query_repo(
                workspace, "code", "repo_map", {}, deadline=100.0
            ) == {"status": "failed", "reason": "TimeoutError", "truncated": False}
            assert calls == 2
        return

    if mode == "lock_contention":
        graft._root(workspace).mkdir()
        monkeypatch.setattr(graft, "QUERY_SECONDS", 0.05)
        with _builder_holding(workspace):
            start = time.monotonic()
            result = graft.query_repo(workspace, "code", "repo_map", {})
            assert time.monotonic() - start < 0.5 and result["reason"] == "TimeoutError"
        return

    fake_trail()
    graft.index_repositories(workspace, {"code": repo})
    if mode == "expired_scan":
        monkeypatch.setattr(graft, "QUERY_SECONDS", -1)
    else:
        original = graft._disk_size
        monkeypatch.setattr(
            graft,
            "_disk_size",
            lambda p, deadline=None, **kw: (
                time.sleep(0.06) if deadline is not None else None,
                original(p, deadline, **kw),
            )[1],
        )
        monkeypatch.setattr(graft, "QUERY_SECONDS", 0.05)

    assert (
        graft.query_repo(workspace, "code", "repo_map", {})["reason"] == "TimeoutError"
    )


@pytest.mark.parametrize(
    "mode", ["reap_abandons_then_deletes", "cleanup_waits_for_release"]
)
def test_reap_and_cleanup_graph_lock_behavior(mode, graft_tree, monkeypatch, caplog):
    workspace, root = graft_tree
    if mode == "reap_abandons_then_deletes":
        monkeypatch.setattr(graft, "graph_lock_seconds", lambda: 0.05)
        deleted: list[Path] = []
        original_delete = graft.delete_tree
        monkeypatch.setattr(graft, "delete_tree", lambda p: deleted.append(p) or (0, 0))
        with (
            _builder_holding(workspace),
            capture_main_logs(caplog, logging.WARNING, logger=graft.logger),
        ):
            assert graft.reap_graph("job-1", workspace) is temp_paths.ABANDON
        assert deleted == [] and root.exists()
        assert "graph-lock-timeout job_id=job-1" in caplog.text

        monkeypatch.setattr(graft, "delete_tree", original_delete)
        nbytes, _, _ = graft.reap_graph("job-1", workspace)
        assert nbytes > 0 and not root.exists()
        return

    with _builder_holding(workspace) as release:
        timer = threading.Timer(0.2, release.set)
        timer.start()
        try:
            started = time.monotonic()
            nbytes, _, _ = graft.cleanup_graph(workspace)
            waited = time.monotonic() - started
        finally:
            timer.cancel()
    assert waited >= 0.1 and nbytes > 0 and not root.exists()


def test_index_outcome_logs_are_sanitized():
    line = graft.log_index_outcomes(
        job_id="job-abc",
        outcomes={
            "code": {"status": "indexed", "files": 1},
            "/private/token": {"status": "failed", "reason": "/secret/path"},
            "limited": {"status": "failed", "reason": "_Limit", "truncated": True},
        },
    )
    assert line is not None
    assert all(
        tok in line
        for tok in (
            "job=job-abc",
            "code:indexed:none",
            "invalid:failed:error",
            "limited:failed:limit",
        )
    )
    assert "/private" not in line and "/secret" not in line


def test_rejects_pointer_symlink_and_scrubs_errors(tmp_path, monkeypatch, fake_trail):
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace)
    fake_trail({"hits": [{"file": "a.py", "pointer": "/private/host:1"}]})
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
        _raise(subprocess.CalledProcessError(1, "secret", output="/private/host")),
    )
    (repo / "a.py").unlink()
    (repo / "a.py").write_text("pass\n")
    response = graft.query_repo(workspace, "code", "repo_map", {})
    assert "/private" not in str(response) and "secret" not in str(response)


def test_bounded_subprocess_and_no_telemetry(tmp_path, monkeypatch):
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
    repo = _make_repo(workspace, files={"source.py": "pass"})
    outside = tmp_path / "outside"
    outside.mkdir()
    graft._root(workspace).symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(graft, "_run", _raise(AssertionError("Graft must not run")))
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "failed"
    )
    assert graft.query_repo(workspace, "code", "repo_map", {})["status"] == "skipped"
    assert list(outside.iterdir()) == []


def test_excludes_vendored_dependency_and_build_trees_from_sources_and_snapshot(
    tmp_path, fake_trail
):
    workspace = tmp_path / "workspace"
    repo = _make_repo(
        workspace,
        "repo",
        files={
            ".gitignore": "*.tmp\n",
            "build": "#!/bin/sh\necho ok\n",
            "main.go": "package main\nfunc Main() {}\n",
            "pkg/vendor.go": "package pkg\nfunc Helper() {}\n",
            "vendor/dep/lib.go": "package dep\nfunc Vendored() {}\n",
            "pkg/sub/vendor/nested.go": "package nested\n",
            "frontend/node_modules/pkg/index.js": "export const x = 1;\n",
            "dist/bundle.js": "console.log(1);\n",
            "__pycache__/mod.cpython-314.pyc": "bytecode",
        },
        commit=True,
    )
    expected = {".gitignore", "build", "main.go", "pkg/vendor.go"}
    sources = graft._sources(repo)
    assert set(sources) == expected

    fake_trail()
    outcome = graft.index_repositories(workspace, {"repo": repo})["repo"]
    assert outcome["status"] == "indexed" and outcome["files"] == 4

    snapshot = graft._root(workspace) / "repo" / "snapshot"
    assert sorted(
        str(p.relative_to(snapshot)) for p in snapshot.rglob("*") if p.is_file()
    ) == sorted(expected)

    stamp_before = graft._source_stamp(repo)
    (repo / "vendor/dep/lib.go").write_text("package dep\nfunc Changed() {}\n")
    assert graft._source_stamp(repo) == stamp_before and graft._sources(repo) == sources


def test_sources_opens_each_file_once_on_cache_miss(tmp_path, monkeypatch):
    payload = {"a.py": b"def alpha():\n    return 1\n", "b.py": b"x = 42\n"}
    repo = _make_repo(tmp_path / "workspace", "repo", files=payload, commit=True)

    graft._HASH_CACHE.clear()
    opens: dict[Path, int] = {}
    original_open = os.open

    def counting_open(path, flags, *args, **kwargs):
        resolved = Path(path).resolve()
        opens[resolved] = opens.get(resolved, 0) + 1
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(graft.os, "open", counting_open)
    manifest = graft._sources(repo)
    for name, content in payload.items():
        assert manifest[name] == hashlib.sha256(content).hexdigest()
        assert opens.get((repo / name).resolve(), 0) == 1


def test_head_keyed_budget_marker_backoff_and_resets(tmp_path, monkeypatch):
    """Budget refusals hold 24h on unchanged HEAD and reset on raised budget or new commit;
    shared-clock deadline refusals keep 300s TTL and reset immediately on new commit."""
    workspace = tmp_path / "workspace"
    repo = _make_repo(
        workspace, "repo", {"main.go": "package main\n" + "x" * 200}, commit=True
    )
    c1 = graft._repo_head(repo)
    dest = graft._root(workspace) / "repo"
    roots = {"repo": repo}
    now = 1_700_000_000.0
    monkeypatch.setattr(graft.time, "time", lambda: now)

    # 1. Workspace graph budget refusal at C1
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 160)
    monkeypatch.setattr(graft, "_run", _raise(AssertionError("must not build")))
    assert graft.index_repositories(workspace, roots)["repo"] == {
        "status": "skipped",
        "reason": "workspace graph budget",
    }
    marker = _read_marker(workspace, "repo", "budget.json")
    assert marker["head"] == c1 and marker["budget_limit"] == 160
    assert marker["retry_after"] > now + graft.FAILED_RETRY_SECONDS

    now += graft.FAILED_RETRY_SECONDS + 60
    assert graft.budget_marker_reason(dest, repo=repo) == "workspace graph budget"
    assert graft.roots_needing_index(workspace, roots) == {}

    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**6)
    assert graft.budget_marker_reason(dest, repo=repo) is None
    assert graft.roots_needing_index(workspace, roots) == roots

    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 160)
    graft.index_repositories(workspace, roots)
    assert graft.budget_marker_reason(dest, repo=repo) == "workspace graph budget"
    (repo / "main.go").write_text("package main\n// c2\n" + "x" * 200)
    c2 = _commit(repo, "c2")
    assert c2 != c1 and graft.budget_marker_reason(dest, repo=repo) is None
    assert graft.roots_needing_index(workspace, roots) == roots

    # 2. Deadline firing during _sources() records HEAD, keeps 300s TTL, resets on C3.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**9)
    fired = {"on": False}
    monkeypatch.setattr(
        graft, "_deadline_fired", lambda dl: fired["on"] and dl is not None
    )
    original_sources = graft._sources

    def timeout_sources(_path, deadline=None):
        fired["on"] = True
        raise TimeoutError("source scan timed out")

    monkeypatch.setattr(graft, "_sources", timeout_sources)
    assert graft.index_repositories(workspace, roots, deadline=time.monotonic() + 3600)[
        "repo"
    ] == {"status": "skipped", "reason": "deadline"}
    dl_marker = _read_marker(workspace, "repo", "budget.json")
    assert dl_marker["reason"] == "deadline" and dl_marker["head"] == c2
    assert now < dl_marker["retry_after"] <= now + graft.FAILED_RETRY_SECONDS + 5

    monkeypatch.setattr(graft, "_sources", original_sources)
    monkeypatch.setattr(graft, "_deadline_fired", lambda _dl: False)
    assert graft.budget_marker_reason(dest, repo=repo) == "deadline"
    (repo / "main.go").write_text("package main\n// c3\n" + "x" * 200)
    _commit(repo, "c3")
    assert graft.budget_marker_reason(dest, repo=repo) is None
    assert graft.roots_needing_index(workspace, roots) == roots

    # 3. Temporary sibling/peer budget squeeze keeps short 300s TTL.
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 1000)
    monkeypatch.setattr(graft, "_workspace_graph_size", lambda _r: 950)
    assert graft.index_repositories(workspace, roots)["repo"] == {
        "status": "skipped",
        "reason": "workspace graph budget",
    }
    squeeze = _read_marker(workspace, "repo", "budget.json")
    assert now < squeeze["retry_after"] <= now + graft.FAILED_RETRY_SECONDS + 5

    # 4. Already-expired deadline does not spawn git in _repo_head (timeout=0.0).
    monkeypatch.setattr(graft, "_bounded", _raise(AssertionError("git spawned")))
    assert graft._repo_head(repo, timeout=0.0) is None
    monkeypatch.setattr(graft, "_deadline_fired", lambda dl: dl is not None)
    monkeypatch.setattr(graft, "_sources", timeout_sources)
    assert graft.index_repositories(workspace, roots, deadline=time.monotonic() - 1)[
        "repo"
    ] == {"status": "skipped", "reason": "deadline"}

    # 5. Expired marker short-circuits before calling _repo_head.
    monkeypatch.setattr(
        graft, "_repo_head", _raise(AssertionError("_repo_head called"))
    )
    (dest / "budget.json").write_text(
        json.dumps(
            {"budget_used": 0, "retry_after": now - 1, "reason": "deadline", "head": c2}
        )
    )
    assert graft.budget_marker_reason(dest, repo=repo) is None


def test_repo_head_ignores_inherited_git_dir_and_symlinks_and_budget_withheld_validates(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    real_repo = _make_repo(workspace, "repo", {"a.py": "x = 1\n"}, commit=True)
    c1 = graft._repo_head(real_repo)
    assert c1 is not None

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

    no_ctx = graft._compact_freshness(
        {
            "graph": {
                "ok": True,
                "missing": False,
                "nodes": None,
                "added": None,
                "pendingIds": ["a.py#f", "b.py#g"],
            }
        }
    )
    assert "context" not in no_ctx
    assert no_ctx == {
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
    missing = graft._compact_freshness({"graph": {"ok": True, "missing": True}})
    assert missing["fresh"] is False and missing["graph"]["pending"] == 0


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
    tmp_path: Path, fake_trail, caplog
) -> None:
    """check_freshness uses _FRESHNESS_MAX_OUTPUT, scrubs debug logs, fails closed >16 MiB,
    and keeps MAX_OUTPUT (1 MiB) for non-freshness tools."""
    workspace = tmp_path / "workspace"
    repo = _make_repo(workspace, files={"a.py": "def alpha():\n    return 1\n"})
    seen_limits: list[tuple[str, int | None]] = []
    next_stdout = {"value": "{}"}

    def on_run(argv, *, max_output, **kwargs):
        if "build" in argv and "--check" not in argv:
            return None
        seen_limits.append(
            ("check_freshness" if "--check" in argv else argv[3], max_output)
        )
        return subprocess.CompletedProcess(argv, 0, next_stdout["value"], "")

    fake_trail(on_run=on_run)
    assert (
        graft.index_repositories(workspace, {"code": repo})["code"]["status"]
        == "indexed"
    )

    sample_symbol = "pkg/internal/sample_symbol_name.py#Func"
    big_payload = json.dumps(
        {
            "graph": {
                "ok": True,
                "missing": False,
                "nodes": 1,
                "pendingIds": [sample_symbol + ("_" * graft.MAX_OUTPUT)],
            }
        }
    )
    raw_bytes = len(big_payload.encode("utf-8"))
    assert graft.MAX_OUTPUT < raw_bytes < graft._FRESHNESS_MAX_OUTPUT
    next_stdout["value"] = big_payload

    with capture_main_logs(caplog, logging.DEBUG, logger=graft.logger):
        res = graft.query_repo(workspace, "code", "check_freshness", {})
    assert res["status"] == "ok" and res["result"]["fresh"] is True
    assert seen_limits[-1] == ("check_freshness", graft._FRESHNESS_MAX_OUTPUT)
    assert any(
        f"Compacted check_freshness payload ({raw_bytes} raw bytes)" in rec.message
        for rec in caplog.records
    )
    assert all(sample_symbol not in rec.message for rec in caplog.records)

    limit_err = {"status": "failed", "reason": "_Limit", "truncated": True}
    next_stdout["value"] = (
        '{"graph":{"ok":true,"missing":false,"nodes":1,"pendingIds":["'
        + ("x" * (graft._FRESHNESS_MAX_OUTPUT + 64))
        + '"]}}'
    )
    assert graft.query_repo(workspace, "code", "check_freshness", {}) == limit_err

    next_stdout["value"] = json.dumps(
        {"hits": [{"file": "a.py", "pad": "y" * graft.MAX_OUTPUT}]}
    )
    assert (
        graft.query_repo(workspace, "code", "find_code", {"query": "alpha"})
        == limit_err
    )
    assert seen_limits[-1] == ("ask", graft.MAX_OUTPUT)


def test_process_wide_graft_build_concurrency_cap_across_jobs(
    tmp_path, monkeypatch, fake_trail
):
    ws1, ws2 = tmp_path / "ws1", tmp_path / "ws2"
    repos1 = {
        f"r{i}": _make_repo(ws1, f"r{i}", {"a.py": f"x={i}\n"}, commit=True)
        for i in range(3)
    }
    repos2 = {
        f"r{i}": _make_repo(ws2, f"r{i}", {"b.py": f"y={i}\n"}, commit=True)
        for i in range(3)
    }

    monkeypatch.setattr(graft, "max_concurrent_graft_builds", lambda: 2)
    lock = threading.Lock()
    active = peak = active_scans = peak_scans = calls = 0
    both_entered = threading.Event()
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

    def on_run(argv, **kwargs):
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
    fake_trail(on_run=on_run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(graft.index_repositories, ws1, repos1)
        f2 = pool.submit(graft.index_repositories, ws2, repos2)
        out1, out2 = f1.result(timeout=10), f2.result(timeout=10)

    assert both_entered.is_set() and calls == 6 and peak == 2 and peak_scans <= 2
    assert all(v["status"] == "indexed" for v in (*out1.values(), *out2.values()))
    assert graft._active_builds == 0 and graft._build_waiters == []


@pytest.mark.parametrize("scenario", ["post_slot_timeout", "deadline_expiry"])
def test_queued_build_slot_timeout_and_deadline_behavior(
    scenario, tmp_path, monkeypatch, build_gate, caplog
):
    """Queued builds read timeout post-slot without queue wait; expired deadlines skip trail."""
    ws1, ws2 = tmp_path / "ws1", tmp_path / "ws2"
    r1 = _make_repo(ws1, "holder", {"a.py": "x = 1\n"}, commit=True)
    r2 = _make_repo(ws2, "waiter", {"a.py": "x = 1\n"}, commit=True)
    timeout_setting = {"value": 42}
    monkeypatch.setattr(
        graft, "graph_build_timeout_seconds", lambda: timeout_setting["value"]
    )

    with (
        ThreadPoolExecutor(max_workers=2) as pool,
        capture_main_logs(caplog, logging.INFO, logger=graft.logger),
    ):
        f1 = pool.submit(graft.index_repositories, ws1, {"holder": r1})
        assert build_gate["first_started"].wait(timeout=5)
        if scenario == "post_slot_timeout":
            submitted_at = time.monotonic()
            f2 = pool.submit(graft.index_repositories, ws2, {"waiter": r2})
            _wait_for_waiters(1)
            time.sleep(0.15)
            timeout_setting["value"] = 99
            build_gate["release"].set()
            assert f1.result(timeout=5)["holder"]["status"] == "indexed"
            assert f2.result(timeout=5)["waiter"]["status"] == "indexed"
            assert build_gate["second_started_at"][0] - submitted_at >= 0.15
            assert build_gate["timeouts"] == {"holder": 42, "waiter": 99}
        else:
            try:
                out = graft.index_repositories(
                    ws2, {"waiter": r2}, deadline=time.monotonic() + 0.15
                )
            finally:
                build_gate["release"].set()
            assert f1.result(timeout=5)["holder"]["status"] == "indexed"
            assert out["waiter"] == {"status": "skipped", "reason": "deadline"}
            assert build_gate["order"] == ["holder"]
            assert "trail build not started" in caplog.text

    assert graft._active_builds == 0 and graft._build_waiters == []


@pytest.mark.parametrize("same_job", [False, True])
def test_runtime_increase_of_concurrency_cap_wakes_queued_build(
    same_job, tmp_path, build_gate
):
    """Raising max_concurrent_graft_builds wakes queued builds across jobs and within one job."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        if same_job:
            ws = tmp_path / "ws"
            repos = {
                n: _make_repo(ws, n, {"a.py": f"n={n!r}\n"}, commit=True)
                for n in ("a", "b")
            }
            fut = pool.submit(graft.index_repositories, ws, repos)
            assert build_gate["first_started"].wait(timeout=5)
            _wait_for_waiters(1)
            assert not build_gate["second_started"].is_set()
            build_gate["limit"]["value"] = 2
            try:
                assert build_gate["second_started"].wait(timeout=1.5)
            finally:
                build_gate["release"].set()
            assert all(v["status"] == "indexed" for v in fut.result(timeout=5).values())
        else:
            ws1, ws2 = tmp_path / "ws1", tmp_path / "ws2"
            r1 = _make_repo(ws1, "holder", commit=True)
            r2 = _make_repo(ws2, "waiter", commit=True)
            f1 = pool.submit(graft.index_repositories, ws1, {"holder": r1})
            assert build_gate["first_started"].wait(timeout=5)
            f2 = pool.submit(graft.index_repositories, ws2, {"waiter": r2})
            _wait_for_waiters(1)
            assert not build_gate["second_started"].is_set()
            raised_at = time.monotonic()
            build_gate["limit"]["value"] = 2
            try:
                assert build_gate["second_started"].wait(timeout=1.5)
                assert time.monotonic() - raised_at <= 1.5
                assert f2.result(timeout=5)["waiter"]["status"] == "indexed"
            finally:
                build_gate["release"].set()
            assert f1.result(timeout=5)["holder"]["status"] == "indexed"

    assert graft._active_builds == 0 and graft._build_waiters == []


def test_bounded_deadline_build_prioritized_over_queued_unbounded_analysis(
    tmp_path, build_gate
):
    workspaces = {
        label: (
            tmp_path / f"ws_{label}",
            {label: _make_repo(tmp_path / f"ws_{label}", label, commit=True)},
        )
        for label in ("holder", "analysis_1", "analysis_2", "chat")
    }
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_holder = pool.submit(graft.index_repositories, *workspaces["holder"])
        assert build_gate["first_started"].wait(timeout=5)
        f_a1 = pool.submit(graft.index_repositories, *workspaces["analysis_1"])
        _wait_for_waiters(1)
        f_a2 = pool.submit(graft.index_repositories, *workspaces["analysis_2"])
        _wait_for_waiters(2)
        f_chat = pool.submit(
            graft.index_repositories,
            *workspaces["chat"],
            deadline=time.monotonic() + 30.0,
        )
        _wait_for_waiters(3)
        build_gate["release"].set()
        for fut in (f_holder, f_a1, f_a2, f_chat):
            assert all(v["status"] == "indexed" for v in fut.result(timeout=5).values())

    assert build_gate["order"] == ["holder", "chat", "analysis_1", "analysis_2"]
    assert graft._active_builds == 0 and graft._build_waiters == []


def test_graph_lock_seconds_scales_and_caps_at_max(monkeypatch):
    for timeout, expected in ((120, 240), (250, 500), (1800, 600)):
        monkeypatch.setattr(graft, "graph_build_timeout_seconds", lambda t=timeout: t)
        assert graft.graph_lock_seconds() == expected
    assert graft.MAX_GRAPH_LOCK_SECONDS == 600


# --- Analysis wiring (folded from test_graft_analysis.py) ---


@pytest.mark.asyncio
async def test_analysis_session_receives_graph_tools_and_prompt_advertises_them(
    monkeypatch: pytest.MonkeyPatch, captured_analysis, tmp_path: Path
) -> None:
    """The six read-only graph tools reach analysis and are advertised in the prompt."""
    monkeypatch.setattr(
        graft_http,
        "graph_http_tools",
        lambda workspace, job_id, **_kwargs: list(_GRAPH_TOOLS),
    )
    monkeypatch.setattr(session_tools, "index_workspace_graph", AsyncMock())
    seen = await captured_analysis(tmp_path)

    custom = seen.get("custom_tools") or []
    names = {tool["name"] for tool in custom if isinstance(tool, dict)}
    assert {tool["name"] for tool in _GRAPH_TOOLS} <= names
    assert "CODE GRAPH" in str(seen["prompt"]) and "graft_find_code" in str(
        seen["prompt"]
    )


@pytest.mark.asyncio
async def test_workspace_without_a_graph_gets_no_graph_tools(
    captured_analysis, tmp_path: Path
) -> None:
    assert not (await captured_analysis(tmp_path)).get("custom_tools")


@pytest.mark.asyncio
async def test_indexing_happens_once_per_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Concurrent callers share one build; a subsequent run picks up changes."""
    calls: list[object] = []
    monkeypatch.setattr(
        graft_http, "cloned_graph_roots", lambda _ws: {"code": tmp_path / "code"}
    )
    monkeypatch.setattr(
        graft, "roots_needing_index", lambda _ws, roots, deadline=None: dict(roots)
    )
    monkeypatch.setattr(
        graft,
        "index_repositories",
        lambda _ws, roots, deadline=None: calls.append(roots) or {},
    )
    monkeypatch.setattr(graft, "log_index_outcomes", lambda _outcome: None)
    session_tools._GRAPH_INDEX_TASKS.clear()

    await asyncio.gather(
        session_tools.index_workspace_graph(tmp_path),
        session_tools.index_workspace_graph(tmp_path),
    )
    assert len(calls) == 1, calls
    await session_tools.index_workspace_graph(tmp_path)
    assert len(calls) == 2, calls


@pytest.mark.asyncio
async def test_indexing_failure_never_breaks_analysis(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A broken graph is a warning, not a failed analysis."""
    monkeypatch.setattr(
        graft_http, "cloned_graph_roots", _raise(RuntimeError("index exploded"))
    )
    session_tools._GRAPH_INDEX_TASKS.clear()
    await session_tools.index_workspace_graph(tmp_path)


# --- Captured upstream output shapes (folded from test_graft_output_shapes.py) ---


@pytest.mark.parametrize(
    "tool",
    ["repo_map", "find_code", "find_all", "file_api", "trace_calls", "check_freshness"],
)
def test_validator_accepts_real_output(tool: str, tmp_path: Path) -> None:
    """Every tool's real captured trail payload passes validation untouched."""
    for relative in _FIXTURE_MANIFEST:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def placeholder():\n    return 1\n")

    payload = json.loads((_GRAFT_FIXTURES / f"{tool}.json").read_text())
    validated = graft._validate_paths(payload, tmp_path, tmp_path, _FIXTURE_MANIFEST)
    assert validated == payload

    if tool == "repo_map":
        assert any(not entry.get("isFile") for entry in validated["dirs"])
    elif tool == "find_code":
        assert any("L" in hit["pointer"] for hit in validated["hits"])
    elif tool == "check_freshness":
        compact = graft._compact_freshness(payload)
        assert compact["fresh"] is True and compact["graph"]["nodes"] == 28
        assert (
            compact["graph"]["pending"] == 28 and compact["context"]["missing"] is True
        )
        serialized = json.dumps(compact)
        assert "pendingIds" not in serialized and len(serialized.encode("utf-8")) < 512


def test_index_repositories_only_locks_workspace_never_graph_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_trail
) -> None:
    """Only workspace paths are locked; never nest a flock on .rootcoz-graft (#917)."""
    import contextlib

    workspace = tmp_path / "workspace"
    repo_a = _make_repo(workspace, "a", {"a.py": "def a():\n    return 1\n"})
    repo_b = _make_repo(workspace, "b", {"b.py": "def b():\n    return 2\n"})
    fake_trail()

    locked: list[Path] = []
    real_lock = graft.workspace_lock

    @contextlib.contextmanager
    def spy_lock(path: Path, *args, **kwargs):
        locked.append(Path(path).resolve())
        with real_lock(path, *args, **kwargs):
            yield

    monkeypatch.setattr(graft, "workspace_lock", spy_lock)

    outcomes = graft.index_repositories(workspace, {"a": repo_a, "b": repo_b})

    assert outcomes["a"]["status"] == "indexed"
    assert outcomes["b"]["status"] == "indexed"
    assert locked == [workspace.resolve()]
    assert graft._root(workspace) not in locked
