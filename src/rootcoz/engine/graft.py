"""Bounded, read-only source snapshots for Graft. No graph data lives in the AI cwd."""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, BinaryIO, TypeGuard

from rootcoz import get_child_logger
from rootcoz.temp_paths import (
    ABANDON,
    DeleteResult,
    _Abandoned,
    delete_tree,
    workspace_lock,
)

logger = get_child_logger(__name__)

MAX_SECONDS = 30
#: Upper bound (seconds) on how long a reaper waits for a live graph build
#: before abandoning a delete. Keeps the shared workspace-cleanup reaper from
#: stalling for an hour when ``graft_build_timeout_seconds`` is raised to its
#: maximum (1800s); an abandoned workspace is reclaimed on next create/startup.
MAX_GRAPH_LOCK_SECONDS = 600
_BUILD_SLOT_POLL_SECONDS = 1.0
_build_cond = threading.Condition()
_active_builds = 0
_build_waiters: list[tuple[int, int]] = []
_build_waiter_seq = 0
FAILED_RETRY_SECONDS = 300
#: Longer backoff for deterministic per-repo refusals (failed builds/scans and
#: workspace-budget skips) while ``HEAD`` has not changed: avoids retrying an
#: oversized or timing-out commit every 5 minutes while still recovering on a
#: new commit, a raised workspace budget, or eventual expiry.
UNCHANGED_HEAD_RETRY_SECONDS = 24 * 3600
#: Tight bound for ``git rev-parse --verify HEAD`` and aggregate post-deadline
#: head resolution across unreached repositories.
HEAD_TIMEOUT_SECONDS = 2.0
QUERY_SECONDS = 45
MAX_OUTPUT = 1024 * 1024
_FRESHNESS_MAX_OUTPUT = 16 * MAX_OUTPUT

#: Vendored, dependency, cache, and build-output directories skipped before
#: hashing and snapshotting. Aligns with ``@trailhq/trail-code``'s own
#: ``SKIP_DIRS`` plus common virtualenv/cache directories so first-party source
#: is indexed without spending scan time or disk budget on third-party trees.
_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        "vendor",
        "node_modules",
        "bower_components",
        "dist",
        "build",
        "_build",
        "out",
        "target",
        "coverage",
        "__pycache__",
        "venv",
        ".venv",
        ".tox",
        ".nox",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".cache",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".trail",
        ".graft",
    }
)
_GIT_LS_FILES_ARGV: tuple[str, ...] = (
    "git",
    "ls-files",
    "-co",
    "--exclude-standard",
    "-z",
    "--",
    ".",
    *(f":(glob,exclude)**/{directory}/**" for directory in sorted(_EXCLUDED_DIRS)),
)
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
_GIT_ENV_STRIP: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
)
_UNSET = object()


def max_workspace_graph_bytes() -> int:
    """Current workspace graph budget in bytes.

    The single graph size cap: the graphs plus the source snapshots they are
    built from, for every clone in one workspace. It lives in Settings
    (Server Settings -> Workspace -> "Workspace graph budget (MB)", last tab)
    with a 1 GB default, because kubev2v/forklift alone occupies ~608 MB
    (557 MB snapshot + 48 MB graph). The former per-repo and per-snapshot caps
    are gone on purpose: they silently excluded the largest, most relevant
    clones.
    """
    from rootcoz.config import get_settings

    return int(get_settings().max_workspace_graph_mb) * 1024 * 1024


def graph_build_timeout_seconds() -> int:
    """Per-repository code-graph build timeout in seconds."""
    from rootcoz.config import get_settings

    return int(get_settings().graft_build_timeout_seconds)


def max_concurrent_graft_builds() -> int:
    """Process-wide limit on concurrent code-graph builds (at least 1)."""
    from rootcoz.config import get_settings

    return max(1, int(get_settings().max_concurrent_graft_builds))


def graph_lock_seconds() -> float:
    """Dynamic wait limit for graph reapers, capped at ``MAX_GRAPH_LOCK_SECONDS``."""
    return min(graph_build_timeout_seconds() * 2, MAX_GRAPH_LOCK_SECONDS)


def _acquire_build_slot(deadline: float | None) -> None:
    """Wait for a process-wide code-graph build slot, respecting *deadline*.

    Waiters are admitted in priority-FIFO order: callers with a bounded
    ``deadline`` (interactive chat indexing) take precedence over queued
    unbounded analysis builds so an analysis backlog cannot starve chats out
    of code-graph tools, while peers of the same class are served FIFO.
    """
    global _active_builds, _build_waiter_seq
    wait_start: float | None = None
    ticket: tuple[int, int] | None = None
    with _build_cond:
        try:
            while True:
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    if wait_start is not None:
                        logger.info(
                            "Code-graph build skipped: caller deadline expired while "
                            "waiting for a build slot (waited=%.2fs; trail build not started)",
                            now - wait_start,
                        )
                    raise TimeoutError("graph deadline")
                limit = max(1, max_concurrent_graft_builds())
                if ticket is None:
                    if _active_builds < limit and not _build_waiters:
                        _active_builds += 1
                        return
                    _build_waiter_seq += 1
                    ticket = (0 if deadline is not None else 1, _build_waiter_seq)
                    bisect.insort(_build_waiters, ticket)
                if _active_builds < limit and _build_waiters[0] == ticket:
                    _build_waiters.pop(0)
                    ticket = None
                    _active_builds += 1
                    if _active_builds < limit and _build_waiters:
                        _build_cond.notify_all()
                    if wait_start is not None:
                        logger.debug(
                            "Code-graph build acquired slot after %.2fs (active=%d, limit=%d)",
                            now - wait_start,
                            _active_builds,
                            limit,
                        )
                    return
                if wait_start is None:
                    wait_start = now
                    logger.debug(
                        "Code-graph build waiting for slot (active=%d, limit=%d)",
                        _active_builds,
                        limit,
                    )
                wait_s = (
                    _BUILD_SLOT_POLL_SECONDS
                    if deadline is None
                    else min(deadline - now, _BUILD_SLOT_POLL_SECONDS)
                )
                _build_cond.wait(timeout=wait_s)
        finally:
            if ticket is not None:
                try:
                    _build_waiters.remove(ticket)
                except ValueError:
                    pass
                if _build_waiters:
                    _build_cond.notify_all()


def _release_build_slot() -> None:
    """Release a process-wide code-graph build slot and wake waiters."""
    global _active_builds
    with _build_cond:
        _active_builds = max(0, _active_builds - 1)
        _build_cond.notify_all()


