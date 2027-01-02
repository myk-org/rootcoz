"""Loopback graph adapter isolation and sidecar tool wiring."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from rootcoz import storage
from rootcoz.engine import graft, graft_http
from rootcoz.engine.graft_http import (
    install_graph_skill,
    register_workspace,
    unregister_workspace,
)
from tests.conftest import capture_main_logs

_SAVED_OK = {"status": "ok", "result": {"saved": {"files": 1, "baselineChars": 4000}}}


def _await_estimate(job_id: str, expected: int | None) -> None:
    """Wait for post-response best-effort persistence to finish."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        actual = asyncio.run(storage.get_result(job_id))["graft_estimated_tokens_saved"]
        if actual > 0 if expected is None else actual == expected:
            return
        time.sleep(0.01)
    assert actual > 0 if expected is None else actual == expected


class _GraphBridge:
    """Shared loopback bridge harness with automatic workspace cleanup."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path, self.monkeypatch = tmp_path, monkeypatch
        self._workspaces: list[Path] = []
        self._db_ready = False

    def seed_jobs(self, *job_ids: str) -> None:
        if not self._db_ready:
            self.monkeypatch.setattr(storage, "DB_PATH", self.tmp_path / "results.db")
            asyncio.run(storage.init_db())
            self._db_ready = True
        for job_id in job_ids:
            asyncio.run(storage.save_result(job_id, "https://example.test", "pending"))

    def register(
        self,
        workspace: Path | str,
        repos: dict[str, Path] | tuple[str, ...] = ("source",),
        *,
        job_id: str | None = None,
    ) -> tuple[Path, list[dict]]:
        ws = self.tmp_path / workspace if isinstance(workspace, str) else workspace
        if isinstance(repos, tuple):
            repo_map = {n: ws / n for n in repos}
            for p in repo_map.values():
                p.mkdir(parents=True, exist_ok=True)
        else:
            repo_map = repos
        if ws not in self._workspaces:
            self._workspaces.append(ws)
        return ws, register_workspace(ws, repo_map, job_id=job_id)

    @staticmethod
    def endpoint(tools: list[dict], name: str = "graft_find_code") -> tuple[str, str]:
        tool = next(t for t in tools if t["name"] == name)
        return tool["http"]["url"], tool["http"]["headers"]["Authorization"]

    @staticmethod
    def _req(url: str, payload: object, bearer: str) -> Request:
        return Request(
            url, json.dumps(payload).encode(), {"Authorization": bearer}, method="POST"
        )

    def post_status(
        self, url: str, payload: object, bearer: str, *, timeout: float = 2
    ) -> int:
        try:
            with urlopen(self._req(url, payload, bearer), timeout=timeout) as resp:
                return resp.status
        except HTTPError as error:
            return error.code

    def query_json(
        self,
        url: str,
        bearer: str,
        *,
        repo: str = "repo",
        query: str = "x",
        timeout: float = 5,
    ) -> dict:
        payload = {"repo": repo, "query": query, "limit": "", "path": ""}
        with urlopen(self._req(url, payload, bearer), timeout=timeout) as resp:
            return json.load(resp)

    def cleanup(self) -> None:
        for ws in reversed(self._workspaces):
            unregister_workspace(ws)


@pytest.fixture
def bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    harness = _GraphBridge(tmp_path, monkeypatch)
    try:
        yield harness
    finally:
        harness.cleanup()


def test_graph_bridge(bridge: _GraphBridge, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        graft,
        "query_repo",
        lambda workspace, scope, name, params, **kwargs: (
            calls.append((workspace, scope, name, params)) or {"ok": True}
        ),
    )
    ws, tools = bridge.register("work", ("source",))
    repo = ws / "source"
    assert len(tools) == 6
    assert all(tool["http"]["method"] == "POST" for tool in tools)
    assert all(
        tool["http"]["timeout_ms"] > graft.QUERY_SECONDS * 1000 for tool in tools
    )
    skill_paths = [
        ws / loc / "skills" / "rootcoz-graft" / "SKILL.md"
        for loc in (".pi", ".agents", ".claude", ".gemini")
    ]
    assert all(
        p.read_text().startswith("---\nname: rootcoz-graft\n") for p in skill_paths
    )
    assert len({p.read_bytes() for p in skill_paths}) == 1
    assert all("source" in t["parameters"]["properties"]["repo"]["enum"] for t in tools)
    url, token = bridge.endpoint(tools)

    body = {"repo": "source", "query": "hello", "limit": "", "path": ""}
    assert bridge.post_status(url, body, token) == 200
    for bad in ({"query": "{query}"}, {"query": ""}, {"repo": "{repo}"}):
        assert bridge.post_status(url, {**body, **bad}, token) == 400
    for tool in ("graft_find_all", "graft_file_api", "graft_trace_calls"):
        fields = next(t for t in tools if t["name"] == tool)["http"]["body_template"]
        assert (
            bridge.post_status(
                url.replace("graft_find_code", tool),
                {**fields, "repo": "source"},
                token,
            )
            == 400
        )
    assert calls == [(ws.resolve(), "source", "find_code", {"query": "hello"})]
    assert bridge.post_status(url, body, "Bearer invalid") == 401
    assert bridge.post_status(url + "?query=hello", body, token) == 404
    assert bridge.post_status(url.replace("graft_find_code", "run"), body, token) == 404
    for bad in ({"repo": str(repo)}, {"path": "../private"}, {"command": "id"}):
        assert bridge.post_status(url, {**body, **bad}, token) == 400
    assert bridge.register("other", ("other_repo",))[1]
    assert bridge.post_status(url, {**body, "repo": "other_repo"}, token) == 400
    assert bridge.post_status(url, body, token) == 200
    _, new_tools = bridge.register(ws, {"source": repo})
    assert (
        new_tools[0]["http"]["headers"]["Authorization"] == token
    )  # same clone keeps active sessions valid
    assert bridge.post_status(url, body, token) == 200
    unregister_workspace(ws)
    assert bridge.post_status(url, body, token) == 401


def test_estimate_is_job_scoped_multi_repo_and_soft_fails_missing_job(
    bridge: _GraphBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge.seed_jobs("job-a", "job-b", "live", "deleted")
    responses = {
        "error": {
            "status": "failed",
            "result": {"saved": {"files": 1, "baselineChars": 4000}},
        },
        "missing": {"status": "ok", "result": {"hits": []}},
        "zero": {"status": "ok", "result": {"saved": {"files": 1, "baselineChars": 1}}},
    }
    monkeypatch.setattr(
        graft,
        "query_repo",
        lambda workspace, scope, name, params, **kwargs: responses.get(
            params.get("query"),
            {
                "status": "ok",
                "result": {"saved": {"files": 1, "baselineChars": 4000}, "hits": []},
            },
        ),
    )
    entries = []
    for job in ("job-a", "job-b"):
        ws, tools = bridge.register(job, ("source",), job_id=job)
        entries.append((ws, *bridge.endpoint(tools)))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda e: bridge.query_json(e[1], e[2], repo="source", query="ok"),
                entries,
            )
        )
    expected = [
        max(0, (4000 + 2) // 4 - (len(json.dumps(r)) + 2) // 4) for r in results
    ]
    first_ws, first_url, first_bearer = entries[0]
    for q in ("ok", "missing", "zero", "error"):
        bridge.query_json(first_url, first_bearer, repo="source", query=q)
    for job, est in zip(("job-a", "job-b"), expected, strict=True):
        _await_estimate(job, est * (2 if job == "job-a" else 1))

    # A second job registering the same workspace must not revoke the first.
    bridge.register(first_ws, {"source": first_ws / "source"}, job_id="job-b")
    assert (
        bridge.query_json(first_url, first_bearer, repo="source", query="different")[
            "status"
        ]
        == "ok"
    )
    unregister_workspace(first_ws)
    assert (
        bridge.post_status(
            first_url,
            {"repo": "source", "query": "after-unregister", "limit": "", "path": ""},
            first_bearer,
        )
        == 401
    )
    assert (
        bridge.query_json(entries[1][1], entries[1][2], repo="source", query="ok")[
            "status"
        ]
        == "ok"
    )
    _await_estimate("job-b", expected[1] * 2)

    # Multi-repo workspace credits both repos; querying a deleted job soft-fails.
    multi_ws, multi_tools = bridge.register("multi", ("one", "two"), job_id="live")
    m_url, m_token = bridge.endpoint(multi_tools)
    first = bridge.query_json(m_url, m_token, repo="one", query="same")
    bridge.query_json(m_url, m_token, repo="two", query="same")
    multi_est = (4000 + 2) // 4 - (len(json.dumps(first)) + 2) // 4
    _await_estimate("live", 2 * multi_est)

    _, rotated = bridge.register(
        multi_ws, {n: multi_ws / n for n in ("one", "two")}, job_id="deleted"
    )
    asyncio.run(storage.delete_job("deleted"))
    _, rot_token = bridge.endpoint(rotated)
    assert bridge.query_json(m_url, rot_token, repo="one", query="same") == first
    _await_estimate("live", 2 * multi_est)


def test_blocked_metric_serializes_revocation_but_not_other_workspaces(
    bridge: _GraphBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge.seed_jobs("old", "new", "other")
    entered, release, revoking = Event(), Event(), Event()
    original = storage.add_graft_estimated_tokens_saved

    async def blocked(job_id: str, tokens: int) -> None:
        if job_id == "old":
            entered.set()
            assert await asyncio.to_thread(release.wait, 5)
        await original(job_id, tokens)

    monkeypatch.setattr(storage, "add_graft_estimated_tokens_saved", blocked)
    monkeypatch.setattr(graft, "query_repo", lambda *a, **k: dict(_SAVED_OK))
    ws, tools = bridge.register("work", ("repo",), job_id="old")
    url, token = bridge.endpoint(tools)
    _, other_tools = bridge.register("other-work", ("repo",), job_id="other")
    other_url, other_token = bridge.endpoint(other_tools)
    payload = {"repo": "repo", "query": "x", "limit": "", "path": ""}

    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            pending = pool.submit(bridge.post_status, url, payload, token)
            assert entered.wait(2)
            revoke = pool.submit(lambda: (revoking.set(), unregister_workspace(ws)))
            assert revoking.wait(2)
            assert bridge.post_status(url, payload, "Bearer invalid") == 401
            assert bridge.post_status(other_url, payload, other_token) == 200
            assert not revoke.done()
            assert pending.result(timeout=3) == 200  # metric cannot delay delivery
            release.set()
            revoke.result(timeout=3)
            assert (
                asyncio.run(storage.get_result("old"))["graft_estimated_tokens_saved"]
                > 0
            )
            _, rotated = bridge.register(ws, {"repo": ws / "repo"}, job_id="new")
            new_url, new_token = bridge.endpoint(rotated)
            assert new_token != token
            assert bridge.post_status(url, payload, token) == 401
            assert bridge.post_status(new_url, payload, new_token) == 200
            _await_estimate("new", None)
    finally:
        release.set()


def test_revoked_query_cannot_credit_old_job(
    bridge: _GraphBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge.seed_jobs("old", "new")
    entered, release = Event(), Event()

    def query(workspace, scope, name, params, **kwargs):
        if params["query"] == "old":
            entered.set()
            assert release.wait(5)
        return dict(_SAVED_OK)

    monkeypatch.setattr(graft, "query_repo", query)
    ws, tools = bridge.register("work", ("repo",), job_id="old")
    url, token = bridge.endpoint(tools)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(bridge.query_json, url, token, query="old")
            assert entered.wait(2)
            # In-flight query must not credit a workspace whose registration is gone.
            unregister_workspace(ws)
            release.set()
            assert pending.result(timeout=3)["status"] == "ok"
            assert (
                asyncio.run(storage.get_result("old"))["graft_estimated_tokens_saved"]
                == 0
            )
    finally:
        release.set()


@pytest.mark.parametrize("failure_mode", ["metric_store_error", "estimate_calc_error"])
def test_metric_or_estimate_failure_still_delivers_query(
    failure_mode: str,
    bridge: _GraphBridge,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entered, release = Event(), Event()

    class BrokenSaved(dict):
        def get(self, key, default=None):
            raise RuntimeError("estimate calculation failed")

    if failure_mode == "metric_store_error":

        async def broken(job_id: str, tokens: int) -> None:
            entered.set()
            assert release.wait(5)
            raise LookupError("job missing")

        monkeypatch.setattr(storage, "add_graft_estimated_tokens_saved", broken)
        monkeypatch.setattr(graft, "query_repo", lambda *a, **k: dict(_SAVED_OK))
    else:
        monkeypatch.setattr(
            graft,
            "query_repo",
            lambda *a, **k: {
                "status": "ok",
                "result": {"saved": BrokenSaved(files=1, baselineChars=4000)},
            },
        )

    ws, tools = bridge.register("workspace", ("repo",), job_id="job")
    url, token = bridge.endpoint(tools)

    try:
        if failure_mode == "metric_store_error":
            assert bridge.query_json(url, token, timeout=2)["status"] == "ok"
            assert entered.wait(2)
            release.set()
            unregister_workspace(ws)
            assert entered.is_set()
        else:
            with capture_main_logs(caplog, logging.WARNING, logger=graft_http.logger):
                assert bridge.query_json(url, token, timeout=2)["status"] == "ok"
            assert any(
                rec.exc_info and rec.exc_info[0] is RuntimeError
                for rec in caplog.records
                if "Unable to calculate Graft estimate" in rec.message
            )
    finally:
        release.set()


def test_http_deadline_starts_before_query_dispatch(
    bridge: _GraphBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(graft, "QUERY_SECONDS", 0.1)
    deadlines: list[float] = []
    monkeypatch.setattr(
        graft,
        "query_repo",
        lambda workspace, scope, name, params, *, deadline: (
            deadlines.append(deadline) or {"status": "ok"}
        ),
    )
    _, tools = bridge.register("work", ("source",))
    url, token = bridge.endpoint(tools)
    started = time.monotonic()
    assert (
        bridge.post_status(
            url, {"repo": "source", "query": "x", "limit": "", "path": ""}, token
        )
        == 200
    )
    assert started < deadlines[0] <= time.monotonic() + graft.QUERY_SECONDS
    assert tools[0]["http"]["timeout_ms"] >= 1000 * (graft.QUERY_SECONDS + 15)


def test_scope_change_revokes_old_token(bridge: _GraphBridge) -> None:
    ws = bridge.tmp_path / "workspace"
    first, second = ws / "first", ws / "second"
    first.mkdir(parents=True)
    second.mkdir()
    _, initial = bridge.register(ws, {"first": first})
    url, old_token = bridge.endpoint(initial)

    _, changed = bridge.register(ws, {"second": second})
    assert changed[0]["http"]["headers"]["Authorization"] != old_token
    assert (
        bridge.post_status(
            url, {"repo": "first", "query": "x", "limit": "", "path": ""}, old_token
        )
        == 401
    )


def test_graph_skill_rejects_unsafe_or_custom_discovery_paths(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    repo = ws / "repo"
    repo.mkdir(parents=True)
    external = tmp_path / "external"
    external.mkdir()
    (ws / ".agents").symlink_to(external, target_is_directory=True)
    assert register_workspace(ws, {"repo": repo}) == []
    assert list(external.iterdir()) == []
    (ws / ".agents").unlink()
    assert install_graph_skill(ws)
    skill = ws / ".pi" / "skills" / "rootcoz-graft" / "SKILL.md"
    skill.write_text("custom")
    assert register_workspace(ws, {"repo": repo}) == []
    assert skill.read_text() == "custom"


def test_repo_names_with_hyphens_and_dots(bridge: _GraphBridge) -> None:
    _, tools = bridge.register("workspace", ("my-repo.v2",))
    assert len(tools) == 6
    assert tools[0]["parameters"]["properties"]["repo"]["enum"] == ["my-repo.v2"]


def test_reject_unregistered_roots_and_listener_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    assert register_workspace(ws, {"outside": outside}) == []
    assert register_workspace(ws, {"ws": ws}) == []

    monkeypatch.setattr(
        graft_http,
        "ThreadingHTTPServer",
        lambda *a, **k: (_ for _ in ()).throw(OSError("loopback disabled")),
    )
    assert register_workspace(ws, {"repo": ws / "repo"}) == []
    (ws / "repo").mkdir()
    assert register_workspace(ws, {"repo": ws / "repo"}) == []
    unregister_workspace(ws)


def test_check_freshness_large_payload_returns_200_compact(
    bridge: _GraphBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Large >64 KiB and >1 MiB raw freshness responses return HTTP 200 compact summaries."""
    ws = bridge.tmp_path / "work"
    repo = ws / "source"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("def run():\n    return 1\n")

    raw_stdout = {"value": ""}

    def fake_run(argv, *, cwd, timeout, disk=None, max_output=-1, discard_output=False):
        if "build" in argv and "--check" not in argv:
            (graft._root(ws) / "source" / "graph").mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, raw_stdout["value"], "")

    monkeypatch.setattr(graft, "_run", fake_run)
    assert (
        graft.index_repositories(ws, {"source": repo})["source"]["status"] == "indexed"
    )

    _, tools = bridge.register(ws, {"source": repo})
    freshness_tool = next(t for t in tools if t["name"] == "graft_check_freshness")
    assert (
        "Compact freshness verdict and change counts" in freshness_tool["description"]
    )
    url, token = bridge.endpoint(tools, "graft_check_freshness")

    for count, min_bytes in (
        (3_000, graft_http._MAX_RESULT),
        (35_000, graft.MAX_OUTPUT),
    ):
        graph_summary = {
            "ok": True,
            "missing": False,
            "nodes": count,
            "added": 0,
            "removed": 0,
            "changed": 0,
            "stale": 0,
            "pending": count,
        }
        raw_json = json.dumps(
            {
                "graph": {
                    **graph_summary,
                    "added": [],
                    "removed": [],
                    "changed": [],
                    "stale": [],
                    "pendingIds": [
                        f"pkg/mod_{i:05d}.py#Symbol_{i:05d}" for i in range(count)
                    ],
                }
            }
        )
        assert len(raw_json.encode("utf-8")) > min_bytes
        raw_stdout["value"] = raw_json

        with urlopen(bridge._req(url, {"repo": "source"}, token), timeout=5) as resp:
            assert resp.status == 200
            body_bytes = resp.read()
        assert len(body_bytes) < graft_http._MAX_RESULT
        assert b"pendingIds" not in body_bytes
        assert json.loads(body_bytes) == {
            "status": "ok",
            "result": {"fresh": True, "graph": graph_summary},
        }


