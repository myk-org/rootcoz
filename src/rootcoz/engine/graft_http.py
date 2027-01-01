"""Process-local, loopback-only HTTP bridge for read-only Graft queries.

The bearer token lives in memory only (passed to sidecar custom tools), never
in an agent prompt or a workspace file. Only registered cloned roots may be
queried. No Rootcoz API route is installed.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from rootcoz import get_child_logger

# Contract with graft.py: query_repo(workspace, scope, tool, params).
# The graph module enforces snapshot containment and the fixed command allowlist.
_FIELDS: dict[str, tuple[str, ...]] = {
    "graft_find_code": ("query", "limit", "path"),
    "graft_find_all": ("pattern", "path"),
    "graft_file_api": ("path",),
    "graft_trace_calls": ("symbol", "direction", "depth"),
    "graft_repo_map": ("max_dirs",),
    "graft_check_freshness": (),
}
_REQUIRED = {
    "graft_find_code": ("query",),
    "graft_find_all": ("pattern",),
    "graft_file_api": ("path",),
    "graft_trace_calls": ("symbol",),
}
_SKILL_LOCATIONS = (".pi", ".agents", ".claude", ".gemini")
logger = get_child_logger(__name__)
_MAX_BODY = 8192
_MAX_RESULT = 65536
_lock = threading.RLock()
_server: ThreadingHTTPServer | None = None
_thread: threading.Thread | None = None
# workspace -> (token, {public repo name: resolved clone root}, job_id, write lease)
_SessionKey = tuple[Path, str | None]
_sessions: dict[
    _SessionKey, tuple[str, dict[str, Path], str | None, threading.Lock]
] = {}
_leases: weakref.WeakValueDictionary[Path, threading.Lock] = (
    weakref.WeakValueDictionary()
)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        # Never log request paths, headers, bodies, tokens or query text.
        pass

    def _reply(self, status: int, payload: object) -> None:
        data = json.dumps(payload, default=str).encode("utf-8")
        if len(data) > _MAX_RESULT:
            status, data = (
                413,
                b'{"status":"fallback","reason":"graph output exceeds 64 KiB; use read/ls/find/grep","truncated":true}',
            )
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        from rootcoz.engine.graft import QUERY_SECONDS

        deadline = time.monotonic() + QUERY_SECONDS
        if self.path not in {f"/query/{name}" for name in _FIELDS}:
            self._reply(404, {"error": "not found"})
            return
        bearer = self.headers.get("Authorization", "")
        with _lock:
            session = next(
                (
                    (key, *entry, entry)
                    for key, entry in _sessions.items()
                    if hmac.compare_digest(bearer, f"Bearer {entry[0]}")
                ),
                None,
            )
        if session is None:
            self._reply(401, {"error": "unauthorized"})
            return
        length = self.headers.get("Content-Length", "")
        if (
            not length.isdecimal()
            or not 0 < int(length) <= _MAX_BODY
            or self.headers.get("Transfer-Encoding")
        ):
            self._reply(400, {"error": "invalid body"})
            return
        try:
            self.connection.settimeout(max(0.001, deadline - time.monotonic()))
            body = json.loads(self.rfile.read(int(length)))
            name = self.path.removeprefix("/query/")
            fields = _FIELDS[name]
            if (
                not isinstance(body, dict)
                or set(body) != {"repo", *fields}
                or not isinstance(body["repo"], str)
                or any(
                    not isinstance(body[field], str) or len(body[field]) > 2048
                    for field in fields
                )
                or any(
                    not body[field].strip() or body[field] == "{" + field + "}"
                    for field in _REQUIRED.get(name, ())
                )
            ):
                raise ValueError
            for field in fields:
                if (
                    field not in _REQUIRED.get(name, ())
                    and body[field] == "{" + field + "}"
                ):
                    body[field] = ""
            root = session[2].get(body["repo"])
            if (
                root is None
                or not root.is_dir()
                or (session[0][0] / body["repo"]).is_symlink()
                or (session[0][0] / body["repo"]).resolve() != root
            ):
                raise ValueError
            # Never let a path parameter escape the registered clone. Graft also
            # checks symlinks and containment before it reads the file.
            for field in ("path",):
                if (
                    field in body
                    and body[field]
                    and (
                        Path(body[field]).is_absolute()
                        or ".." in Path(body[field]).parts
                    )
                ):
                    raise ValueError
        except ValueError, UnicodeDecodeError, TimeoutError:
            self._reply(400, {"error": "invalid request"})
            return
        try:
            from rootcoz.engine import graft

            params = {field: body[field] for field in fields if body[field]}
            for field in ("limit", "depth", "max_dirs"):
                if field in params:
                    params[field] = int(params[field])
            result = graft.query_repo(
                session[0][0],
                body["repo"],
                name.removeprefix("graft_"),
                params,
                deadline=deadline,
            )
            # Count successful query invocations, not confirmed delivery or unique
            # queries. These are estimates, not actual tokens saved or billed;
            # HTTP retries count again.
            estimate = 0
            try:
                saved = (
                    result.get("result", {}).get("saved")
                    if isinstance(result.get("result"), dict)
                    else None
                )
                if (
                    session[3]
                    and name != "graft_check_freshness"
                    and result.get("status") == "ok"
                    and isinstance(saved, dict)
                    and type(saved.get("files")) is int
                    and saved["files"] > 0
                    and type(saved.get("baselineChars")) is int
                    and saved["baselineChars"] > 0
                ):
                    # Compare the baseline to the serialized response, not confirmed delivery.
                    response_json = json.dumps(result, default=str)
                    if len(response_json.encode("utf-8")) <= _MAX_RESULT:
                        estimate = max(
                            0,
                            (saved["baselineChars"] + 2) // 4
                            - (len(response_json) + 2) // 4,
                        )
            except Exception:  # metrics must not break retrieval
                logger.warning("Unable to calculate Graft estimate", exc_info=True)
            self._reply(200, result)
            if estimate and session[3]:
                try:
                    # Reply before SQLite I/O; the lease still serializes writes
                    # with revocation, and the registry check prevents stale credit.
                    with session[4]:
                        with _lock:
                            active = _sessions.get(session[0]) is session[5]
                        if active:
                            from rootcoz.storage import add_graft_estimated_tokens_saved

                            asyncio.run(
                                add_graft_estimated_tokens_saved(session[3], estimate)
                            )
                except Exception:  # metrics must not break retrieval
                    logger.warning("Unable to store Graft estimate", exc_info=True)
        except ValueError, TypeError:
            self._reply(400, {"error": "invalid request"})
        except Exception:  # noqa: BLE001 - never expose graph errors containing source text or host paths
            self._reply(500, {"error": "graph query failed"})


def _query_http_timeout_ms() -> int:
    from rootcoz.engine.graft import QUERY_SECONDS

    return (QUERY_SECONDS + 15) * 1000


#: When to reach for each tool, in the model's own decision terms. A one-line
#: "read-only graph query" description is enough to call a tool but not to know
#: why — a live session with all six made zero calls.
_TOOL_DESCRIPTIONS = {
    "graft_find_code": (
        "Locate where a behaviour lives in an indexed repository (ranked). Use"
        " this before grep/read when you know the symptom but not the file."
    ),
    "graft_find_all": (
        "Every indexed occurrence of a pattern (exhaustive). Use when you need"
        " completeness — all call sites or all uses — not just top ranked hits."
    ),
    "graft_file_api": (
        "Signature-level view of one file: functions, classes, parameters. Use"
        " before reading a large file to decide whether you need its body."
    ),
    "graft_trace_calls": (
        "Callers (direction=in) or callees (direction=out) of a symbol, up to"
        " depth 10. Use to judge blast radius or find what reaches a failing call."
    ),
    "graft_repo_map": (
        "Directory groups and busiest symbols: orient yourself in an unfamiliar"
        " clone, or place a component named in a failure."
    ),
    "graft_check_freshness": (
        "Compact freshness verdict and change counts for the index (no"
        " file/symbol lists). Use before concluding that code is absent when a"
        " query came back empty."
    ),
}


def graph_http_tools(
    workspace: Path | None, job_id: str, *, deadline: float | None = None
) -> list[dict[str, Any]]:
    """HTTP graph tools for a workspace's already-indexed clones.

    Shared by chat and analysis sessions: the tools are read-only, so both get
    the same six, built by one function so the lists cannot drift. ``deadline``
    bounds the wait for a build that owns the workspace: a turn that is not
    waiting for the graph runs without these tools rather than behind them.
    """
    if workspace is None:
        return []
    from rootcoz.engine.graft import indexed_roots

    try:
        roots = indexed_roots(workspace, deadline=deadline)
    except TimeoutError:
        return []
    return register_workspace(workspace, roots, job_id=job_id) if roots else []


def build_graph_tools(
    base_url: str, token: str, repos: list[str]
) -> list[dict[str, Any]]:
    """HTTP tool definitions; pass only to sidecar and the private MCP dump."""
    if not base_url or not token or not repos:
        return []
    tools = []
    for name, fields in _FIELDS.items():
        tools.append(
            {
                "name": name,
                "description": _TOOL_DESCRIPTIONS[name],
                "parameters": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "enum": repos},
                        **{field: {"type": "string"} for field in fields},
                    },
                    "required": ["repo", *_REQUIRED.get(name, ())],
                },
                "http": {
                    "method": "POST",
                    "url": f"{base_url}/query/{name}",
                    "headers": {
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    "body_template": {
                        "repo": "{repo}",
                        **{field: "{" + field + "}" for field in fields},
                    },
                    "timeout_ms": _query_http_timeout_ms(),
                },
            }
        )
    return tools


def _skill_source() -> Path:
    return Path(__file__).resolve().parents[1] / "agents" / "graft" / "SKILL.md"


def install_graph_skill(workspace: Path) -> bool:
    """Install service-owned guidance in native Pi and nested CLI discovery paths.

    Never follow workspace symlinks or replace an existing customized skill.
    If any location is unsafe, graph tools stay unavailable for this session.
    """
    source = _skill_source().read_bytes()
    destinations = [
        workspace / location / "skills" / "rootcoz-graft" / "SKILL.md"
        for location in _SKILL_LOCATIONS
    ]
    try:
        if workspace.is_symlink() or not workspace.is_dir():
            return False
        for destination in destinations:
            for directory in (
                destination.parent.parent.parent,
                destination.parent.parent,
                destination.parent,
            ):
                if directory.is_symlink() or (
                    directory.exists() and not directory.is_dir()
                ):
                    return False
            if destination.is_symlink() or (
                destination.exists() and destination.read_bytes() != source
            ):
                return False
        for destination in destinations:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                destination.write_bytes(source)
        return True
    except OSError:
        logger.warning("Unable to install Graft skill; graph tools disabled")
        return False


def graph_guidance() -> str:
    """Load fixed service-owned guidance, never cloned-repository instructions."""
    return _skill_source().read_text(encoding="utf-8").split("---", 2)[-1].strip()


def cloned_graph_roots(workspace: Path) -> dict[str, Path]:
    """Only direct Git clones in this session workspace are eligible."""
    if not workspace.is_dir():
        return {}
    return {
        item.name: item
        for item in workspace.iterdir()
        if item.is_dir() and not item.is_symlink() and (item / ".git").exists()
    }


def _is_workspace_deleting(workspace: Path) -> bool:
    """True when the workspace or its enclosing job dir is marked for deletion."""
    from rootcoz.temp_paths import delete_marker

    return delete_marker(workspace).exists() or delete_marker(workspace.parent).exists()


def register_workspace(
    workspace: Path, repos: dict[str, Path], *, job_id: str | None = None
) -> list[dict[str, Any]]:
    """Register cloned roots and return tools, or [] when loopback is unavailable."""
    global _server, _thread
    try:
        workspace = workspace.resolve(strict=True)
        roots = {name: path.resolve(strict=True) for name, path in repos.items()}
        if not roots or any(
            not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or not root.is_dir()
            or root != workspace / name
            or (workspace / name).is_symlink()
            for name, root in roots.items()
        ):
            return []
        if _is_workspace_deleting(workspace):
            return []
        with _lock:
            lease = _leases.get(workspace)
            if lease is None:
                lease = threading.Lock()
                _leases[workspace] = lease
        # Lock order: workspace lease, then registry lock. Never wait for a
        # workspace write while holding the registry lock.
        with lease:
            if (
                _is_workspace_deleting(workspace)
                or workspace.is_symlink()
                or not workspace.is_dir()
                or any(
                    (workspace / name).is_symlink()
                    or not root.is_dir()
                    or root != (workspace / name).resolve()
                    for name, root in roots.items()
                )
            ):
                return []
            if not install_graph_skill(workspace):
                return []
            with _lock:
                if _server is None:
                    _server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
                    _server.daemon_threads = True
                    _thread = threading.Thread(
                        target=_server.serve_forever, daemon=True
                    )
                    try:
                        _thread.start()
                    except RuntimeError:
                        _server.server_close()
                        _server, _thread = None, None
                        return []
                key: _SessionKey = (workspace, job_id)
                existing = _sessions.get(key)
                if existing is not None and existing[1] == roots:
                    entry = existing
                else:
                    entry = (secrets.token_urlsafe(32), roots, job_id, lease)
                    _sessions[key] = entry
                return build_graph_tools(
                    f"http://127.0.0.1:{_server.server_port}", entry[0], list(roots)
                )
    except OSError, RuntimeError, ValueError:
        return []


def unregister_workspace(workspace: Path, *, deadline: float | None = None) -> None:
    """Revoke a workspace token and stop the listener after the last session.

    When *deadline* is provided, bounds waiting on the workspace lease and
    raises :class:`TimeoutError` if the lease is not acquired before the clock
    expires.
    """
    global _server, _thread
    workspace = workspace.resolve()
    with _lock:
        lease = _leases.get(workspace)
    if lease is None:
        return
    if deadline is None:
        lease.acquire()
    else:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not lease.acquire(timeout=remaining):
            raise TimeoutError("graft workspace lease deadline")
    try:
        with _lock:
            for key in [key for key in _sessions if key[0] == workspace]:
                _sessions.pop(key, None)
            if not _sessions and _server is not None:
                server, thread = _server, _thread
                _server, _thread = None, None
                server.shutdown()
                server.server_close()
                if thread is not None:
                    thread.join(timeout=2)
    finally:
        lease.release()