@contextmanager
def _build_slot(deadline: float | None) -> Iterator[None]:
    _acquire_build_slot(deadline)
    try:
        yield
    finally:
        _release_build_slot()


TRAIL = "/app/sidecar-helper/node_modules/.bin/trail"


class _Limit(ValueError):
    pass


def _root(workspace: Path) -> Path:
    workspace = workspace.resolve()
    return workspace.parent / f".{workspace.name}.rootcoz-graft"


def _disk_size(
    path: Path,
    deadline: float | None = None,
    *,
    limit: int | None = None,
    reject_symlinks: bool = True,
) -> int:
    limit = None if limit is None else limit
    total = 0
    for directory, dirs, files in os.walk(path, followlinks=False):
        for file in dirs + files:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("graph deadline")
            entry = Path(directory) / file
            try:
                if entry.is_symlink() and reject_symlinks:
                    raise ValueError("graph contains symlink")
                total += entry.lstat().st_size
            except FileNotFoundError:
                # A peer build may replace this graph while counting workspace usage.
                continue
            if limit and total > limit:
                return total
    return total


def _workspace_graph_size(root: Path) -> int:
    """Measure graph storage without following symlinks in unrelated directories."""
    if not root.is_dir() or root.is_symlink():
        return 0
    total = 0
    for item in root.iterdir():
        try:
            total += (
                _disk_size(item, limit=0, reject_symlinks=False)
                if item.is_dir() and not item.is_symlink()
                else item.lstat().st_size
            )
        except FileNotFoundError:
            # Another repo's rebuild can remove its old graph during this scan.
            continue
    return total


def _bounded(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float,
    disk: Path | None = None,
    max_output: int | None = -1,
    discard_output: bool = False,
    env_extra: dict[str, str] | None = None,
    env_strip: Sequence[str] = (),
) -> bytes:
    if max_output == -1:
        max_output = MAX_OUTPUT
    env = {k: v for k, v in os.environ.items() if k not in env_strip}
    env["DO_NOT_TRACK"] = "1"
    if env_extra:
        env.update(env_extra)
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        # A build narrates one line per file; nobody reads it, so it is discarded
        # rather than buffered (27k lines for a large clone).
        stdout=subprocess.DEVNULL if discard_output else subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    output = bytearray()
    deadline = time.monotonic() + timeout

    def _check_limits() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("subprocess timed out")
        if (
            disk is not None
            and _disk_size(disk, deadline, limit=None) > max_workspace_graph_bytes()
        ):
            raise _Limit("workspace graph budget")

    try:
        if discard_output:
            # Nothing to read: stdout is DEVNULL, so process.stdout is None and
            # the selector loop below cannot run (that assert used to fire on
            # every build). Poll the child instead.
            while process.poll() is None:
                _check_limits()
                time.sleep(0.05)
            if process.wait() != 0:
                raise subprocess.CalledProcessError(process.returncode, argv)
            return b""
        with selectors.DefaultSelector() as selector:
            assert process.stdout is not None
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map() or process.poll() is None:
                _check_limits()
                for key, _ in selector.select(
                    timeout=min(0.1, max(0.001, deadline - time.monotonic()))
                ):
                    room = (
                        65536
                        if max_output is None
                        else min(65536, max_output + 1 - len(output))
                    )
                    chunk = os.read(key.fd, room)
                    if chunk:
                        output.extend(chunk)
                        if max_output is not None and len(output) > max_output:
                            raise _Limit("subprocess output limit")
                    else:
                        selector.unregister(key.fileobj)
        if process.wait() != 0:
            raise subprocess.CalledProcessError(process.returncode, argv)
        return bytes(output)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        if process.stdout:
            process.stdout.close()


