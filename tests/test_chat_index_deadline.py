"""Indexing is deadline-bounded at every stage and degrades instead of gating (#511).

The deadline belongs to the chat index step: past it no repository work starts,
no admitted repository starts another stage, and what was refused leaves a
backoff marker so the next session does not rebuild it.
"""

import asyncio
import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from rootcoz.engine import graft, session_tools


def _repo(workspace: Path, name: str = "repo", files: dict[str, bytes] | None = None):
    repo = workspace / name
    repo.mkdir(parents=True)
    (repo / ".git").mkdir()
    payload = files or {"a.py": b"a", "b.py": b"b"}
    manifest = {}
    for path, content in payload.items():
        (repo / path).write_bytes(content)
        manifest[path] = hashlib.sha256(content).hexdigest()
    return repo, manifest


def _built_graph(workspace: Path, name: str = "repo") -> Path:
    """A graph directory that ``_manifest`` accepts as complete."""
    destination = graft._root(workspace) / name
    (destination / "graph").mkdir(parents=True)
    (destination / "snapshot").mkdir(parents=True)
    (destination / "manifest.json").write_text(
        json.dumps({"a.py": "0" * 64, "b.py": "1" * 64})
    )
    return destination


def _marker(destination: Path) -> dict[str, object]:
    return json.loads((destination / "budget.json").read_text())


def _later() -> float:
    return time.monotonic() + 3600.0


def _spent_clock(monkeypatch) -> dict[str, bool]:
    """Report the index clock as spent, and return the switch that unsets it."""
    spent = {"on": True}
    monkeypatch.setattr(
        graft, "_deadline_fired", lambda deadline: spent["on"] and deadline is not None
    )
    return spent


def _fake_run(argv, *, cwd, **_kwargs):
    (Path(cwd).parent / "graph").mkdir(exist_ok=True)
    return subprocess.CompletedProcess(argv, 0, "", "")


def _timeout_sources(_path, deadline=None):
    raise TimeoutError("source scan timed out")


def test_deadline_reaches_every_stage(tmp_path, monkeypatch):
    """Both hashes, the copy loop, the build and the funnel get the same clock."""
    workspace = tmp_path / "workspace"
    repo, manifest = _repo(workspace)
    deadline = time.monotonic() + 100
    hashed: list[float | None] = []

    def fake_sources(_path, deadline=None):
        hashed.append(deadline)
        return dict(manifest)

    ran: dict[str, float] = {}

    def fake_run(argv, *, cwd, timeout, **_kwargs):
        ran["timeout"] = timeout
        (Path(cwd).parent / "graph").mkdir(exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    remaining: list[float] = []

    def fake_remaining(value):
        remaining.append(value)
        return 42.0

    monkeypatch.setattr(graft, "_sources", fake_sources)
    monkeypatch.setattr(graft, "_run", fake_run)
    monkeypatch.setattr(graft, "_remaining", fake_remaining)
    monkeypatch.setattr(graft, "_disk_size", lambda *a, **k: 0)
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**9)

    outcomes = graft.index_repositories(workspace, {"repo": repo}, deadline=deadline)

    assert outcomes["repo"]["status"] == "indexed", outcomes
    assert len(hashed) == 2, "the pre-build and the post-build hash both got it"
    assert set(hashed) == {deadline}
    assert ran["timeout"] == 42.0, "the build is capped by what is left"
    # The streamed copy checks the clock once per file, plus the build cap.
    assert remaining == [deadline, deadline, deadline], remaining

    # The funnel hashes with the same clock.
    hashed.clear()
    graft.roots_needing_index(workspace, {"repo": repo}, deadline=deadline)
    assert hashed == [deadline]


