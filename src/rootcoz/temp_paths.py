"""Process-temp directories for workspaces and extracted artifacts.

Also owns the reaper: the single worker that deletes workspaces **off** the event
loop. `/health` is served by the same loop that runs the analysis ``finally``
blocks, so a delete inline there stalls the probes (#402).
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import errno
import hashlib
import logging
import os
import stat
import tempfile
import threading
import time
import traceback
from collections.abc import AsyncIterator, Callable, Collection, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import NamedTuple

from rootcoz import get_child_logger
from rootcoz.url_utils import mask_url_credentials_in_text

logger = get_child_logger(__name__)


class _Abandoned:
    """Type of :data:`ABANDON`, so a return type can be a union and narrow."""

    __slots__ = ()


#: A cleanup step returns this to stop the rest of this submission's steps.
#: The tree is left for a later reclaim instead of being deleted under a live
#: builder — the startup reclaim for a per-use workspace, or the next create's
#: recovery for a reusable one; the runner still runs the ``always`` steps that
#: must not be skipped.
ABANDON = _Abandoned()


class DeleteResult(NamedTuple):
    """What a delete removed, and how many paths it could **not** remove.

    ``failed`` is the number of distinct paths left behind, so ``0`` is the only
    value that says the tree is gone. A caller deciding about reuse reads it; a
    caller that only reports reclaiming reads ``nbytes``/``entries``.
    """

    nbytes: int
    entries: int
    failed: int = 0

    def plus(self, other: DeleteResult) -> DeleteResult:
        return DeleteResult(
            self.nbytes + other.nbytes,
            self.entries + other.entries,
            self.failed + other.failed,
        )


class CleanupOutcome(enum.Enum):
    """How a queued cleanup ended: only ``CLEAN`` says the trees are gone.

    A bool would be read as "fine" the moment a caller skips it, and a skipped
    step (:data:`ABANDON`) is exactly the case where nothing may be assumed.
    """

    #: Every step ran and none raised — a reusable path is now really deleted.
    CLEAN = "clean"
    #: A step abandoned or raised, so what is left on disk is unknown.
    INCOMPLETE = "incomplete"


class PathState(enum.Enum):
    """Three-valued state of a reusable path, after :func:`reusable_path_lock`."""

    #: No delete in flight: the tree is the previous session's and can be reused.
    REUSABLE = "reusable"
    #: A dead delete was reaped: the caller must create the tree from scratch.
    NOT_REUSABLE = "not-reusable"
    #: A live builder owns the tree, so its contents cannot be established.
    UNKNOWN = "unknown"


class PathStateUnknown(RuntimeError):
    """A reusable path could not be established as whole, so it must not be reused.

    Raised instead of yielding :attr:`PathState.UNKNOWN`, so no caller can read
    "cannot tell" as "go ahead": an abandoned recovery leaves a half-deleted
    tree under a live builder, and creating into it destroys that builder's work.
    """


# Under process temp root so chat symlink cleanup (honors TMPDIR) can delete it.
ROOTCOZ_TEMP_DIRNAME = "rootcoz"

#: One worker, deliberately: deleting in order is what keeps a burst of job
#: completions from stampeding the filesystem. A delete is bounded by nothing the
#: app controls, which is exactly why it is not on the loop. Non-daemon, so the
#: interpreter waits for queued deletes instead of leaking them.
_CLEANUP_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rootcoz-reaper")

#: Reaper futures that have not finished yet. A task cancelled while awaiting the
#: shield in :func:`cleanup_off_loop` is ``done()`` at once while its delete keeps
#: running, so the shutdown asks this set -- never the tasks -- whether reaper work
#: would outlive it and be joined by interpreter exit past the grace period.
_reaper_inflight: set[Future[CleanupOutcome]] = set()


def _submit_cleanup(
    work: Callable[[], CleanupOutcome],
) -> asyncio.Future[CleanupOutcome]:
    """Queue *work* on the reaper and count it in flight until the worker ends."""
    future = _CLEANUP_POOL.submit(work)
    _reaper_inflight.add(future)
    future.add_done_callback(_reaper_inflight.discard)
    return asyncio.wrap_future(future)


def reaper_idle() -> bool:
    """Whether the reaper has no delete queued and none running."""
    return not _reaper_inflight


async def wait_for_reaper(poll: float = 0.05) -> None:
    """Block until the reaper has no delete queued and none running.

    Polled, not awaited on the futures: a wrapped future cancelled by a shutdown
    deadline would propagate into ``concurrent.futures`` and could drop a delete
    that had not started yet.
    """
    while _reaper_inflight:
        await asyncio.sleep(poll)


#: Locks for *reusable* workspaces only (``rootcoz-chat-{job}/{user}`` and the admin chat
#: workspace), where a queued delete can race the next create of the same path.
#: Keyed by ``realpath``; uuid workspaces are unique per use and need nothing.
_path_locks: dict[str, _PathLock] = {}


class _PathLock:
    """One path's lock plus the number of holders and waiters that reference it.

    ``asyncio.Lock.locked()`` is false for a moment after ``release()`` while a
    queued waiter is still waiting to be resumed, so it cannot decide whether an
    entry is disposable: dropping the entry there hands the waiter and the next
    caller two different locks for one path, and a create runs into a delete.
    Reference counting says what the lock cannot — nobody is waiting any more.
    """

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


def rootcoz_temp_base() -> Path:
    """Return ``{tempdir}/rootcoz`` (``tempfile.gettempdir()`` honors ``TMPDIR``)."""
    return Path(tempfile.gettempdir()) / ROOTCOZ_TEMP_DIRNAME


def sanitize_path_part(part: str) -> str:
    """A path component that cannot traverse: ``/``, ``..`` and ``\\`` become ``_``.

    Sanitising, not refusing: the caller decides whether the result is usable
    (it still has to reject an empty or dot-prefixed name), and a repository
    whose name contains a separator becomes one clonable directory instead of
    a directory that fails to clone.
    """
    return part.replace("/", "_").replace("..", "_").replace("\\", "_")


def user_dir_key(username: str) -> str:
    """Collision-free, traversal-safe directory name for a username.

    Canonicalizes with ``strip().lower()`` to match :func:`_normalize_username`
    and hashes with SHA-256 so distinct accounts (e.g. ``alice_1`` and legacy
    ``alice..1``) can never map to the same per-user directory.
    """
    return hashlib.sha256(username.strip().lower().encode("utf-8")).hexdigest()


def delete_marker(path: Path) -> Path:
    """Marker written beside ``path`` while a delete of it is in flight.

    Beside, never inside: the workspace is the AI agent's cwd, so a marker there
    would be a "wipe my session" primitive a prompt-injected agent could plant.
    Outside it, the workspace's own users cannot state it and it stays invisible
    to ``read``/``ls``/``find``/``grep``.
    """
    return path.parent / f".{path.name}.rootcoz-deleting"


#: Suffix of pre-#622 sibling HTTP-tools credential dump files (``.<name>.rootcoz-http-tools.json``).
LEGACY_HTTP_TOOLS_DUMP_SUFFIX = ".rootcoz-http-tools.json"


def _unlink_regular_in_dir(dir_fd: int, name: str) -> bool:
    """Unlink *name* inside *dir_fd* only if it is a regular file (never follows symlinks)."""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.debug(
            "cleanup: could not stat legacy dump %r (%s)", name, type(exc).__name__
        )
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning(
            "cleanup: could not unlink legacy dump %r (error=%s errno=%s)",
            name,
            type(exc).__name__,
            exc.errno,
        )
        return False
    return True


DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def is_private_owned_dir(st_info: os.stat_result, euid: int) -> bool:
    """Return True if *st_info* is a directory owned by *euid* with no group/other perms."""
    return (
        stat.S_ISDIR(st_info.st_mode)
        and st_info.st_uid == euid
        and (st_info.st_mode & 0o077) == 0
    )


def is_rename_safe_parent(st_info: os.stat_result, euid: int) -> bool:
    """Return True if *st_info* prevents other non-root users from renaming our entries."""
    if not stat.S_ISDIR(st_info.st_mode):
        return False
    return (st_info.st_uid == euid and (st_info.st_mode & 0o022) == 0) or (
        bool(st_info.st_mode & stat.S_ISVTX) and st_info.st_uid in (0, euid)
    )


def purge_legacy_http_tools_dumps(directory: Path) -> int:
    """Safely unlink all regular ``.*.rootcoz-http-tools.json`` files directly under *directory*."""
    try:
        dir_fd = os.open(directory, DIR_OPEN_FLAGS)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        logger.debug(
            "cleanup: could not open %s to purge legacy dumps (%s)",
            directory,
            type(exc).__name__,
        )
        return 0
    removed = 0
    try:
        try:
            with os.scandir(dir_fd) as it:
                candidates = [
                    entry.name
                    for entry in it
                    if entry.name.startswith(".")
                    and entry.name.endswith(LEGACY_HTTP_TOOLS_DUMP_SUFFIX)
                ]
        except OSError as exc:
            logger.debug(
                "cleanup: could not scan %s for legacy dumps (%s)",
                directory,
                type(exc).__name__,
            )
            return 0
        for name in candidates:
            if _unlink_regular_in_dir(dir_fd, name):
                removed += 1
    finally:
        os.close(dir_fd)
    if removed:
        logger.info(
            "cleanup: purged %d legacy HTTP tools dump file(s) under %s",
            removed,
            directory,
        )
    return removed


def _human(nbytes: int) -> str:
    return f"{nbytes / 1048576:.1f} MiB"


def _step_name(step: Callable[..., object]) -> str:
    func = getattr(step, "func", step)
    return getattr(func, "__name__", type(func).__name__)


def _frames(exc: BaseException) -> str:
    """The failing call site as ``file:line:name <- ...``, never the message.

    Without it a failure whose errno says nothing (a bug, not a filesystem
    refusal) is undiagnosable. The frames, not ``exc_info``: an ``OSError`` from a
    clone path carries its URL — and the token in that URL's userinfo — in the
    message, and this log is not a place to leak it.
    """
    return " <-".join(
        f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
        for frame in traceback.extract_tb(exc.__traceback__)
    )


def _mark_deleting(path: Path) -> _Abandoned | None:
    """Write the delete marker, or :data:`ABANDON` instead of deleting unmarked.

    Unmarked, a delete that dies mid-tree is indistinguishable from an intact
    workspace, so the next create reuses whatever is left of it. A marker we
    could not write therefore stops the delete: a tree that is still whole is
    safe to reuse, a half-deleted one nobody can recognise is not.

    A path that is not there needs no marker, and must not read as an abandoned
    delete: the marker lives *beside* the tree, in a ``rootcoz-chat-{job}`` parent that a
    per-user workspace never creates, so clearing a chat nobody ever opened raised
    ENOENT and reported an incomplete cleanup with nothing on disk (#424).
    """
    if not os.path.lexists(path):
        return None
    try:
        delete_marker(path).write_text("", encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "cleanup: could not write the delete marker for %s, leaving the tree "
            "whole rather than deleting it unmarked (error=%s at=%s: %s)",
            path,
            type(exc).__name__,
            _frames(exc),
            # The message names the path that was refused, and that path can be a
            # credentialed clone URL before ``_scrub_credentials`` has run.
            mask_url_credentials_in_text(str(exc)),
        )
        return ABANDON
    return None


def _drop_deleting(path: Path) -> None:
    """Drop the marker, but only once the tree is really gone."""
    if path.exists() or path.is_symlink():
        return
    try:
        delete_marker(path).unlink(missing_ok=True)
    except OSError as exc:
        logger.debug(
            "cleanup: could not drop delete marker for %s (%s)",
            path,
            type(exc).__name__,
        )


def _collapse_ancestors(paths: set[str]) -> list[str]:
    """Keep only the deepest of ``paths``, dropping every ancestor above it.

    An ``rmdir`` that failed because something below it survived re-reports the
    failure its descendant already recorded, so both are one path and the deeper
    directory is the cause. Sorting makes a descendant follow every ancestor, so a
    single pass spots a collapse by comparing with the last surviving path: no
    prefix shares more than one ancestor in sorted order.
    """
    kept: list[str] = []
    for p in sorted(paths):
        if kept and p.startswith(kept[-1] + os.sep):
            kept[-1] = p
        else:
            kept.append(p)
    return kept


@dataclass(slots=True)
class _WalkFrame:
    fd: int
    display: str
    children: Iterator[str]
    name_in_parent: str | None
    parent_fd: int | None


def _record_delete_error(
    failures: dict[int, tuple[set[str], str]], path: str, exc: OSError
) -> None:
    code = exc.errno or 0
    if code == errno.ENOENT:
        # Gone between our ``scandir`` and our ``unlink`` — a live agent
        # deleting in its own workspace, or a second delete. Nothing is left
        # to delete, so this is not a path the reaper failed on.
        return
    # The OS reason, not ``exc.strerror``: the raiser may have replaced it.
    reason = os.strerror(code) if code else exc.strerror or type(exc).__name__
    # Recorded as it arrives; ancestors are collapsed once, at report time.
    failures.setdefault(code, (set(), reason))[0].add(path)


def _finalize_delete_result(
    size: int,
    entries: int,
    failures: dict[int, tuple[set[str], str]],
    not_descended: int,
) -> DeleteResult:
    failed = 0
    if failures:
        # Formatted inline, not %-args: the values belong in the line an operator
        # greps, and a template with them as args reads worse.
        parts: list[str] = []
        for code, (paths, reason) in sorted(failures.items()):
            # Only ENOTEMPTY nests: an ancestor above a surviving entry repeats it.
            kept = (
                _collapse_ancestors(paths) if code == errno.ENOTEMPTY else list(paths)
            )
            failed += len(kept)
            parts.append(f"errno={code} {reason}: {len(kept)} e.g. {kept[0]}")
        detail = ", ".join(parts)
        # A directory we could not open reads as one path otherwise, hiding the
        # thousands of entries behind it: name that gap separately.
        skipped = (
            f"; {not_descended} "
            f"director{'y' if not_descended == 1 else 'ies'} not descended"
            if not_descended
            else ""
        )
        logger.warning(f"cleanup: {failed} paths not deleted ({detail}){skipped}")
    return DeleteResult(size, entries, failed)


def _walk_clear_dir_fd(
    dir_fd: int,
    display: str,
    skip_names: frozenset[str],
    failures: dict[int, tuple[set[str], str]],
    *,
    max_depth: int | None = None,
) -> tuple[int, int, int, bool]:
    """Iteratively remove entries inside *dir_fd* without closing *dir_fd*.

    Returns ``(size, entries, not_descended, top_scanned)``. *skip_names* is
    applied at the top-level *dir_fd* only, never inside subdirectories.
    When *max_depth* is ``None``, traversal walks as deep as available file
    descriptors allow (actual ``EMFILE``/``ENFILE`` errors are recorded via
    the ``OSError`` path); callers such as backup staging can pass an explicit
    *max_depth* cap.
    """
    try:
        # Rewind caller-supplied dir_fd: on Linux overlayfs, reusing a previously
        # scanned directory fd without lseek(0) serves a stale readdir cache.
        with contextlib.suppress(OSError):
            os.lseek(dir_fd, 0, os.SEEK_SET)
        with os.scandir(dir_fd) as it:
            top_children = [entry.name for entry in it if entry.name not in skip_names]
    except OSError as exc:
        _record_delete_error(failures, display, exc)
        return (0, 0, 1, False)

    size = 0
    entries = 0
    not_descended = 0
    stack: list[_WalkFrame] = [
        _WalkFrame(
            fd=dir_fd,
            display=display,
            children=iter(top_children),
            name_in_parent=None,
            parent_fd=None,
        )
    ]
    try:
        while stack:
            frame = stack[-1]
            child = next(frame.children, None)
            if child is None:
                stack.pop()
                if frame.parent_fd is not None and frame.name_in_parent is not None:
                    with contextlib.suppress(OSError):
                        os.close(frame.fd)
                    try:
                        os.rmdir(frame.name_in_parent, dir_fd=frame.parent_fd)
                    except OSError as exc:
                        _record_delete_error(failures, frame.display, exc)
                    else:
                        entries += 1
                continue

            child_display = os.path.join(frame.display, child)
            try:
                st = os.stat(child, dir_fd=frame.fd, follow_symlinks=False)
            except OSError as exc:
                _record_delete_error(failures, child_display, exc)
                continue

            if not stat.S_ISDIR(st.st_mode):
                try:
                    os.unlink(child, dir_fd=frame.fd)
                except OSError as exc:
                    _record_delete_error(failures, child_display, exc)
                    continue
                size += st.st_size
                entries += 1
                continue

            if max_depth is not None and len(stack) >= max_depth:
                _record_delete_error(
                    failures,
                    child_display,
                    OSError(errno.EMFILE, "directory walk FD depth limit exceeded"),
                )
                not_descended += 1
                continue

            try:
                sub_fd = os.open(child, DIR_OPEN_FLAGS, dir_fd=frame.fd)
            except OSError as exc:
                _record_delete_error(failures, child_display, exc)
                not_descended += 1
                continue

            try:
                with os.scandir(sub_fd) as it:
                    sub_children = [entry.name for entry in it]
            except OSError as exc:
                with contextlib.suppress(OSError):
                    os.close(sub_fd)
                _record_delete_error(failures, child_display, exc)
                not_descended += 1
                continue
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(sub_fd)
                raise

            stack.append(
                _WalkFrame(
                    fd=sub_fd,
                    display=child_display,
                    children=iter(sub_children),
                    name_in_parent=child,
                    parent_fd=frame.fd,
                )
            )
    finally:
        for leftover in stack:
            if leftover.parent_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(leftover.fd)
    return (size, entries, not_descended, True)


def clear_dir_fd(
    dir_fd: int,
    label: Path,
    *,
    skip_names: Collection[str] = (),
    max_depth: int | None = None,
) -> DeleteResult:
    """Iteratively remove entries inside an already-open *dir_fd* without following symlinks.

    Caller retains ownership of *dir_fd* (it is not closed). Entries whose names
    appear in *skip_names* are skipped at the top level of *dir_fd* only. When
    *max_depth* is ``None``, traversal walks as deep as available file
    descriptors allow (actual ``EMFILE``/``ENFILE`` errors are recorded via
    the ``OSError`` path); callers such as backup staging can pass an explicit
    *max_depth* cap.
    Uses the same failure-aggregation and warning semantics as :func:`delete_tree`.
    """
    failures: dict[int, tuple[set[str], str]] = {}
    size, entries, not_descended, _ = _walk_clear_dir_fd(
        dir_fd,
        os.fspath(label),
        frozenset(skip_names),
        failures,
        max_depth=max_depth,
    )
    return _finalize_delete_result(size, entries, failures, not_descended)


def delete_tree(path: Path) -> DeleteResult:
    """Delete ``path`` in one post-order walk; return what went and what did not.

    Symlinks are unlinked, never descended into — a symlinked root included, so a
    planted link cannot turn a workspace delete into its target's delete. Every
    directory is opened ``O_NOFOLLOW`` and its children are unlinked **relative to
    that descriptor**, so replacing a directory with a symlink mid-walk cannot
    redirect the deletes outside the tree. An unreadable entry is counted and
    skipped; the rest of the tree is still deleted, where ``shutil.rmtree`` aborts
    at the first error and silently leaks everything after it. Only what was really
    removed is counted, so a failed entry is never reported as reclaimed.

    Failures are aggregated into **one** warning per walk, carrying every errno with
    its count of *distinct paths* and one example path — not one count per failed
    operation: every ancestor ``rmdir`` above a stuck file re-reports the same
    surviving subtree as ``ENOTEMPTY``, so counting operations turned one unlinkable
    file at depth 4 into "5 entries". That collapse is one sorted pass at report
    time (:func:`_collapse_ancestors`), not a scan of the growing set per insert:
    the walk runs on the single reaper worker, so an O(n²) summary over thousands
    of siblings would slow every cleanup queued behind it (#424). A directory that
    could not be opened hides an unknown number of entries, so it is reported as not
    descended alongside the count. One line per errno was what #402 started as, and
    it was not enough: the dedup filter then keyed on ``(module, level, msg)`` — the
    *format string* — so every errno after the first was dropped from one walk and
    only surfaced as ``repeated N times`` on the next record. The key is the
    rendered text now, so that is history; one line per tree stays because that is
    what a caller of a reaper wants to read.

    Failures are *reported*, never raised: a partial delete still returns, so the
    return value is the only thing that can tell a caller the tree is gone —
    ``failed > 0`` means at least one path survived (EPERM, ENOTEMPTY, EBUSY, or an
    entry that vanished and reappeared). Raising instead would abort the reaper's
    remaining steps for a tree a later reclaim can finish.

    No second pass and no ``statvfs``: the size is accumulated by the walk itself,
    so it is attributable to this tree even on a shared volume.
    """
    top = os.fspath(path)
    if not os.path.lexists(top):
        return DeleteResult(0, 0)
    failures: dict[int, tuple[set[str], str]] = {}
    try:
        st = os.stat(top, follow_symlinks=False)
    except OSError as exc:
        _record_delete_error(failures, top, exc)
        return _finalize_delete_result(0, 0, failures, 0)
    if not stat.S_ISDIR(st.st_mode):
        try:
            os.unlink(top)
        except OSError as exc:
            _record_delete_error(failures, top, exc)
            return _finalize_delete_result(0, 0, failures, 0)
        return DeleteResult(st.st_size, 1, 0)
    try:
        fd = os.open(top, DIR_OPEN_FLAGS)
    except OSError as exc:
        _record_delete_error(failures, top, exc)
        return _finalize_delete_result(0, 0, failures, 1)
    try:
        size, entries, not_descended, top_scanned = _walk_clear_dir_fd(
            fd, top, frozenset(), failures
        )
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    if top_scanned:
        try:
            os.rmdir(top)
        except OSError as exc:
            _record_delete_error(failures, top, exc)
        else:
            entries += 1
    return _finalize_delete_result(size, entries, failures, not_descended)


def _workspace_lock_path(workspace: Path) -> Path:
    """Stable lock outside removable workspaces, including nested chat workspaces."""
    key = hashlib.sha256(str(workspace.absolute()).encode()).hexdigest()
    return Path(tempfile.gettempdir()) / f"rootcoz-locks-{os.getuid()}" / f"{key}.lock"


def _check_lock_file(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        raise OSError("unsafe workspace lock file")


def _flock_until(fd: int, deadline: float | None, *, shared: bool = False) -> None:
    import fcntl

    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    if deadline is None:
        fcntl.flock(fd, mode)
        return
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("workspace lock deadline") from None
            time.sleep(min(0.01, remaining))


def _reap_single_workspace_lock(candidate: Path) -> None:
    """Unlink one idle lock file under the exclusive directory gate."""
    import fcntl

    try:
        fd = os.open(candidate, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        _check_lock_file(fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        on_disk = candidate.stat(follow_symlinks=False)
        opened = os.fstat(fd)
        if (on_disk.st_dev, on_disk.st_ino) == (opened.st_dev, opened.st_ino):
            candidate.unlink()
    except OSError:
        return
    finally:
        os.close(fd)


def _reap_workspace_locks(directory: Path) -> None:
    """Called under the stable exclusive directory gate; never unlink a held inode."""
    for candidate in directory.glob("[0-9a-f]" * 64 + ".lock"):
        _reap_single_workspace_lock(candidate)


# Process-local fallback locks for platforms without :mod:`fcntl` (Windows).
_fallback_locks_guard = threading.Lock()
_fallback_locks: dict[str, threading.Lock] = {}


def _fallback_workspace_lock(workspace: Path) -> threading.Lock:
    key = str(workspace.resolve())
    with _fallback_locks_guard:
        lock = _fallback_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _fallback_locks[key] = lock
        return lock


@contextmanager
def workspace_lock(workspace: Path, *, deadline: float | None = None) -> Iterator[None]:
    """Serialize graph builds, queries, and cleanup per workspace across threads/processes.

    POSIX platforms use an flock'd lock file; without :mod:`fcntl` (Windows),
    falls back to process-local serialization keyed by workspace.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX platforms only
        lock = _fallback_workspace_lock(workspace)
        acquired = (
            lock.acquire(timeout=max(0, deadline - time.monotonic()))
            if deadline is not None
            else lock.acquire()
        )
        if not acquired:
            raise TimeoutError("workspace lock deadline")
        try:
            yield
        finally:
            lock.release()
        return
    path = _workspace_lock_path(workspace)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    info = path.parent.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise OSError("unsafe workspace lock directory")
    # Readers hold the stable gate while opening/waiting for a workspace inode.
    # A reaper cannot unlink an inode that a waiter has already opened.
    gate_path = path.parent / ".directory.lock"
    gate_fd = os.open(gate_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(gate_fd, "a+") as gate:
        _check_lock_file(gate.fileno())
        _flock_until(gate.fileno(), deadline, shared=True)
        acquired = False
        try:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a+") as fh:
                _check_lock_file(fh.fileno())
                _flock_until(fh.fileno(), deadline)
                acquired = True
                fcntl.flock(gate.fileno(), fcntl.LOCK_UN)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fcntl.flock(gate.fileno(), fcntl.LOCK_UN)
            if acquired:
                # ponytail: skip cleanup when the global gate is busy; retry on
                # the next release rather than delay callers (including queries).
                try:
                    fcntl.flock(gate.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    try:
                        if deadline is None:
                            _reap_workspace_locks(path.parent)
                        else:
                            _reap_single_workspace_lock(path)
                    except OSError:
                        logger.warning("Workspace lock reaping failed", exc_info=True)
                    finally:
                        fcntl.flock(gate.fileno(), fcntl.LOCK_UN)


def reap_reusable_path(what: str, path: Path) -> DeleteResult | _Abandoned:
    """``delete_tree`` for a path whose earlier delete abandoned, under its lock.

    Recovery used to run the whole-tree delete with no lock at all — i.e. under the
    very builder whose flock is why the first delete abandoned. Bounded exactly
    like ``reap_graph``: on timeout :data:`ABANDON` leaves the tree *and* its
    marker for the next create's recovery, because the builder still owns them.
    """
    # Local import: ``graft`` imports this module at import time.
    from rootcoz.engine.graft import graph_lock_seconds

    lock_seconds = graph_lock_seconds()
    try:
        with workspace_lock(path.resolve(), deadline=time.monotonic() + lock_seconds):
            return delete_tree(path)
    except TimeoutError:
        logger.warning(
            "cleanup: %s still owned by a live builder after %ss; leaving the "
            "interrupted delete's tree and marker for the next create to recover",
            what,
            lock_seconds,
        )
        return ABANDON


def _run_cleanup(
    what: str,
    *steps: Callable[[], object],
    always: tuple[Callable[[], object], ...] = (),
) -> CleanupOutcome:
    """Run ``steps`` in the caller's order, one failure not losing the rest.

    A step returning :data:`ABANDON` stops the remaining ``steps`` — the tree
    belongs to a live builder, so deleting it here would race that builder. The
    ``always`` steps still run: dropping a marker is safe only when the tree is
    really gone, and ``_drop_deleting`` checks exactly that.

    The returned :class:`CleanupOutcome` is what a caller that decides about
    reuse has to read: ``INCOMPLETE`` means the delete did not establish that the
    tree is gone, so it must never be treated as reusable. A step that returns a
    delete result with paths it could not remove is that case too — it logged
    them and returned, so nothing raised.
    """
    clean = True

    def run(step: Callable[[], object]) -> object:
        nonlocal clean
        name = _step_name(step)
        started = time.monotonic()
        try:
            result = step()
        except Exception as exc:  # noqa: BLE001 - a delete failure must not lose later steps
            clean = False
            elapsed = int((time.monotonic() - started) * 1000)
            # Type, errno and the failing call site only: the message can carry
            # a repo URL before ``_scrub_credentials`` has run, and this log is
            # not a place to leak it. Formatted inline: the step name is data, so
            # it belongs in the line a failing step is read from.
            logger.warning(
                f"cleanup_failed what={what} step={name} "
                f"error={type(exc).__name__} errno={getattr(exc, 'errno', None)} "
                f"ms={elapsed} at={_frames(exc)}"
            )
            return None
        elapsed = int((time.monotonic() - started) * 1000)
        if result is ABANDON:
            return result
        if isinstance(result, tuple) and len(result) >= 2:
            nbytes, entries = result[0], result[1]
            failed = getattr(result, "failed", 0)
            if failed:
                # The step reported paths it could not delete, so it did not
                # establish that the tree is gone: this is not a clean delete.
                clean = False
            # Formatted inline for the same reason: the step's own figures belong
            # in its line, not behind one shared template for every step.
            logger.log(
                logging.INFO if nbytes else logging.DEBUG,
                f"cleanup what={what} step={name} reclaimed={nbytes} "
                f"({_human(nbytes)}) entries={entries} ms={elapsed}"
                + (f" failed={failed}" if failed else ""),
            )
        else:
            logger.debug(f"cleanup what={what} step={name} ms={elapsed}")
        return result

    for step in steps:
        if run(step) is ABANDON:
            clean = False
            logger.warning(
                f"cleanup_abandoned what={what} step={_step_name(step)}: leaving "
                "the rest of this submission's steps to a later reclaim"
            )
            break
    for step in always:
        run(step)
    return CleanupOutcome.CLEAN if clean else CleanupOutcome.INCOMPLETE


async def cleanup_off_loop(
    what: str,
    *steps: Callable[[], object],
    always: tuple[Callable[[], object], ...] = (),
) -> CleanupOutcome:
    """Delete workspace artefacts off the loop; order preserved, survives cancellation.

    ``always`` steps run even when a ``steps`` entry returns :data:`ABANDON`: they
    delete a *different* tree from the one a live builder owns (a downloaded
    artifact extract, say), so an abandoned graph delete must not leak them.

    ``asyncio.shield`` is deliberate: both analysis ``finally`` blocks also run on
    the cancellation path, where a plain ``await`` would skip the delete entirely
    and leak the workspace.

    Post-cancel ordering bites: after a cancellation the caller's *later* awaits
    are cancelled too, so anything non-filesystem in that ``finally`` (a DB call,
    say) needs its own ``asyncio.shield(asyncio.create_task(...))``.

    ``what`` is a server-generated id (job id), never a user-supplied name, so a
    crafted job name cannot forge a log line.

    Returns :class:`CleanupOutcome`; a caller deciding whether a reusable path may
    be used must read it (:func:`reusable_path_lock` does).
    """
    return await asyncio.shield(
        _submit_cleanup(partial(_run_cleanup, what, *steps, always=always))
    )


def _lock_for(path: Path) -> tuple[str, _PathLock]:
    """Return ``(key, entry)`` for ``path``, counting the caller as a user."""
    key = os.path.realpath(path)
    entry = _path_locks.get(key)
    if entry is None:
        entry = _path_locks[key] = _PathLock()
    entry.users += 1
    return (key, entry)


def _drop_lock(key: str, entry: _PathLock) -> None:
    """Drop the caller's reference; the entry goes when no holder or waiter is left."""
    entry.users -= 1
    if entry.users == 0 and _path_locks.get(key) is entry:
        del _path_locks[key]


async def cleanup_path_off_loop(
    what: str, path: Path, *steps: Callable[[], object]
) -> CleanupOutcome:
    """Delete the reusable ``path``: marker, ``steps``, whole tree — one reaper job.

    The marker outside the tree is what tells a later creator that a delete died
    mid-tree, instead of "wipe before create" which would destroy a live session;
    it is written *here*, so every reusable-path delete is marker-aware by
    construction and no call site can queue a delete that a later create would
    happily reuse half of. It is dropped only once the tree is really gone.

    The lock is taken **on the loop** before submitting and released from the
    future's done callback: an ``asyncio.Lock`` cannot be acquired in the reaper
    thread, and a ``threading.Lock`` taken there while the creator waits on the
    loop would reintroduce the very stall this module exists to avoid.
    """
    key, entry = _lock_for(path)
    try:
        await entry.lock.acquire()
    except BaseException:
        # Cancelled while queued behind a holder: we never held the lock, and
        # ``users`` was already incremented for us, so the entry would stay in
        # ``_path_locks`` for the process's lifetime.
        _drop_lock(key, entry)
        raise
    cleanup_steps: tuple[Callable[[], object], ...] = (
        partial(_mark_deleting, path),
        *steps,
        partial(delete_tree, path),
    )
    try:
        future = _submit_cleanup(
            partial(
                _run_cleanup,
                what,
                *cleanup_steps,
                always=(partial(_drop_deleting, path),),
            )
        )
    except BaseException:
        entry.lock.release()
        _drop_lock(key, entry)
        raise
    # Unlock before dropping the reference: a released lock with a queued waiter
    # is still in use, and the waiter's own reference is what keeps the entry.
    future.add_done_callback(lambda _f: _release_path_lock(key, entry))
    return await asyncio.shield(future)


def _release_path_lock(key: str, entry: _PathLock) -> None:
    if entry.lock.locked():
        entry.lock.release()
    _drop_lock(key, entry)


async def _reuse_state(what: str, path: Path) -> PathState:
    """Reap a dead delete of ``path``; ``UNKNOWN`` when the delete did not finish.

    Recovery is a reaper step too: :func:`reap_reusable_path` waits, bounded, for
    the builder's install lock and abandons — tree and marker untouched — when
    that builder is still running, and a marker we could not write stops the
    delete the same way. Both leave a tree whose contents nobody can vouch for,
    and so does a delete that could not remove every path: it reports ``INCOMPLETE``
    through :func:`delete_tree`'s ``failed`` count.
    """
    if not delete_marker(path).exists():
        return PathState.REUSABLE
    logger.info("cleanup: re-creating %s after an interrupted delete", what)
    # Local import: ``graft`` imports this module at import time.
    from rootcoz.engine.graft import reap_graph

    outcome = await cleanup_off_loop(
        what,
        # The graph root is a *sibling* of the workspace, so a workspace-only
        # recovery would leak the graph tree the abandoned delete never reached.
        partial(reap_graph, what, path),
        partial(reap_reusable_path, what, path),
        partial(_drop_deleting, path),
    )
    return (
        PathState.UNKNOWN
        if outcome is CleanupOutcome.INCOMPLETE
        else PathState.NOT_REUSABLE
    )


@asynccontextmanager
async def reusable_path_lock(what: str, path: Path) -> AsyncIterator[PathState]:
    """Hold ``path``'s lock for a create/reuse decision, re-creating after a dead delete.

    Only the marker decides re-creation: an intact workspace is reused untouched
    (:attr:`PathState.REUSABLE`), because chat workspaces deliberately persist
    sessions and clones across messages for as long as their job exists. A marked
    one is deleted first, so the caller creates it from scratch
    (:attr:`PathState.NOT_REUSABLE`). Reuse does not outlive the job: the startup
    reclaim deletes an intact chat workspace whose ``results`` row is gone.

    Raises :class:`PathStateUnknown` instead of yielding when the delete could not
    establish the tree is gone — a live builder still owns it, or the delete left
    paths behind — because creating
    into a half-deleted tree under a builder is worse than refusing the request.
    """
    key, entry = _lock_for(path)
    try:
        async with entry.lock:
            state = await _reuse_state(what, path)
            if state is PathState.UNKNOWN:
                raise PathStateUnknown(
                    f"{what}: {path.name} could not be established as whole (a live "
                    "builder, or a delete that left paths behind); refusing to "
                    "reuse a tree whose contents cannot be established"
                )
            yield state
    finally:
        _drop_lock(key, entry)