def _run(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float,
    disk: Path | None = None,
    max_output: int | None = -1,
    discard_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run one trail command.

    ``max_output`` bounds the reply a *query* returns; a build prints a line per
    file, so it passes ``None`` — capping it made every large repository fail
    with a misleading "limit" reason.
    """
    return subprocess.CompletedProcess(
        argv,
        0,
        _bounded(
            argv,
            cwd=cwd,
            timeout=timeout,
            disk=disk,
            max_output=max_output,
            discard_output=discard_output,
        ).decode("utf-8"),
        "",
    )


def _relative(path: str) -> Path:
    relative = Path(path)
    if (
        not path
        or relative.is_absolute()
        or any(part in ("..", ".") for part in relative.parts)
        or path.startswith("-")
        or "\\" in path
        or "\x00" in path
    ):
        raise ValueError("invalid path")
    return relative


def _safe_file(repo: Path, relative: Path) -> Path | None:
    try:
        current = repo
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return None
        if not current.is_file() or not current.resolve().is_relative_to(
            repo.resolve()
        ):
            return None
        return current
    except OSError, RuntimeError:
        return None


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("graph deadline")
    return remaining


def _remaining_timeout(deadline: float | None) -> float | None:
    """Remaining seconds before *deadline*, clamped at zero, or ``None``."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _deadline_fired(deadline: float | None) -> bool:
    """Whether the index clock has run out.

    The one classifier for the index deadline, asked at the catch site: a build
    that overruns ``graph_build_timeout_seconds()`` and a ``_sources`` that
    overruns ``MAX_SECONDS`` raise the same ``TimeoutError``, so the clock — not
    the exception type — decides whether the repository was refused or is broken.
    """
    return deadline is not None and time.monotonic() >= deadline


def _is_excluded_path(relative: Path) -> bool:
    """Whether any parent directory of *relative* is an excluded tree."""
    return any(part in _EXCLUDED_DIRS for part in relative.parts[:-1])


def _open_nofollow(path: str, flags: int) -> int:
    """Open *path* without following symlinks or blocking on FIFOs."""
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _is_number(value: Any) -> TypeGuard[int | float]:
    """True for int/float marker values, explicitly rejecting JSON booleans."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _retry_seconds(head: str | None, *, long_backoff: bool) -> int:
    return (
        UNCHANGED_HEAD_RETRY_SECONDS
        if (long_backoff and head is not None)
        else FAILED_RETRY_SECONDS
    )


def _repo_head(repo: Path, *, timeout: float | None = None) -> str | None:
    """Resolve *repo*'s ``HEAD`` commit SHA without walking outside *repo*."""
    try:
        if (
            repo.is_symlink()
            or not repo.is_dir()
            or (repo / ".git").is_symlink()
            or not (repo / ".git").exists()
        ):
            return None
        effective = (
            HEAD_TIMEOUT_SECONDS
            if timeout is None
            else min(HEAD_TIMEOUT_SECONDS, timeout)
        )
        if effective <= 0:
            return None
        raw = _bounded(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=repo,
            timeout=effective,
            max_output=256,
            env_extra={"GIT_CEILING_DIRECTORIES": str(repo.resolve().parent)},
            env_strip=_GIT_ENV_STRIP,
        )
        head = raw.decode("utf-8").strip()
    except OSError, ValueError, TimeoutError, subprocess.SubprocessError:
        return None
    return head if _COMMIT_SHA_RE.fullmatch(head) else None


def _marker_head_changed(
    payload: dict[str, Any],
    repo: Path | None,
    *,
    current_head: Any = _UNSET,
    timeout: float | None = None,
) -> bool:
    """Whether *repo* has advanced to a different commit than *payload*'s ``head``."""
    marker_head = payload.get("head")
    if not isinstance(marker_head, str) or not marker_head:
        return False
    if current_head is _UNSET:
        if repo is None:
            return False
        current_head = _repo_head(repo, timeout=timeout)
    return isinstance(current_head, str) and current_head != marker_head


def _budget_limit_increased(payload: dict[str, Any]) -> bool:
    """Whether the active workspace graph budget exceeds the marker's recorded limit."""
    limit = payload.get("budget_limit")
    return _is_number(limit) and max_workspace_graph_bytes() > limit


def _build_timeout_increased(payload: dict[str, Any]) -> bool:
    """Whether the active build timeout exceeds the marker's recorded timeout."""
    recorded = payload.get("build_timeout")
    return _is_number(recorded) and graph_build_timeout_seconds() > recorded


def budget_marker_reason(
    destination: Path,
    *,
    repo: Path | None = None,
    current_head: Any = _UNSET,
    timeout: float | None = None,
) -> str | None:
    """The reason of a live backoff marker under ``destination``, if any."""
    marker = destination / "budget.json"
    if (
        marker.is_symlink()
        or destination.is_symlink()
        or destination.parent.is_symlink()
    ):
        return None
    try:
        payload = json.loads(marker.read_text())
    except OSError, ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    retry_after = payload.get("retry_after")
    if not _is_number(retry_after) or time.time() >= retry_after:
        return None
    # A marker written before ``reason`` existed means the budget: that was
    # its only writer.
    reason = str(payload.get("reason") or "workspace graph budget")
    if reason == "workspace graph budget" and _budget_limit_increased(payload):
        return None
    if _marker_head_changed(payload, repo, current_head=current_head, timeout=timeout):
        return None
    return reason


def _write_budget_marker(
    destination: Path,
    used: int,
    reason: str,
    *,
    guard_size: bool,
    head: str | None = None,
    long_backoff: bool | None = None,
) -> None:
    """Write the one backoff marker every refusal shares.

    A symlinked marker (or parent) is never written — the readers refuse those
    too. ``guard_size`` is the admission rule and stays there: a marker that
    would itself overflow the budget is not written. The post-build drop
    deliberately does not guard, because its marker is the only residue of the
    graph it just deleted and skipping it rebuilt that repository every session.
    """
    if destination.is_symlink() or destination.parent.is_symlink():
        return
    previous = destination / "budget.json"
    if previous.is_symlink():
        return
    use_long = (reason != "deadline") if long_backoff is None else long_backoff
    payload: dict[str, Any] = {
        "budget_used": used,
        "retry_after": time.time() + _retry_seconds(head, long_backoff=use_long),
        "reason": reason,
    }
    if reason == "workspace graph budget":
        payload["budget_limit"] = max_workspace_graph_bytes()
    if head is not None:
        payload["head"] = head
    marker = json.dumps(payload)
    if guard_size:
        previous_size = (
            previous.stat().st_size
            if previous.is_file() and not previous.is_symlink()
            else 0
        )
        if len(marker) - previous_size > max_workspace_graph_bytes():
            return
    try:
        destination.mkdir(parents=True, exist_ok=True)
        previous.write_text(marker)
    except OSError:
        logger.warning(
            "graph indexing: could not record the refusal marker in %s", destination
        )


#: (path, mtime_ns, size) -> sha256. A query re-reads the manifest twice; without
#: this cache every query hashed the entire clone twice, which for a 557 MB
#: forklift snapshot is the whole query budget. Only changed files are re-hashed.
_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_HASH_CACHE_LIMIT = 200_000


def _file_digest(
    source: Path, info: os.stat_result, deadline: float | None, src: BinaryIO
) -> str:
    """Hash one already-opened regular file in chunks, never loading it whole."""
    key = (str(source), info.st_mtime_ns, info.st_size)
    cached = _HASH_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    while True:
        if deadline is not None:
            _remaining(deadline)
        chunk = src.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    value = digest.hexdigest()
    if len(_HASH_CACHE) >= _HASH_CACHE_LIMIT:
        _HASH_CACHE.clear()
    _HASH_CACHE[key] = value
    return value


def _iter_nul_stream(
    fd: int, deadline_at: float, *, deadline: float | None = None
) -> Iterator[bytes]:
    """Yield NUL-separated records from *fd*, waiting no longer than the deadline.

    The descriptor is switched to non-blocking and awaited with ``select``, so a
    producer that stops writing cannot park the caller inside ``os.read`` past
    its timeout — which is exactly what a blocking read did: a stalled ``git``
    left an indexing worker (or a graph query) hanging instead of timing out.
    """
    os.set_blocking(fd, False)
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if now >= deadline_at or (deadline is not None and now >= deadline):
                raise TimeoutError("source scan timed out")
            wait = min(0.1, max(0.001, min(deadline_at, deadline or deadline_at) - now))
            if not selector.select(timeout=wait):
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                break
            pending += chunk
            *complete, pending = pending.split(b"\0")
            for raw in complete:
                if raw:
                    yield raw
    if pending:
        yield pending


def _iter_listed_paths(repo: Path, deadline: float | None) -> Iterator[Path]:
    """Yield git-visible paths as they stream, never holding the whole listing.

    ``git ls-files`` for a large clone is hundreds of kilobytes of NUL-separated
    paths; buffering it whole was the last unbounded allocation in the scan. The
    stream is split as it arrives, so only the current path is resident, and the
    wait is bounded (see ``_iter_nul_stream``).
    """
    timeout = min(MAX_SECONDS, _remaining(deadline)) if deadline else MAX_SECONDS
    process = subprocess.Popen(
        list(_GIT_LS_FILES_ARGV),
        cwd=repo,
        env={**os.environ, "DO_NOT_TRACK": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert process.stdout is not None
        for raw in _iter_nul_stream(
            process.stdout.fileno(),
            time.monotonic() + timeout,
            deadline=deadline,
        ):
            try:
                relative = _relative(os.fsdecode(raw))
            except ValueError:
                continue
            if _is_excluded_path(relative):
                continue
            yield relative
        if process.wait() != 0:
            raise subprocess.CalledProcessError(process.returncode, "git ls-files")
    finally:
        if process.poll() is None:
            process.kill()
        if process.stdout is not None:
            process.stdout.close()


def _sources(repo: Path, deadline: float | None = None) -> dict[str, str]:
    """Git-visible files only; hash actual content, including ignored-file changes in the listing."""
    result: dict[str, str] = {}
    started = time.monotonic()
    for relative in _iter_listed_paths(repo, deadline):
        if time.monotonic() - started > MAX_SECONDS or (
            deadline is not None and time.monotonic() >= deadline
        ):
            raise TimeoutError("source scan timed out")
        source = _safe_file(repo, relative)
        if source is None:
            continue
        with open(source, "rb", opener=_open_nofollow) as src:
            info = os.fstat(src.fileno())
            if not stat.S_ISREG(info.st_mode):
                continue
            result[str(relative)] = _file_digest(source, info, deadline, src)
    if deadline is not None:
        _remaining(deadline)
    return result


def _estimated_graph_bytes(
    repo: Path, manifest: dict[str, str], deadline: float | None
) -> int:
    """Rough size of the graph this manifest would build, before building it.

    The snapshot is a byte copy of every manifest file, so the source bytes are
    exact and the trail index adds ~10% (forklift measured 557 MB + 48 MB). The
    admission gate needs this *before* the build: a repository that cannot fit
    used to be admitted, built for up to ``graph_build_timeout_seconds()`` and
    only then measured and dropped, which is most of the two minutes one chat
    waited for its first answer. Counting stops at the caller's clock; the build
    re-checks anyway.
    """
    total = 0
    for path in manifest:
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            total += (repo / path).lstat().st_size
        except OSError:
            continue  # A vanished file is the post-build check's problem.
    return total + total // 10


def _source_stamp(repo: Path) -> str:
    """Cheap bounded change signal for sources too large to hash normally."""
    listing = _bounded(
        list(_GIT_LS_FILES_ARGV),
        cwd=repo,
        timeout=MAX_SECONDS,
    )
    digest = hashlib.sha256(listing)
    for raw in listing.split(b"\0"):
        if not raw:
            continue
        try:
            relative = _relative(os.fsdecode(raw))
            if _is_excluded_path(relative):
                continue
            source = _safe_file(repo, relative)
            if source is not None:
                info = source.stat()
                digest.update(f"{info.st_size}:{info.st_mtime_ns}".encode())
        except OSError, ValueError:
            continue
    return digest.hexdigest()


def _valid_repo(workspace: Path, name: str, repo: Path) -> bool:
    return (
        bool(name)
        and name not in (".", "..")
        and "/" not in name
        and "\\" not in name
        and not repo.is_symlink()
        and repo.resolve() == workspace / name
        and repo.is_dir()
        and (repo / ".git").exists()
    )


def _manifest(destination: Path) -> dict[str, str] | None:
    try:
        if (
            destination.is_symlink()
            or (destination / "snapshot").is_symlink()
            or (destination / "graph").is_symlink()
            or (destination / "manifest.json").is_symlink()
            or not (destination / "graph").is_dir()
            or not (destination / "snapshot").is_dir()
        ):
            return None
        manifest = json.loads((destination / "manifest.json").read_text())
        if (
            not isinstance(manifest, dict)
            or not manifest
            or any(
                not isinstance(p, str) or not isinstance(h, str) or len(h) != 64
                for p, h in manifest.items()
            )
        ):
            return None
        return manifest
    except OSError, ValueError:
        return None


def _index_one(
    workspace: Path,
    root: Path,
    name: str,
    repo_value: Path,
    reserve: Callable[..., str | None] | None = None,
    release: Callable[[Path], None] | None = None,
    deadline: float | None = None,
    budget_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    repo = Path(repo_value)
    if not _valid_repo(workspace, name, repo):
        return {"status": "skipped", "reason": "invalid repository"}
    destination = root / name
    manifest = None
    head: str | None = None
    #: Whether this run began writing ``destination``. Only a partial build of
    #: our own may be dropped when the clock fires: the graph that was there
    #: before this run is not this run's to destroy.
    building = False
    build_timeout: int | None = None
    try:
        if root.is_symlink() or (root.exists() and not root.is_dir()):
            return {"status": "failed", "reason": "invalid graph root"}
        if destination.is_symlink():
            return {"status": "failed", "reason": "invalid graph directory"}
        # Acquire the process-wide slot before scanning, hashing, or copying
        # snapshots so concurrent multi-repo jobs cannot contend on disk/CPU
        # ahead of the gate and trip ``_sources()``'s 30s timeout.
        with _build_slot(deadline):
            head = _repo_head(repo, timeout=_remaining_timeout(deadline))
            manifest = _sources(repo, deadline)
            if not manifest:
                if destination.exists():
                    shutil.rmtree(destination)
                return {"status": "skipped", "reason": "no eligible files"}
            if manifest == _manifest(destination):
                stale_marker = destination / "budget.json"
                try:
                    if not stale_marker.is_symlink():
                        stale_marker.unlink(missing_ok=True)
                except OSError:
                    logger.warning(
                        "graph indexing: could not remove stale marker in %s",
                        destination,
                    )
                return {"status": "unchanged", "files": len(manifest)}
            if (
                reserve is not None
                and (
                    refusal := reserve(
                        destination,
                        _estimated_graph_bytes(repo, manifest, deadline),
                        head,
                    )
                )
                is not None
            ):
                return {"status": "skipped", "reason": refusal}
            if destination.exists():
                shutil.rmtree(destination)
            building = True
            snapshot = destination / "snapshot"
            graph = destination / "graph"
            snapshot.mkdir(parents=True, mode=0o700)
            total = 0
            for path, digest in manifest.items():
                if deadline is not None:
                    _remaining(deadline)
                source = _safe_file(repo, _relative(path))
                if source is None:
                    raise ValueError("source changed")
                target = snapshot / path
                target.parent.mkdir(parents=True, exist_ok=True)
                digest_hasher = hashlib.sha256()
                with (
                    open(source, "rb", opener=_open_nofollow) as src,
                    open(target, "wb") as dst,
                ):
                    # Streamed, not read whole: a single large tracked binary used to
                    # be loaded into memory here, four repositories at a time.
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        digest_hasher.update(chunk)
                        dst.write(chunk)
                        total += len(chunk)
                if digest_hasher.hexdigest() != digest:
                    raise ValueError("source changed")
            active_build_timeout = graph_build_timeout_seconds()
            try:
                _run(
                    [TRAIL, "--dir", str(graph), "build", str(snapshot)],
                    cwd=snapshot,
                    timeout=(
                        active_build_timeout
                        if deadline is None
                        else min(active_build_timeout, _remaining(deadline))
                    ),
                    disk=destination,
                    discard_output=True,
                )
            except TimeoutError:
                build_timeout = active_build_timeout
                raise
            if not graph.is_dir() or graph.is_symlink():
                raise _Limit("graph disk limit")
            if _sources(repo, deadline) != manifest:
                raise ValueError("source changed")
            (destination / "manifest.json").write_text(json.dumps(manifest))
            # The budget is a hard bound, not an admission hint: a build admitted
            # while under budget can finish over it. Drop this graph rather than
            # leave the workspace above the limit, and record why so the next run
            # retries only after the backoff. The check runs even when the clock
            # fired during the build: an over-budget graph left in place is rejected
            # by every query and its manifest still reads as current, so it would
            # never be rebuilt. ``index_repositories`` already holds
            # ``workspace_lock(workspace)`` across the entire run, so only the
            # in-process ``budget_lock`` (``gate``) is needed to serialize sibling
            # workers without nesting a second flock on ``.rootcoz-graft`` (#917).
            with budget_lock if budget_lock is not None else nullcontext():
                workspace_used = _workspace_graph_size(root)
                budget = max_workspace_graph_bytes()
                if workspace_used > budget:
                    repo_used = _disk_size(destination, limit=0, reject_symlinks=False)
                    shutil.rmtree(destination, ignore_errors=True)
                    _write_budget_marker(
                        destination,
                        workspace_used,
                        "workspace graph budget",
                        guard_size=False,
                        head=head,
                        long_backoff=repo_used > budget,
                    )
                    return {"status": "skipped", "reason": "workspace graph budget"}
            return {"status": "indexed", "files": len(manifest), "bytes": total}
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
        if _deadline_fired(deadline):
            # The clock ran out, not the repository: a deadline skip is not a
            # failure, and a failed.json here would retry a healthy repo forever.
            if building:
                # Only our own partial build goes. A graph that was already
                # complete stays where it is — the clock ran out while
                # *verifying* it, and a query re-hashes the sources before it
                # answers, so a possibly-stale graph is refused, not trusted.
                shutil.rmtree(destination, ignore_errors=True)
            if _manifest(destination) is None:
                # Nothing usable is left here, so record the refusal: the funnel
                # then backs off instead of re-hashing this repository every
                # session, which is the cost that made the deadline a never-run.
                # This repository's own tree, not a workspace scan: the clock
                # is spent, and walking every graph here is what kept the
                # preparation waiting. The field is informational.
                _write_budget_marker(
                    destination,
                    _disk_size(destination, limit=0, reject_symlinks=False),
                    "deadline",
                    guard_size=True,
                    head=head,
                )
            return {"status": "skipped", "reason": "deadline"}
        if not destination.is_symlink():
            shutil.rmtree(destination, ignore_errors=True)
            try:
                # Skip _source_stamp only when _sources() itself timed out on a
                # known HEAD (avoids spending another MAX_SECONDS rescanning);
                # other pre-manifest failures keep a stamp so uncommitted fixes
                # still trigger immediate retry.
                stamp = (
                    _source_stamp(repo)
                    if manifest is None
                    and not (head is not None and isinstance(exc, TimeoutError))
                    else None
                )
            except OSError, ValueError, TimeoutError, subprocess.SubprocessError:
                stamp = None  # Oversized listings still get a bounded retry.
            try:
                destination.mkdir(parents=True, exist_ok=True)
                failed_payload: dict[str, Any] = {
                    "manifest": manifest,
                    "stamp": stamp,
                    "retry_after": time.time()
                    + _retry_seconds(
                        head, long_backoff=isinstance(exc, (TimeoutError, _Limit))
                    ),
                }
                if head is not None:
                    failed_payload["head"] = head
                if isinstance(exc, _Limit) and str(exc) == "workspace graph budget":
                    failed_payload["budget_limit"] = max_workspace_graph_bytes()
                if isinstance(exc, TimeoutError) and build_timeout is not None:
                    failed_payload["build_timeout"] = build_timeout
                (destination / "failed.json").write_text(json.dumps(failed_payload))
            except OSError:
                pass  # Failure must not mask the original indexing outcome.
        return {
            "status": "failed",
            "reason": type(exc).__name__,
            "truncated": isinstance(exc, _Limit),
        }
    finally:
        if release is not None:
            release(destination)


def index_repositories(
    workspace: Path, cloned_repos: dict[str, Path], *, deadline: float | None = None
) -> dict[str, Any]:
    """Build per-repo graphs while reserving aggregate workspace disk capacity.

    ``deadline`` bounds the whole run: no repository work starts past it, and an
    admitted repository checks it at every stage. ``None`` keeps the analysis
    callers unbounded, exactly as before.

    shortcut: graphs live under their own workspace (``_root``), so the same
    repository at an unchanged HEAD is rebuilt once per workspace — a job and a
    chat that clone the same 557 MB upstream pay for it twice. Upgrade to a
    commit-keyed store shared by all workspaces (with its own eviction and
    budget) when that duplication starts costing more than one build.
    """
    workspace = Path(workspace).resolve()
    root = _root(workspace)
    gate = threading.Lock()
    #: Destination -> the bytes it was admitted for, held until its build ends.
    reservations: dict[Path, int] = {}

    def reserve(
        destination: Path, estimate: int, head: str | None = None
    ) -> str | None:
        """Admit a graph, or refuse it and name why (first reason wins).

        The reason is returned rather than re-derived: this is where both the
        budget and the clock decision are made, and a bare ``bool`` forced the
        caller to guess — which is how a spent deadline ended up with a
        ``deadline`` marker and a ``workspace graph budget`` outcome line.

        ``estimate`` is what the graph will need, so a repository that cannot fit
        is refused here, before its build, instead of being built and discarded.
        """
        with gate:
            used = _workspace_graph_size(root)
            if _deadline_fired(deadline):
                _write_budget_marker(
                    destination, used, "deadline", guard_size=True, head=head
                )
                return "deadline"
            old = _disk_size(destination, limit=0) if destination.exists() else 0
            budget = max_workspace_graph_bytes()
            # A graph already there is replaced, not added: subtract it. Charge
            # the peers that are mid-build their admitted estimate, less what
            # their snapshot already occupies (``used`` counts that): their
            # written bytes are zero until they start writing, so charging only
            # those let four workers each pass this check and then build graphs
            # the post-build measure dropped.
            inflight = sum(
                max(0, granted - _disk_size(item, limit=0, reject_symlinks=False))
                for item, granted in reservations.items()
                if not item.is_symlink()
            )
            if used - old + inflight + estimate >= budget:
                # Persist a bounded skip, without overwriting an existing graph.
                # Only a repository that exceeds the workspace budget on its own
                # gets the long unchanged-HEAD backoff; a squeeze caused by
                # sibling graphs or in-flight peer reservations keeps the short
                # retry window so freed space is picked up promptly.
                _write_budget_marker(
                    destination,
                    used,
                    "workspace graph budget",
                    guard_size=True,
                    head=head,
                    long_backoff=estimate >= budget,
                )
                return "workspace graph budget"
            reservations[destination] = estimate
            return None

    def release(destination: Path) -> None:
        with gate:
            reservations.pop(destination, None)

    # Size the per-job executor up to the setting ceiling rather than the
    # current limit so all repositories can reach ``_build_slot`` and benefit
    # immediately if an admin raises ``max_concurrent_graft_builds`` mid-job,
    # while ``_build_slot`` enforces the exact process-wide trail concurrency.
    from rootcoz.config import MAX_CONCURRENT_GRAFT_BUILDS_CEILING

    with workspace_lock(workspace, deadline=deadline):
        if not cloned_repos:
            return {}
        workers = max(
            1,
            min(
                len(cloned_repos),
                max(MAX_CONCURRENT_GRAFT_BUILDS_CEILING, max_concurrent_graft_builds()),
            ),
        )
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                name: pool.submit(
                    _index_one,
                    workspace,
                    root,
                    name,
                    cloned_repos[name],
                    reserve,
                    release,
                    deadline,
                    gate,
                )
                for name in cloned_repos
            }
            results = {}
            for name, future in futures.items():
                try:
                    results[name] = future.result()
                except Exception as exc:  # noqa: BLE001 - isolate and sanitize unexpected worker failures
                    results[name] = {"status": "failed", "reason": type(exc).__name__}
    return results


def log_index_outcomes(outcomes: dict[str, Any], *, job_id: str = "") -> str | None:
    """Log only safe repository scope and known result categories, never paths or output.

    One aggregated line per run, carrying the job id. Two reasons, both learned
    the hard way: per-repo lines once shared one format string, so simple_logger's
    duplicate filter collapsed them into a single "repeated N times" entry (the
    filter keys on the rendered text now, so that is history; one line per run is
    still what an operator reads); and this runs inside the indexing thread pool,
    where the ``[job_id=…]`` context is not propagated, so without the id the
    outcome cannot be attributed to a run at all.
    """
    parts: list[str] = []
    for name, result in outcomes.items():
        # Only log the name when it matches the safe clone naming convention.
        scope = (
            name
            if name.isascii()
            and name.replace("-", "").replace("_", "").replace(".", "").isalnum()
            else "invalid"
        )
        status = result.get("status", "failed")
        reason = result.get("reason", "")
        if status not in {"indexed", "unchanged", "skipped", "failed"}:
            status = "failed"
        if reason not in {
            "invalid repository",
            "no eligible files",
            "workspace graph budget",
            "deadline",
            "invalid graph root",
            "invalid graph directory",
            "TimeoutError",
            "FileNotFoundError",
            "CalledProcessError",
            "_Limit",
        }:
            reason = "error" if status == "failed" else "none"
        if result.get("truncated"):
            reason = "limit"
        parts.append(f"{scope}:{status}:{reason}")
    if not parts:
        return None
    # The rendered line is returned as well as logged: tests assert on the value
    # instead of attaching handlers to a logger whose plumbing (propagate=False,
    # duplicate filter) made those assertions order-dependent.
    line = f"graft_index job={job_id or '-'} {len(parts)} repo(s): {' '.join(parts)}"
    logger.info(line)
    return line


#: A trailing line reference after a path: ``path:12`` or ``path:L10-L20``.
#: Both forms are real upstream output (``ask``/``grep`` emit ranges since the
#: code map gained spans), so the validator accepts and preserves either.
_POINTER_SUFFIX_RE = re.compile(r"^(?:\d+|L\d+(?:-L\d+)?)$")


def _is_allowed_location(relative: str, allowed: set[str]) -> bool:
    """Whether a repo-relative location is indexed content.

    Files must be in the snapshot manifest. Directories are allowed when they
    contain indexed files: ``map`` groups its output by directory (``dirs[].
    path`` can be ``simple_logger/tests``, which is not itself a manifest
    entry), and rejecting those made ``repo_map`` fail outright.
    """
    if relative in allowed:
        return True
    prefix = relative.rstrip("/") + "/"
    return any(path.startswith(prefix) for path in allowed)


def _validate_paths(
    value: Any,
    snapshot: Path,
    repo: Path,
    allowed: set[str],
    deadline: float | None = None,
) -> Any:
    """All location-bearing fields must stay inside the indexed snapshot."""
    if deadline is not None:
        _remaining(deadline)
    if isinstance(value, list):
        return [
            _validate_paths(item, snapshot, repo, allowed, deadline) for item in value
        ]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in (
                "file",
                "path",
                "filePath",
                "relativePath",
                "sourcePath",
                "pointer",
                "location",
            ):
                if not isinstance(item, str):
                    raise ValueError("invalid pointer")
                text, sep, suffix = item, "", ""
                if not item.startswith("/") and item not in allowed:
                    prefix, _, line = item.rpartition(":")
                    if prefix and _POINTER_SUFFIX_RE.match(line):
                        text, sep, suffix = prefix, ":", line
                candidate = Path(text)
                if candidate.is_absolute():
                    try:
                        candidate = candidate.relative_to(snapshot)
                    except ValueError:
                        raise ValueError("invalid pointer") from None
                relative = _relative(str(candidate))
                if not _is_allowed_location(str(relative), allowed):
                    raise ValueError("invalid pointer")
                # A file must still be a regular file under the clone; a
                # directory location has no file to check.
                if str(relative) in allowed and _safe_file(repo, relative) is None:
                    raise ValueError("invalid pointer")
                out[key] = str(relative) + sep + suffix
            else:
                out[key] = _validate_paths(item, snapshot, repo, allowed, deadline)
        return out
    return value


def _require_bool(section: dict[str, Any], key: str) -> bool:
    value = section.get(key)
    if type(value) is not bool:
        raise ValueError("invalid freshness payload")
    return value


def _item_count(value: Any, *, accept_list: bool = True) -> int:
    if value is None:
        return 0
    if accept_list and isinstance(value, list):
        return len(value)
    if type(value) is int and value >= 0:
        return value
    raise ValueError("invalid freshness payload")


def _compact_freshness(raw: Any) -> dict[str, Any]:
    """Reduce ``trail build --check --json`` output to a fixed-size verdict and counts."""
    if not isinstance(raw, dict):
        raise ValueError("invalid freshness payload")  # noqa: TRY004
    graph = raw.get("graph")
    if not isinstance(graph, dict):
        raise ValueError("invalid freshness payload")  # noqa: TRY004
    graph_ok = _require_bool(graph, "ok")
    graph_missing = _require_bool(graph, "missing")
    pending = (
        _item_count(graph["pending"], accept_list=False)
        if graph.get("pending") is not None
        else _item_count(graph.get("pendingIds"))
    )
    summary: dict[str, Any] = {
        "fresh": graph_ok and not graph_missing,
        "graph": {
            "ok": graph_ok,
            "missing": graph_missing,
            "nodes": _item_count(graph.get("nodes"), accept_list=False),
            "added": _item_count(graph.get("added")),
            "removed": _item_count(graph.get("removed")),
            "changed": _item_count(graph.get("changed")),
            "stale": _item_count(graph.get("stale")),
            "pending": pending,
        },
    }
    if "context" in raw:
        ctx = raw["context"]
        if not isinstance(ctx, dict):
            raise ValueError("invalid freshness payload")
        summary["context"] = {
            "ok": _require_bool(ctx, "ok"),
            "missing": _require_bool(ctx, "missing"),
            "content_drift": _item_count(ctx.get("contentDrift")),
            "removed": _item_count(ctx.get("removed")),
            "coverage": _item_count(ctx.get("coverage")),
            "index_drift": _item_count(ctx.get("indexDrift")),
        }
    return summary


def query_repo(
    workspace: Path,
    scope: str,
    tool: str,
    params: dict[str, Any],
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Query only current indexed content. Never return stale graph data."""
    deadline = deadline if deadline is not None else time.monotonic() + QUERY_SECONDS
    workspace = Path(workspace).resolve()
    if (
        not isinstance(scope, str)
        or not scope
        or scope in (".", "..")
        or "/" in scope
        or "\\" in scope
    ):
        return {"status": "skipped", "reason": "invalid scope"}
    if tool not in (
        "find_code",
        "find_all",
        "file_api",
        "trace_calls",
        "check_freshness",
        "repo_map",
    ):
        return {"status": "skipped", "reason": "unknown tool"}
    repo = workspace / scope
    root = _root(workspace)
    destination = root / scope
    snapshot, graph = destination / "snapshot", destination / "graph"
    if root.is_symlink() or not root.is_dir():
        return {"status": "skipped", "reason": "invalid graph root"}
    if not _valid_repo(workspace, scope, repo):
        return {"status": "skipped", "reason": "invalid repository"}
    try:
        with workspace_lock(workspace, deadline=deadline):
            return _query_locked(
                repo, destination, snapshot, graph, tool, params, deadline
            )
    except TimeoutError:
        return {"status": "failed", "reason": "TimeoutError", "truncated": False}


def _query_locked(
    repo: Path,
    destination: Path,
    snapshot: Path,
    graph: Path,
    tool: str,
    params: dict[str, Any],
    deadline: float,
) -> dict[str, Any]:
    """Read and validate one graph under the same lock as its writers."""
    try:
        _remaining(deadline)
        manifest = _manifest(destination)
        if manifest is None:
            return {"status": "skipped", "reason": "repository not indexed"}
        if _sources(repo, deadline) != manifest:
            return {"status": "stale", "reason": "source changed; use read/grep"}
        if _disk_size(destination, deadline, limit=None) > max_workspace_graph_bytes():
            raise _Limit("workspace graph budget")
        if tool == "find_code":
            argv = ["ask", "--json", params["query"]]
            limit = params.get("limit")
            if limit not in (None, ""):
                limit = int(limit)
                if not 1 <= limit <= 20:
                    raise ValueError("invalid limit")
                argv += ["--limit", str(limit)]
        elif tool == "find_all":
            argv = ["grep", "--json", "--fixed", params["pattern"]]
        elif tool == "file_api":
            path = str(_relative(params["path"]))
            if path not in manifest or _safe_file(repo, Path(path)) is None:
                raise ValueError("invalid path")
            argv = ["skeleton", "--json", path]
        elif tool == "trace_calls":
            argv = ["callers", "--json", params["symbol"]]
            direction, depth = params.get("direction", "in"), params.get("depth", 1)
            if (
                direction not in ("in", "out")
                or type(depth) is not int
                or not 1 <= depth <= 10
            ):
                raise ValueError("invalid traversal")
            argv += ["--direction", direction, "--depth", str(depth)]
        elif tool == "check_freshness":
            # trail-code moved freshness off `check` (now a learnings diff) to this.
            argv = ["build", "--check", "--json"]
        else:
            limit = params.get("max_dirs", 16)
            if type(limit) is not int or not 1 <= limit <= 30:
                raise ValueError("invalid limit")
            argv = ["map", "--json", "--max-dirs", str(limit)]
        if tool in ("find_code", "find_all") and params.get("path"):
            path = str(_relative(params["path"]))
            if not any(p == path or p.startswith(path + "/") for p in manifest):
                raise ValueError("invalid path")
            argv += ["--in", path]
        for key in ("query", "pattern", "symbol"):
            if key in params and (
                not isinstance(params[key], str)
                or not params[key]
                or len(params[key]) > 2048
                or params[key].startswith("-")
            ):
                raise ValueError("invalid query")
        output_limit = (
            _FRESHNESS_MAX_OUTPUT if tool == "check_freshness" else MAX_OUTPUT
        )
        output = _run(
            [
                TRAIL,
                "--dir",
                str(graph),
                *argv,
                *([] if tool == "check_freshness" else ["--no-refresh"]),
                str(snapshot),
            ],
            cwd=snapshot,
            timeout=_remaining(deadline),
            max_output=output_limit,
        ).stdout
        raw_bytes = len(output.encode())
        if raw_bytes > output_limit:
            raise _Limit("query output limit")
        _remaining(deadline)
        parsed = json.loads(output)
        if tool == "check_freshness":
            data = _compact_freshness(parsed)
            logger.debug("Compacted check_freshness payload (%d raw bytes)", raw_bytes)
        else:
            data = _validate_paths(parsed, snapshot, repo, set(manifest), deadline)
        if _disk_size(destination, deadline, limit=None) > max_workspace_graph_bytes():
            raise _Limit("workspace graph budget")
        if _sources(repo, deadline) != manifest:
            return {"status": "stale", "reason": "source changed; use read/grep"}
        _remaining(deadline)
        return {"status": "ok", "result": data}
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        UnicodeError,
        TimeoutError,
        subprocess.SubprocessError,
    ) as exc:
        return {
            "status": "failed",
            "reason": type(exc).__name__,
            "truncated": isinstance(exc, _Limit),
        }


def roots_needing_index(
    workspace: Path, cloned_repos: dict[str, Path], *, deadline: float | None = None
) -> dict[str, Path]:
    """Find missing or changed graphs using the same content hashes as queries.

    ``deadline`` stops the hashing and, for every repository the run never
    reached that has no complete graph, writes the deadline marker. Without the
    marker the next session would re-hash everything — which is exactly where a
    chat index deadline runs out — and no build would ever be admitted.
    """
    workspace = Path(workspace).resolve()
    root = _root(workspace)
    with workspace_lock(workspace, deadline=deadline):
        result = {}
        names = list(cloned_repos.items())
        for position, (name, repo) in enumerate(names):
            if _deadline_fired(deadline):
                _withhold_unreached(workspace, names[position:])
                break
            if not _valid_repo(workspace, name, repo):
                continue
            manifest = (
                _manifest(root / name)
                if root.is_dir() and not root.is_symlink()
                else None
            )
            head_timeout = _remaining_timeout(deadline)
            if (
                budget_marker_reason(root / name, repo=repo, timeout=head_timeout)
                is not None
            ):
                # Respect the marker while it is live. It used to apply only when
                # the *other* graphs already exceeded the budget, so a repo that
                # itself pushed the workspace over was re-queued on every pass and
                # rebuilt (full snapshot + 120s build) only to be dropped again.
                continue
            try:
                marker = root / name / "failed.json"
                failed = (
                    json.loads(marker.read_text())
                    if root.is_dir()
                    and not root.is_symlink()
                    and not marker.parent.is_symlink()
                    and not marker.is_symlink()
                    else None
                )
            except OSError, ValueError:
                failed = None
            if manifest is not None:
                try:
                    if _sources(repo, deadline) != manifest:
                        result[name] = repo
                except OSError, ValueError, TimeoutError, subprocess.SubprocessError:
                    result[name] = repo  # Never expose a stale graph.
            elif (
                not isinstance(failed, dict)
                or not _is_number(failed.get("retry_after"))
                or time.time() >= failed["retry_after"]
                or _budget_limit_increased(failed)
                or _build_timeout_increased(failed)
                or _marker_head_changed(failed, repo, timeout=head_timeout)
            ):
                result[name] = repo
            else:
                try:
                    if (
                        _sources(repo, deadline) != failed["manifest"]
                        if failed.get("manifest") is not None
                        else failed.get("stamp") is not None
                        and _source_stamp(repo) != failed["stamp"]
                    ):
                        result[name] = repo
                except OSError, ValueError, TimeoutError, subprocess.SubprocessError:
                    pass  # Retry an unreadable source after the bounded backoff.
        return result


def _withhold_unreached(workspace: Path, pending: list[tuple[str, Path]]) -> None:
    """Mark every repository this run's clock never reached.

    A complete graph is never marked, and a repository that already holds a live
    marker keeps its own reason: the post-build drop leaves only ``budget.json``
    behind, and relabelling it ``deadline`` would hide the cause this run has to
    report.
    """
    root = _root(workspace)
    used = _workspace_graph_size(root)
    post_deadline = time.monotonic() + HEAD_TIMEOUT_SECONDS
    for name, repo in pending:
        destination = root / name
        repo_path = Path(repo)
        if not _valid_repo(workspace, name, repo_path):
            continue
        if _manifest(destination) is not None:
            continue
        current_head = _repo_head(
            repo_path, timeout=max(0.0, post_deadline - time.monotonic())
        )
        if (
            budget_marker_reason(destination, repo=repo_path, current_head=current_head)
            is not None
        ):
            continue
        _write_budget_marker(
            destination, used, "deadline", guard_size=True, head=current_head
        )


def indexed_roots(workspace: Path, *, deadline: float | None = None) -> dict[str, Path]:
    """Return direct cloned roots with completed graphs; queries recheck freshness.

    ``deadline`` bounds the wait for the workspace lock, which a graph build
    holds for its whole run: a chat turn that is not waiting for the build reads
    what is already there and carries on instead of queueing behind it.
    """
    workspace = Path(workspace)
    root = _root(workspace)
    with workspace_lock(workspace.resolve(), deadline=deadline):
        if not root.is_dir() or root.is_symlink() or not workspace.is_dir():
            return {}
        return {
            item.name: workspace / item.name
            for item in root.iterdir()
            if _manifest(item) is not None
            and _valid_repo(workspace.resolve(), item.name, workspace / item.name)
        }


def cleanup_graph(workspace: Path, *, deadline: float | None = None) -> DeleteResult:
    """Delete graphs and snapshots outside the AI-visible workspace.

    Returns what was reclaimed and what could not be removed. Sync on purpose —
    this takes a blocking ``flock`` and is a reaper step, never called from the
    event loop.

    ``deadline`` bounds the wait for that ``flock``; ``None`` waits forever, which
    is what a direct caller without a builder to race expects. When it expires
    ``TimeoutError`` propagates and nothing is deleted, because the tree still
    belongs to the builder holding the lock.
    """
    root = _root(workspace)
    with workspace_lock(Path(workspace).resolve(), deadline=deadline):
        if root.is_dir() and not root.is_symlink():
            return delete_tree(root)
        return DeleteResult(0, 0)


def reap_graph(job_id: str, workspace: Path) -> DeleteResult | _Abandoned:
    """``cleanup_graph`` as the reaper runs it: bounded, never under a builder.

    :data:`ABANDON` means the delete was abandoned, so the caller must not keep
    deleting the rest of a workspace a live builder is reading; the leftovers
    belong to the startup reclaim. One shared worker runs every queued delete, so
    an unbounded wait here is what stalled them all (#402).
    """
    lock_seconds = graph_lock_seconds()
    try:
        return cleanup_graph(workspace, deadline=time.monotonic() + lock_seconds)
    except TimeoutError:
        logger.warning(
            "graph-lock-timeout job_id=%s: graph build still holds the workspace "
            "lock after %ss; leaving the graph for the startup reclaim",
            job_id,
            lock_seconds,
        )
        return ABANDON