def test_deadline_is_not_a_failure(tmp_path, monkeypatch):
    """Past the clock is a skip without workspace scan; before it a TimeoutError fails."""
    workspace = tmp_path / "workspace"
    repo, _hashes = _repo(workspace)
    destination = graft._root(workspace) / "repo"

    def forbidden_scan(_root):
        raise AssertionError("scanned the workspace after the deadline")

    monkeypatch.setattr(graft, "_sources", _timeout_sources)
    monkeypatch.setattr(graft, "_disk_size", lambda *a, **k: 0)
    monkeypatch.setattr(graft, "_workspace_graph_size", forbidden_scan)

    spent = _spent_clock(monkeypatch)
    past = graft.index_repositories(workspace, {"repo": repo}, deadline=_later())
    assert past["repo"] == {"status": "skipped", "reason": "deadline"}
    assert _marker(destination)["reason"] == "deadline"
    assert not (destination / "failed.json").exists(), "a skip is not a failure"

    spent["on"] = False
    future = graft.index_repositories(
        workspace, {"repo": repo}, deadline=time.monotonic() + 60
    )
    assert future["repo"]["status"] == "failed"
    assert future["repo"]["reason"] == "TimeoutError"
    assert (destination / "failed.json").exists()
    assert not (destination / "budget.json").exists()


def test_a_lock_wait_is_bounded_by_the_deadline(tmp_path):
    """The clock bounds the wait for the workspace lock, not only the work."""
    from rootcoz.temp_paths import workspace_lock

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _repo(workspace)

    with workspace_lock(workspace):
        for call in (
            lambda dl: graft.roots_needing_index(workspace, {}, deadline=dl),
            lambda dl: graft.index_repositories(workspace, {}, deadline=dl),
        ):
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                call(time.monotonic() + 0.2)
            assert time.monotonic() - started < 5, "the wait outlived its deadline"


def test_a_symlinked_marker_is_never_written(tmp_path, monkeypatch):
    """The readers refuse symlinked markers; the writers match them."""
    workspace = tmp_path / "workspace"
    repo, manifest = _repo(workspace)
    destination = graft._root(workspace) / "repo"
    destination.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("untouched")
    (destination / "budget.json").symlink_to(outside)

    monkeypatch.setattr(graft, "_sources", lambda path, deadline=None: dict(manifest))
    monkeypatch.setattr(graft, "_disk_size", lambda *a, **k: 0)
    _spent_clock(monkeypatch)
    graft.index_repositories(workspace, {"repo": repo}, deadline=_later())

    assert outside.read_text() == "untouched"


@pytest.mark.parametrize(
    "case",
    [
        "admission_refusal",
        "existing_graph_preserved",
        "over_budget_marker_skipped",
        "built_repo_unmarked",
    ],
)
def test_deadline_marker_write_guards(case, tmp_path, monkeypatch):
    """Spent deadlines mark refused repos without rebuilding or harming intact graphs."""
    workspace = tmp_path / "workspace"
    repo, manifest = _repo(workspace)
    destination = graft._root(workspace) / "repo"
    monkeypatch.setattr(graft, "_disk_size", lambda *a, **k: 0)

    if case == "admission_refusal":

        def forbidden_run(*_a, **_k):
            raise AssertionError("started a build after the deadline")

        monkeypatch.setattr(graft, "_sources", lambda _p, deadline=None: dict(manifest))
        monkeypatch.setattr(graft, "_run", forbidden_run)
        _spent_clock(monkeypatch)

        outcomes = graft.index_repositories(
            workspace, {"repo": repo}, deadline=_later()
        )
        assert outcomes["repo"] == {"status": "skipped", "reason": "deadline"}
        marker = _marker(destination)
        assert marker["reason"] == "deadline"
        assert marker["retry_after"] > time.time()
        # Marker survives a second session without rebuilding.
        pending = graft.roots_needing_index(workspace, {"repo": repo})
        assert pending == {}
        assert graft.index_repositories(workspace, pending) == {}
    elif case == "existing_graph_preserved":
        _built_graph(workspace)
        monkeypatch.setattr(graft, "_sources", _timeout_sources)
        _spent_clock(monkeypatch)

        outcomes = graft.index_repositories(
            workspace, {"repo": repo}, deadline=_later()
        )
        assert outcomes["repo"] == {"status": "skipped", "reason": "deadline"}
        assert (destination / "manifest.json").exists(), "an intact graph was deleted"
        assert not (destination / "budget.json").exists(), "a usable graph was withheld"
    elif case == "over_budget_marker_skipped":
        monkeypatch.setattr(graft, "_sources", lambda _p, deadline=None: dict(manifest))
        monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 1)
        _spent_clock(monkeypatch)

        graft.index_repositories(workspace, {"repo": repo}, deadline=_later())
        assert not (destination / "budget.json").exists()
    else:
        monkeypatch.setattr(graft, "_sources", lambda _p, deadline=None: dict(manifest))
        monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**9)
        monkeypatch.setattr(graft, "_run", _fake_run)
        assert (
            graft.index_repositories(workspace, {"repo": repo})["repo"]["status"]
            == "indexed"
        )
        _spent_clock(monkeypatch)
        assert (
            graft.roots_needing_index(workspace, {"repo": repo}, deadline=_later())
            == {}
        )
        assert not (destination / "budget.json").exists()