def test_register_workspace_refuses_deleting_workspace_or_parent(
    tmp_path: Path,
) -> None:
    """In-flight deletion markers on workspace or enclosing job dir block registration (#917)."""
    from rootcoz.temp_paths import delete_marker

    job_dir = tmp_path / "rootcoz-chat-deleting"
    ws = job_dir / ("e" * 64)
    repo = ws / "repo"
    repo.mkdir(parents=True)

    # Enclosing job dir marked for deletion.
    parent_marker = delete_marker(job_dir)
    parent_marker.write_text("deleting")
    try:
        assert register_workspace(ws, {"repo": repo}) == []
        assert not (ws / ".pi").exists()
    finally:
        parent_marker.unlink()

    # User workspace itself marked for deletion.
    ws_marker = delete_marker(ws)
    ws_marker.write_text("deleting")
    try:
        assert register_workspace(ws, {"repo": repo}) == []
        assert not (ws / ".pi").exists()
    finally:
        ws_marker.unlink()
        unregister_workspace(ws)


def test_unregister_workspace_honors_deadline_when_lease_held(
    tmp_path: Path,
) -> None:
    """unregister_workspace raises TimeoutError instead of blocking past deadline (#917)."""
    import threading

    ws = tmp_path / "busy-lease-ws"
    ws.mkdir()
    lease = threading.Lock()
    lease.acquire()
    with graft_http._lock:
        graft_http._leases[ws.resolve()] = lease
    try:
        with pytest.raises(TimeoutError):
            unregister_workspace(ws, deadline=time.monotonic() + 0.05)
    finally:
        lease.release()
        with graft_http._lock:
            graft_http._leases.pop(ws.resolve(), None)