@pytest.mark.parametrize(
    ("trigger", "expected_reason"),
    [
        ("admission_budget", "workspace graph budget"),
        ("admission_deadline", "deadline"),
        ("post_build_drop", "workspace graph budget"),
    ],
)
def test_all_three_marker_writers_name_a_reason(
    trigger, expected_reason, tmp_path, monkeypatch
):
    """One writer handles admission budget, admission deadline, and post-build drop."""
    workspace = tmp_path / "workspace"
    repo, manifest = _repo(workspace)
    written: list[tuple[Path, str]] = []

    monkeypatch.setattr(
        graft,
        "_write_budget_marker",
        lambda dest, _used, reason, **_kw: written.append((Path(dest), reason)),
    )
    monkeypatch.setattr(graft, "_sources", lambda _p, deadline=None: dict(manifest))
    monkeypatch.setattr(graft, "_disk_size", lambda *a, **k: 0)

    deadline = None
    if trigger == "admission_budget":
        monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 0)
    elif trigger == "admission_deadline":
        monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**9)
        _spent_clock(monkeypatch)
        deadline = _later()
    else:
        monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**9)
        monkeypatch.setattr(graft, "_run", _fake_run)
        monkeypatch.setattr(graft, "_workspace_graph_size", lambda _root: 10**9)

    outcomes = graft.index_repositories(workspace, {"repo": repo}, deadline=deadline)
    assert outcomes["repo"] == {"status": "skipped", "reason": expected_reason}
    assert len(written) == 1
    assert isinstance(written[0][0], Path)
    assert written[0][1] == expected_reason


@pytest.mark.parametrize(("offset", "needs_index"), [(300, False), (-1, True)])
def test_deadline_marker_is_respected(offset, needs_index, tmp_path, monkeypatch):
    """The funnel backs off while the marker is live and retries after it."""
    workspace = tmp_path / "workspace"
    repo, _hashes = _repo(workspace)
    destination = _built_graph(workspace)
    monkeypatch.setattr(graft, "_sources", lambda _p, deadline=None: {"a.py": "f" * 64})
    (destination / "budget.json").write_text(
        json.dumps(
            {
                "budget_used": 10,
                "retry_after": time.time() + offset,
                "reason": "deadline",
            }
        )
    )
    assert graft.roots_needing_index(workspace, {"repo": repo}) == (
        {"repo": repo} if needs_index else {}
    )


def test_a_graph_built_under_a_spent_clock_is_still_budget_checked(
    tmp_path, monkeypatch
):
    """The deadline must not smuggle an over-budget graph onto disk."""
    workspace = tmp_path / "workspace"
    repo, manifest = _repo(workspace)
    destination = graft._root(workspace) / "repo"
    used = {"bytes": 0}
    clock = {"calls": 0}

    def spent_after_admission(deadline):
        clock["calls"] += 1
        return deadline is not None and clock["calls"] > 1

    def build_over_budget(argv, *, cwd, **_kwargs):
        used["bytes"] = 10**9
        return _fake_run(argv, cwd=cwd)

    monkeypatch.setattr(graft, "_deadline_fired", spent_after_admission)
    monkeypatch.setattr(graft, "_sources", lambda _p, deadline=None: dict(manifest))
    monkeypatch.setattr(graft, "_run", build_over_budget)
    monkeypatch.setattr(graft, "_disk_size", lambda *a, **k: 0)
    monkeypatch.setattr(graft, "_workspace_graph_size", lambda _root: used["bytes"])
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 10**6)

    outcomes = graft.index_repositories(workspace, {"repo": repo}, deadline=_later())

    assert outcomes["repo"] == {"status": "skipped", "reason": "workspace graph budget"}
    assert not (destination / "manifest.json").exists(), "an over-budget graph stayed"
    assert _marker(destination)["reason"] == "workspace graph budget"


def test_an_in_flight_reservation_is_charged_its_estimate(tmp_path, monkeypatch):
    """Concurrent workers charge their reserved estimate so peers cannot overshoot."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    first_reserved = threading.Event()
    second_tried = threading.Event()

    def controlled_build(
        _workspace,
        root,
        name,
        _repo,
        reserve,
        release,
        _deadline=None,
        _budget_lock=None,
    ):
        destination = root / name
        if name == "a":
            assert reserve(destination, 5000) is None, "the first job must fit"
            first_reserved.set()
            second_tried.wait(5)
            release(destination)
            return {"status": "indexed"}
        first_reserved.wait(5)
        refusal = reserve(destination, 5000)
        second_tried.set()
        if refusal is None:
            return {"status": "indexed"}
        return {"status": "skipped", "reason": refusal}

    monkeypatch.setattr(graft, "_index_one", controlled_build)
    monkeypatch.setattr(graft, "_workspace_graph_size", lambda _root: 0)
    monkeypatch.setattr(graft, "max_workspace_graph_bytes", lambda: 9000)

    outcomes = graft.index_repositories(
        workspace, {"a": tmp_path / "a", "b": tmp_path / "b"}
    )

    assert outcomes["a"] == {"status": "indexed"}
    assert outcomes["b"] == {"status": "skipped", "reason": "workspace graph budget"}


@pytest.mark.asyncio
async def test_session_tools_degrade_without_graph_and_analysis_waits(
    tmp_path, monkeypatch
):
    """A refused graph degrades to file tools; analysis keeps unbounded blocking index."""
    from rootcoz.main import CHAT_BUILTIN_TOOLS

    seen: list[float | None] = []

    async def index(_workspace, job_id="", repos=None, *, deadline=None):
        seen.append(deadline)

    monkeypatch.setattr(session_tools, "index_workspace_graph", index)
    monkeypatch.setattr(
        "rootcoz.engine.graft_http.graph_http_tools", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        "rootcoz.engine.graft_http.cloned_graph_roots", lambda *_a, **_k: {}
    )

    tools = await session_tools.build_session_tools(
        builtin=list(CHAT_BUILTIN_TOOLS),
        custom_base=[],
        workspace=tmp_path,
        job_id="job",
    )

    assert seen == [None], "analysis indexes before its tools, with no deadline"
    assert not [t for t in tools.custom if t.get("name", "").startswith("graft_")]
    assert session_tools.graph_prompt_hint(tools) == ""
    assert {"read", "ls", "find", "grep"} <= set(CHAT_BUILTIN_TOOLS)


@pytest.mark.asyncio
async def test_a_turn_answers_while_indexing_is_still_running(tmp_path, monkeypatch):
    """The tool build returns with the build in flight, not after it."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_index(*_args, **_kwargs):
        started.set()
        await release.wait()

    monkeypatch.setattr(
        "rootcoz.engine.graft_http.graph_http_tools", lambda *_a, **_k: []
    )
    monkeypatch.setattr(session_tools, "index_workspace_graph", slow_index)

    session_tools.schedule_workspace_index(tmp_path, job_id="job")
    await asyncio.wait_for(started.wait(), 5)

    tools = await asyncio.wait_for(
        session_tools.build_session_tools(
            builtin=["read"],
            custom_base=[],
            workspace=tmp_path,
            job_id="job",
            wait_for_index=False,
        ),
        5,
    )

    assert not release.is_set(), "the turn waited for the index"
    assert tools.custom == []

    release.set()
    await asyncio.sleep(0.01)
