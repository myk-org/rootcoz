"""Consistent, gzip-compressed SQLite database backup creation and single-flight guard."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import secrets
import sqlite3
import stat
import threading
import time
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, NoReturn

from rootcoz import get_child_logger
from rootcoz.temp_paths import (
    DIR_OPEN_FLAGS,
    DeleteResult,
    clear_dir_fd,
    rootcoz_temp_base,
)
from rootcoz.temp_paths import (
    is_private_owned_dir as _is_private_owned_dir,
)
from rootcoz.temp_paths import (
    is_rename_safe_parent as _is_rename_safe_parent,
)
from rootcoz.utils import (
    default_backup_filename as default_backup_filename,  # noqa: PLC0414
)

logger = get_child_logger(__name__)

_COMPRESS_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_GZIP_COMPRESS_LEVEL = 6
_GZIP_WBITS = 16 + zlib.MAX_WBITS  # RFC 1952 gzip header/trailer without mtime/filename
_MIN_FREE_HEADROOM_BYTES = 16 * 1024 * 1024  # 16 MiB safety floor
_BACKUP_PAGES_PER_STEP = 1000
_BACKUP_SLEEP_SECONDS = 0.05
_QUICK_CHECK_PROGRESS_STEPS = 10_000
_SQLITE_CONNECT_TIMEOUT_SECONDS = 60.0
_SQLITE_SETUP_BUSY_TIMEOUT_SECONDS = 0.25
_SQLITE_SETUP_RETRY_SLEEP_SECONDS = 0.05
_STAGING_PARENT_PREFIX = ".db-backup-staging"
_STAGING_LOCK_FILENAME = ".rootcoz-db-backup-staging.lock"
_STAGING_LOCK_INIT_FILENAME = ".rootcoz-db-backup-staging.lock.init"
_STAGING_CLEANUP_MAX_FD_DEPTH = 128
_LOCK_OPEN_FLAGS = (
    os.O_RDWR
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FALLBACK_STAGING_ERRNOS = frozenset(
    {
        errno.ENOSPC,
        errno.EDQUOT,
        errno.EROFS,
        errno.EACCES,
        errno.EPERM,
    }
)

_backup_lock = threading.Lock()


class BackupCancelledError(RuntimeError):
    """Raised when an in-progress database backup is cancelled."""


class BackupStorageError(OSError):
    """Raised when no writable staging directory has enough free disk space."""


class BackupStagingError(RuntimeError):
    """Raised when backup staging cannot be safely prepared or verified."""


class _FatalBackupStagingError(BackupStagingError):
    """Non-recoverable staging tampering error that must abort without fallback."""


class BackupIntegrityError(RuntimeError):
    """Raised when ``PRAGMA quick_check`` fails on the snapshot database."""


class BackupSourceMissingError(FileNotFoundError):
    """Raised when the source SQLite database file does not exist."""


@dataclass(frozen=True, slots=True)
class DatabaseBackupArtifact:
    """Staged, compressed database backup ready for streaming."""

    work_dir: Path
    archive_path: Path
    filename: str
    uncompressed_bytes: int
    compressed_bytes: int
    sha256: str
    duration_seconds: float
    _release_lock: Callable[[], None] | None = field(
        default=None, repr=False, compare=False
    )
    _dir_id: tuple[int, int] | None = field(default=None, repr=False, compare=False)
    _take_archive_fd: Callable[[], int | None] | None = field(
        default=None, repr=False, compare=False
    )
    _take_dir_fd: Callable[[], int | None] | None = field(
        default=None, repr=False, compare=False
    )

    def open_archive_stream(self) -> BinaryIO:
        """Return a binary read stream for the staged archive.

        Uses the pinned file descriptor captured at creation time when available,
        preventing pathname reopening against a swapped staging directory. When
        backed by a pinned file descriptor, it is single-use and subsequent
        calls (or calls after ``cleanup()``) raise ``ValueError``.
        """
        if self._take_archive_fd is None:
            return self.archive_path.open("rb")
        fd = self._take_archive_fd()
        if fd is None:
            raise ValueError("Backup archive stream has already been opened or closed")
        try:
            return os.fdopen(fd, "rb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise

    def cleanup(self) -> None:
        """Idempotently remove the staging directory and its contents."""
        if self._take_archive_fd is not None:
            fd = self._take_archive_fd()
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        dir_fd = self._take_dir_fd() if self._take_dir_fd is not None else None
        if self._take_dir_fd is not None and dir_fd is None:
            return
        _cleanup_staging_dir(
            self.work_dir,
            self._release_lock,
            expected_dir_id=self._dir_id,
            dir_fd=dir_fd,
        )


def try_acquire_backup_slot() -> bool:
    """Claim the single-flight backup slot without blocking.

    Returns ``True`` if acquired, ``False`` if another backup is already active.
    """
    return _backup_lock.acquire(blocking=False)


def release_backup_slot() -> None:
    """Release the single-flight backup slot."""
    with contextlib.suppress(RuntimeError):
        _backup_lock.release()


def _flock_ex_nb(fd: int) -> None:
    """Acquire a non-blocking exclusive advisory file lock on *fd*.

    ``fcntl`` is imported lazily so ``db_backup.py`` stays importable on
    non-POSIX/Windows platforms that lack ``fcntl``.
    """
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _required_free_bytes(source_bytes: int) -> int:
    """Minimum free space needed to hold the snapshot and compressed archive."""
    if source_bytes <= 0:
        return _MIN_FREE_HEADROOM_BYTES
    return max(
        int(source_bytes * 2.1),
        source_bytes * 2 + _MIN_FREE_HEADROOM_BYTES,
    )


def _source_footprint_and_id(db_path: Path) -> tuple[int, tuple[int, int]]:
    """Return total on-disk footprint (main DB + active WAL) and ``(st_dev, st_ino)``."""
    resolved = db_path.resolve()
    st = resolved.stat()
    total = st.st_size
    wal_path = Path(f"{resolved}-wal")
    with contextlib.suppress(OSError):
        if wal_path.is_file():
            total += wal_path.stat().st_size
    return (total, (st.st_dev, st.st_ino))


def _is_disk_full_error(exc: BaseException) -> bool:
    """Return True if *exc* signals out-of-space or disk-quota exhaustion."""
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        err_code = getattr(exc, "sqlite_errorcode", None)
        if (
            err_code is not None and (err_code & 0xFF) == sqlite3.SQLITE_FULL
        ) or "database or disk is full" in str(exc).lower():
            return True
    return False


def _is_sqlite_lock_error(exc: sqlite3.OperationalError) -> bool:
    """Return True if *exc* indicates a transient SQLite busy or locked error."""
    err_code = getattr(exc, "sqlite_errorcode", None)
    if err_code is not None and (err_code & 0xFF) in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    ):
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _work_root_rejection_reason(
    st_info: os.stat_result,
    *,
    uid: int,
    require_private: bool,
    require_owner: bool,
) -> str | None:
    """Return why a candidate staging root is unsafe, or ``None`` if acceptable."""
    if stat.S_ISLNK(st_info.st_mode):
        return "symlink"
    if not stat.S_ISDIR(st_info.st_mode):
        return "not a directory"
    if (st_info.st_mode & 0o002) and not (st_info.st_mode & stat.S_ISVTX):
        return "world-writable without sticky bit"
    if (
        require_private
        and (st_info.st_mode & 0o020)
        and not (st_info.st_mode & stat.S_ISVTX)
    ):
        return "group-writable without sticky bit"
    if (require_private or require_owner) and st_info.st_uid != uid:
        return f"uid {st_info.st_uid} != {uid}"
    return None


def _select_work_root[T](
    db_path: Path,
    *,
    temp_root: Path | None,
    required_bytes: int,
    accept: Callable[[Path], T],
) -> T:
    """Select the first safe, writable work root with enough space accepted by *accept*.

    *accept* may raise ``BackupStorageError`` or ``BackupStagingError`` to reject a
    candidate and fall through to the next root, or ``_FatalBackupStagingError`` to
    abort immediately as ``BackupStagingError`` without trying further roots.
    """
    primary = temp_root if temp_root is not None else rootcoz_temp_base()
    candidates = [(primary, True), (db_path.parent, False)]

    seen: set[Path] = set()
    best_insufficient_free = -1
    staging_attempted = False
    rejections: list[str] = []
    disk_full_exc: OSError | None = None
    storage_exc: BackupStorageError | None = None
    rdonly_flag = getattr(os, "ST_RDONLY", 0)
    uid = os.getuid()
    has_proc_fd = Path("/proc/self/fd").is_dir()

    def _skip(cand: Path, reason: str) -> None:
        logger.debug("Skipping backup work root %s: %s", cand, reason)
        rejections.append(f"{cand}: {reason}")

    for candidate, is_primary in candidates:
        try:
            try:
                lstat_res = os.lstat(candidate)
            except FileNotFoundError:
                if not is_primary:
                    _skip(candidate, "directory does not exist")
                    continue
                candidate.mkdir(parents=True, mode=0o700, exist_ok=True)
                lstat_res = os.lstat(candidate)
        except OSError as exc:
            if _is_disk_full_error(exc) and disk_full_exc is None:
                disk_full_exc = exc
            _skip(candidate, str(exc))
            continue

        rejection = _work_root_rejection_reason(
            lstat_res,
            uid=uid,
            require_private=not has_proc_fd,
            require_owner=is_primary,
        )
        if rejection is not None:
            _skip(candidate, rejection)
            continue

        try:
            resolved = candidate.resolve()
        except OSError as exc:
            _skip(candidate, str(exc))
            continue
        if resolved in seen:
            continue
        seen.add(resolved)

        if not os.access(candidate, os.W_OK | os.X_OK):
            _skip(candidate, "not writable")
            continue
        try:
            vfs = os.statvfs(candidate)
        except OSError as exc:
            _skip(candidate, f"statvfs failed: {exc}")
            continue
        if rdonly_flag and (vfs.f_flag & rdonly_flag):
            _skip(candidate, "read-only filesystem")
            continue

        free_bytes = vfs.f_bavail * vfs.f_frsize
        if free_bytes < required_bytes:
            best_insufficient_free = max(best_insufficient_free, free_bytes)
            _skip(
                candidate,
                f"insufficient free space ({free_bytes} < {required_bytes} bytes)",
            )
            continue

        staging_attempted = True
        try:
            return accept(candidate)
        except _FatalBackupStagingError as exc:
            raise BackupStagingError(str(exc)) from exc
        except BackupStorageError as exc:
            if storage_exc is None:
                storage_exc = exc
            _skip(candidate, str(exc))
        except BackupStagingError as exc:
            _skip(candidate, str(exc))

    detail = f" ({'; '.join(rejections)})" if rejections else ""
    if storage_exc is not None:
        raise storage_exc
    if best_insufficient_free >= 0 and not staging_attempted:
        raise BackupStorageError(
            f"Insufficient free disk space for database backup "
            f"(required {required_bytes} bytes, available {best_insufficient_free} bytes)"
            f"{detail}"
        )
    if disk_full_exc is not None and not staging_attempted:
        raise BackupStorageError(
            f"Disk space exhausted preparing backup staging directory: {disk_full_exc}"
        ) from disk_full_exc
    raise BackupStagingError(
        f"No safe writable staging directory available for database backup{detail}"
    )


def _unlink_sqlite_files(filename: str, *, dir_fd: int) -> None:
    """Remove the intermediate snapshot and any SQLite sidecar files."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(f"{filename}{suffix}", dir_fd=dir_fd)


def _make_fd_taker(fd: int) -> Callable[[], int | None]:
    """Return a thread-safe single-claim callback that yields *fd* at most once."""
    pending: int | None = fd
    fd_lock = threading.Lock()

    def _take() -> int | None:
        nonlocal pending
        with fd_lock:
            claimed = pending
            pending = None
            return claimed

    return _take


def _make_fd_closer(fd: int) -> Callable[[], None]:
    """Return an idempotent, thread-safe callback that closes *fd* once."""
    take = _make_fd_taker(fd)

    def _close() -> None:
        claimed = take()
        if claimed is not None:
            with contextlib.suppress(OSError):
                os.close(claimed)

    return _close


def _matches_dir_identity(
    st_info: os.stat_result, expected_id: tuple[int, int]
) -> bool:
    """Return True if *st_info* matches the expected directory identity."""
    return (
        stat.S_ISDIR(st_info.st_mode)
        and (st_info.st_dev, st_info.st_ino) == expected_id
    )


def _staging_parent_name(euid: int) -> str:
    """Return the per-UID private staging container directory name."""
    return f"{_STAGING_PARENT_PREFIX}-{euid}"


def _raise_staging_oserror(
    exc: OSError, action: str, *, fallback_only: bool = False
) -> NoReturn:
    """Re-raise a staging OSError as BackupStorageError (disk full) or BackupStagingError.

    When *fallback_only* is ``True``, errnos outside ``_FALLBACK_STAGING_ERRNOS``
    are re-raised unchanged instead of wrapped for work-root fallback.
    """
    if fallback_only and exc.errno not in _FALLBACK_STAGING_ERRNOS:
        raise exc
    if _is_disk_full_error(exc):
        raise BackupStorageError(f"Disk space exhausted {action}: {exc}") from exc
    raise BackupStagingError(f"Failed {action}: {exc}") from exc


def _open_trusted_staging_parent(base_dir: Path, *, euid: int) -> tuple[int, Path]:
    """Open a rename-safe staging parent directory FD under *base_dir*.

    Uses *base_dir* directly when it is already owner-only writable or a
    root/service-owned sticky directory; otherwise creates and verifies a
    private ``0o700`` per-UID container subdirectory inside *base_dir*.
    """
    try:
        base_fd = os.open(base_dir, DIR_OPEN_FLAGS)
    except OSError as exc:
        _raise_staging_oserror(exc, f"opening backup staging root {base_dir}")
    sub_fd: int | None = None
    try:
        try:
            base_st = os.fstat(base_fd)
        except OSError as exc:
            _raise_staging_oserror(exc, f"inspecting backup staging root {base_dir}")
        if _is_rename_safe_parent(base_st, euid):
            fd = base_fd
            base_fd = -1
            return (fd, base_dir)

        subdir_name = _staging_parent_name(euid)
        container_path = base_dir / subdir_name
        created = False
        try:
            os.mkdir(subdir_name, 0o700, dir_fd=base_fd)
            created = True
        except FileExistsError:
            pass
        except OSError as exc:
            _raise_staging_oserror(
                exc, f"creating backup staging container {container_path}"
            )

        try:
            sub_fd = os.open(subdir_name, DIR_OPEN_FLAGS, dir_fd=base_fd)
        except OSError as exc:
            _raise_staging_oserror(
                exc, f"opening backup staging container {container_path}"
            )
        try:
            sub_st = os.fstat(sub_fd)
        except OSError as exc:
            _raise_staging_oserror(
                exc, f"securing backup staging container {container_path}"
            )
        if not _is_private_owned_dir(sub_st, euid):
            if created:
                raise _FatalBackupStagingError(
                    f"Staging container {container_path} failed privacy/owner check"
                )
            raise BackupStagingError(
                f"Staging container {container_path} failed privacy/owner check"
            )
        if created:
            try:
                os.fchmod(sub_fd, 0o700)
                sub_st = os.fstat(sub_fd)
            except OSError as exc:
                _raise_staging_oserror(
                    exc, f"securing backup staging container {container_path}"
                )
        if not (
            _is_private_owned_dir(sub_st, euid) and (sub_st.st_mode & 0o700) == 0o700
        ):
            raise BackupStagingError(
                f"Staging container {container_path} failed privacy/owner check"
            )
        fd = sub_fd
        sub_fd = None
        return (fd, container_path)
    finally:
        if sub_fd is not None:
            with contextlib.suppress(OSError):
                os.close(sub_fd)
        if base_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(base_fd)


def _create_staging_work_dir(
    base_dir: Path, *, euid: int
) -> tuple[Path, int, tuple[int, int], Callable[[], None]]:
    """Open a trusted staging parent under *base_dir* and create a locked work dir.

    Returns ``(work_dir, work_dir_fd, work_dir_id, release_lock)``. On failure,
    closes owned file descriptors and removes any staging directory it created;
    recoverable errors raise ``BackupStorageError`` or ``BackupStagingError``,
    detected tampering raises ``_FatalBackupStagingError``, and unexpected
    ``OSError``s propagate directly.
    """
    parent_fd, staging_parent = _open_trusted_staging_parent(base_dir, euid=euid)
    work_dir: Path | None = None
    entry_name: str | None = None
    work_dir_fd: int | None = None
    work_dir_id: tuple[int, int] | None = None
    release_lock: Callable[[], None] | None = None
    try:
        for _ in range(32):
            candidate_name = f"db-backup-{secrets.token_hex(8)}"
            try:
                os.mkdir(candidate_name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                continue
            except OSError as exc:
                _raise_staging_oserror(
                    exc,
                    f"creating backup staging directory {staging_parent / candidate_name}",
                )
            entry_name = candidate_name
            break
        if entry_name is None:
            raise BackupStagingError(
                "Failed to allocate unique backup staging directory"
            )
        work_dir = staging_parent / entry_name
        try:
            work_dir_fd = os.open(entry_name, DIR_OPEN_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            _raise_staging_oserror(exc, f"opening backup staging directory {work_dir}")

        try:
            work_dir_st = os.fstat(work_dir_fd)
        except OSError as exc:
            _raise_staging_oserror(
                exc,
                f"inspecting backup staging directory {work_dir}",
                fallback_only=True,
            )
        if not _is_private_owned_dir(work_dir_st, euid) or work_dir_st.st_nlink not in (
            1,
            2,
        ):
            raise _FatalBackupStagingError(
                f"Backup staging directory {work_dir} failed privacy/owner/link check"
            )
        try:
            with os.scandir(work_dir_fd) as it:
                if any(True for _ in it):
                    raise _FatalBackupStagingError(
                        f"Backup staging directory {work_dir} is not empty after creation"
                    )
        except OSError as exc:
            _raise_staging_oserror(
                exc,
                f"verifying backup staging directory {work_dir}",
                fallback_only=True,
            )

        work_dir_id = (work_dir_st.st_dev, work_dir_st.st_ino)
        try:
            os.fchmod(work_dir_fd, 0o700)
            # Lock under a private init name before atomic rename so reclaim_abandoned_backups() never sees an unlocked staging dir.
            lock_fd = os.open(
                _STAGING_LOCK_INIT_FILENAME,
                os.O_RDWR
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=work_dir_fd,
            )
            release_lock = _make_fd_closer(lock_fd)
            os.fchmod(lock_fd, 0o600)
            _flock_ex_nb(lock_fd)
            os.rename(
                _STAGING_LOCK_INIT_FILENAME,
                _STAGING_LOCK_FILENAME,
                src_dir_fd=work_dir_fd,
                dst_dir_fd=work_dir_fd,
            )
        except OSError as exc:
            _raise_staging_oserror(
                exc,
                f"locking backup staging directory {work_dir}",
                fallback_only=True,
            )

        fd = work_dir_fd
        work_dir_fd = None
        return (work_dir, fd, work_dir_id, release_lock)
    except BaseException:
        if (
            work_dir_id is not None
            and work_dir is not None
            and entry_name is not None
            and work_dir_fd is not None
        ):
            _cleanup_opened_staging_dir(
                work_dir,
                release_lock,
                dir_fd=work_dir_fd,
                parent_fd=parent_fd,
                entry_name=entry_name,
                expected_dir_id=work_dir_id,
            )
            release_lock = None
        else:
            if entry_name is not None and work_dir_id is None:
                with contextlib.suppress(OSError):
                    os.rmdir(entry_name, dir_fd=parent_fd)
            if release_lock is not None:
                release_lock()
                release_lock = None
        raise
    finally:
        if work_dir_fd is not None:
            with contextlib.suppress(OSError):
                os.close(work_dir_fd)
        with contextlib.suppress(OSError):
            os.close(parent_fd)


def _is_private_owned_lock_file(st_info: os.stat_result, euid: int) -> bool:
    """Return True if *st_info* is a private single-link regular file owned by *euid*."""
    return (
        stat.S_ISREG(st_info.st_mode)
        and st_info.st_uid == euid
        and (st_info.st_mode & 0o077) == 0
        and st_info.st_nlink == 1
    )


def _seed_snapshot_fd(snap_init_fd: int) -> tuple[int, int]:
    """Seed *snap_init_fd* with a minimal 1-page SQLite image holding two random header secrets."""
    app_id = secrets.randbelow(0x7FFF_FFFE) + 1
    user_ver = secrets.randbelow(0x7FFF_FFFE) + 1
    with contextlib.closing(sqlite3.connect(":memory:")) as mem:
        mem.execute(f"PRAGMA application_id = {app_id}")
        mem.execute(f"PRAGMA user_version = {user_ver}")
        seed = mem.serialize()
    offset = 0
    while offset < len(seed):
        offset += os.pwrite(snap_init_fd, seed[offset:], offset)
    return (app_id, user_ver)


def _snapshot_connect_target(
    work_dir: Path, work_dir_fd: int, work_dir_id: tuple[int, int]
) -> str:
    """Return the SQLite path for ``snapshot.db``, preferring ``/proc/self/fd`` when available."""
    proc_dir = f"/proc/self/fd/{work_dir_fd}"
    try:
        proc_st = os.stat(proc_dir)
    except OSError:
        proc_st = None
    if proc_st is not None and _matches_dir_identity(proc_st, work_dir_id):
        # /proc/self/fd/<fd>/snapshot.db follows any prior rename of work_dir_fd,
        # while pre-backup application_id nonce verification, PRAGMA locking_mode = EXCLUSIVE,
        # PRAGMA journal_mode = OFF, and post-backup immutable=1 verification guarantee
        # inode identity and prevent pathname-based sidecar writes.
        return f"{proc_dir}/snapshot.db"

    try:
        parent_st = os.lstat(work_dir.parent)
    except OSError as exc:
        raise BackupStagingError(
            f"Cannot verify backup staging parent directory privacy: {exc}"
        ) from exc
    rejection = _work_root_rejection_reason(
        parent_st, uid=os.getuid(), require_private=True, require_owner=True
    )
    if rejection is not None:
        raise BackupStagingError(
            f"Backup staging directory cannot be pinned via /proc/self/fd and "
            f"parent directory is not private ({rejection})"
        )
    try:
        work_st = os.lstat(work_dir)
    except OSError as exc:
        raise BackupStagingError(
            f"Cannot verify backup staging directory identity: {exc}"
        ) from exc
    if not _matches_dir_identity(work_st, work_dir_id):
        raise BackupStagingError(
            "Backup staging directory identity changed before SQLite connect"
        )
    return str(work_dir / "snapshot.db")


def _iter_proc_regular_fds() -> list[tuple[int, os.stat_result]] | None:
    """List open regular-file descriptors in ``/proc/self/fd`` as ``(fd, stat)`` pairs.

    Returns ``None`` when ``/proc/self/fd`` is unavailable.
    """
    try:
        fd_names = os.listdir("/proc/self/fd")
    except OSError:
        return None
    fds: list[tuple[int, os.stat_result]] = []
    for name in fd_names:
        try:
            fd_num = int(name)
            fd_st = os.stat(f"/proc/self/fd/{name}")
        except ValueError, OSError:
            continue
        if stat.S_ISREG(fd_st.st_mode):
            fds.append((fd_num, fd_st))
    return fds


def _snapshot_open_fd_inodes() -> dict[int, tuple[int, int]] | None:
    """Snapshot open regular-file descriptors in ``/proc/self/fd`` as ``fd -> (st_dev, st_ino)``.

    Returns ``None`` when ``/proc/self/fd`` is unavailable, disabling
    before/after descriptor comparison in callers.
    """
    fds = _iter_proc_regular_fds()
    if fds is None:
        return None
    return {fd_num: (fd_st.st_dev, fd_st.st_ino) for fd_num, fd_st in fds}


def _verify_open_sqlite_inode(
    *,
    expected_id: tuple[int, int],
    expected_path: Path,
    error_message: str,
    exclude_fds: Iterable[int] = (),
    before_fds: dict[int, tuple[int, int]] | None = None,
    ignore_dir: Path | None = None,
    expected_dir: tuple[Path, tuple[int, int]] | None = None,
    verify_path_stat: bool = False,
) -> None:
    """Verify an open SQLite connection is bound to *expected_id*.

    On Linux, inspects ``/proc/self/fd`` for an open regular-file descriptor
    matching *expected_id* (excluding *exclude_fds*). When *before_fds* is
    provided, scans every newly opened regular-file descriptor whose inode
    differs from *expected_id* (skipping *expected_path* sidecars and anything
    under *ignore_dir*) and unconditionally rejects the connection if any such
    descriptor is a decoy database file — either its link target matches
    *expected_path* (or its `` (deleted)`` form), or it is a SQLite-header
    regular file — even if a concurrent open also created a
    fresh *expected_id* descriptor.
    Otherwise, accepts either a newly opened or pre-existing *expected_id*
    descriptor (supporting SQLite POSIX VFS ``pUnused`` fd reuse). When
    *verify_path_stat* is ``True``, also verifies *expected_path* (and
    *expected_dir*, if provided) still resolves to *expected_id*. When
    ``/proc/self/fd`` is unavailable, only those pathname/directory identity
    checks are performed — the open-connection binding itself cannot be
    confirmed.
    """

    def _check_path_identity() -> None:
        try:
            if expected_dir is not None:
                dir_path, dir_id = expected_dir
                if not _matches_dir_identity(os.lstat(dir_path), dir_id):
                    raise BackupStagingError(error_message)
            path_st = (
                os.lstat(expected_path)
                if expected_dir is not None
                else os.stat(expected_path)
            )
        except OSError as exc:
            raise BackupStagingError(error_message) from exc
        if not (
            stat.S_ISREG(path_st.st_mode)
            and (path_st.st_dev, path_st.st_ino) == expected_id
        ):
            raise BackupStagingError(error_message)

    if verify_path_stat:
        _check_path_identity()

    fds = _iter_proc_regular_fds()
    if fds is None:
        if not verify_path_stat:
            _check_path_identity()
        return

    excluded = set(exclude_fds)
    expected_link_targets = (str(expected_path), f"{expected_path} (deleted)")
    sidecar_link_targets = (
        f"{expected_path}-wal",
        f"{expected_path}-wal (deleted)",
        f"{expected_path}-shm",
        f"{expected_path}-shm (deleted)",
        f"{expected_path}-journal",
        f"{expected_path}-journal (deleted)",
    )
    ignore_prefix = (
        f"{os.fspath(ignore_dir.resolve()).rstrip(os.sep)}{os.sep}"
        if ignore_dir is not None
        else None
    )
    matched_new = False
    matched_existing = False
    for fd_num, fd_st in fds:
        if fd_num in excluded:
            continue
        fd_id = (fd_st.st_dev, fd_st.st_ino)
        if fd_id == expected_id:
            if before_fds is None:
                return
            if before_fds.get(fd_num) != expected_id:
                matched_new = True
            else:
                matched_existing = True
        elif before_fds is not None and before_fds.get(fd_num) != fd_id:
            try:
                link_target: str | None = os.readlink(f"/proc/self/fd/{fd_num}")
            except OSError:
                link_target = None
            if link_target is not None:
                if link_target in sidecar_link_targets:
                    continue
                if ignore_prefix is not None and link_target.startswith(ignore_prefix):
                    continue
                if link_target in expected_link_targets:
                    raise BackupStagingError(error_message)
            try:
                header: bytes | None = os.pread(fd_num, 16, 0)
            except OSError:
                header = None
            if header == b"SQLite format 3\x00":
                raise BackupStagingError(error_message)
    if matched_new or matched_existing:
        return
    raise BackupStagingError(error_message)


def _verify_open_snapshot_inode(
    work_dir: Path,
    work_dir_id: tuple[int, int],
    snap_init_fd: int,
    snap_init_id: tuple[int, int],
) -> None:
    """Verify the open ``quick_check`` SQLite connection is bound to ``snap_init_id``."""
    _verify_open_sqlite_inode(
        expected_id=snap_init_id,
        expected_path=work_dir / "snapshot.db",
        error_message="Backup snapshot verification failed inode check",
        exclude_fds=(snap_init_fd,),
        expected_dir=(work_dir, work_dir_id),
    )


def _restore_staging_lock_marker(dir_fd: int, work_dir: Path) -> None:
    """Best-effort recreate the unlocked reclaim lock marker inside *dir_fd*."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    marker_fd: int | None = None
    try:
        marker_fd = os.open(_STAGING_LOCK_FILENAME, flags, 0o600, dir_fd=dir_fd)
        os.fchmod(marker_fd, 0o600)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.EEXIST):
            logger.warning(
                "Failed to restore staging lock marker in %s: %s",
                work_dir,
                exc,
            )
    finally:
        if marker_fd is not None:
            with contextlib.suppress(OSError):
                os.close(marker_fd)


def _dir_fd_is_unlinked(dir_fd: int) -> bool:
    """Return True if *dir_fd* has already been unlinked (``st_nlink == 0``)."""
    try:
        return os.fstat(dir_fd).st_nlink == 0
    except OSError:
        return False


def _cleanup_opened_staging_dir(
    work_dir: Path,
    release_lock: Callable[[], None] | None,
    *,
    dir_fd: int,
    parent_fd: int | None,
    entry_name: str,
    expected_dir_id: tuple[int, int],
) -> DeleteResult:
    """Clear payloads and lock markers inside *dir_fd*, release lock, and rmdir.

    Caller retains ownership of *dir_fd* and *parent_fd*. Releasing the lock
    before unlinking lock marker files avoids NFS ``.nfs*`` silly-rename files
    that would keep *work_dir* non-empty during ``rmdir``. Enforces that
    *parent_fd* is rename-safe before unlinking lock markers or calling
    ``rmdir``; when *parent_fd* is ``None`` or fails the rename-safe parent
    check, parent-side deletion is skipped and recorded in
    ``DeleteResult.failed`` with markers preserved for later reclaim. If any
    payload entry fails to delete, parent verification fails, or ``rmdir``
    fails, the reclaim lock marker is preserved (or restored) so
    ``reclaim_abandoned_backups`` can retry cleanup on a later startup.
    """
    try:
        payload = clear_dir_fd(
            dir_fd,
            work_dir,
            skip_names=(_STAGING_LOCK_FILENAME, _STAGING_LOCK_INIT_FILENAME),
            max_depth=_STAGING_CLEANUP_MAX_FD_DEPTH,
        )
    finally:
        if release_lock is not None:
            release_lock()

    if payload.failed > 0:
        logger.warning(
            "Staging cleanup left %d undeleted payload item(s) in %s; "
            "keeping %s for later reclaim",
            payload.failed,
            work_dir,
            _STAGING_LOCK_FILENAME,
        )
        return payload

    nbytes = payload.nbytes
    entries = payload.entries

    if parent_fd is None:
        logger.warning(
            "Cannot remove staging directory %s without parent fd; "
            "keeping %s for later reclaim",
            work_dir,
            _STAGING_LOCK_FILENAME,
        )
        return DeleteResult(nbytes=nbytes, entries=entries, failed=1)

    try:
        parent_st = os.fstat(parent_fd)
    except OSError as exc:
        logger.warning(
            "Cannot verify parent directory for staging directory %s is "
            "rename-safe (%s); keeping %s for later reclaim",
            work_dir,
            exc,
            _STAGING_LOCK_FILENAME,
        )
        return DeleteResult(nbytes=nbytes, entries=entries, failed=1)

    if not _is_rename_safe_parent(parent_st, os.geteuid()):
        logger.warning(
            "Parent directory for staging directory %s is not rename-safe; "
            "keeping %s for later reclaim",
            work_dir,
            _STAGING_LOCK_FILENAME,
        )
        return DeleteResult(nbytes=nbytes, entries=entries, failed=1)

    try:
        cur_st = os.lstat(entry_name, dir_fd=parent_fd)
    except FileNotFoundError:
        if _dir_fd_is_unlinked(dir_fd):
            return DeleteResult(nbytes=nbytes, entries=entries, failed=0)
        logger.warning(
            "Staging directory %s disappeared from parent but is still linked; "
            "keeping %s for later reclaim",
            work_dir,
            _STAGING_LOCK_FILENAME,
        )
        return DeleteResult(nbytes=nbytes, entries=entries, failed=1)
    except OSError as exc:
        logger.warning(
            "Failed to verify staging directory %s before rmdir: %s; "
            "keeping %s for later reclaim",
            work_dir,
            exc,
            _STAGING_LOCK_FILENAME,
        )
        return DeleteResult(nbytes=nbytes, entries=entries, failed=1)

    if not _matches_dir_identity(cur_st, expected_dir_id):
        logger.warning(
            "Staging directory %s identity changed before rmdir; "
            "refusing to remove swapped entry and keeping %s for later reclaim",
            work_dir,
            _STAGING_LOCK_FILENAME,
        )
        return DeleteResult(nbytes=nbytes, entries=entries, failed=1)

    failed = 0
    unlinked_lock = False
    for marker_name in (_STAGING_LOCK_FILENAME, _STAGING_LOCK_INIT_FILENAME):
        try:
            marker_st = os.lstat(marker_name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        except OSError as exc:
            failed += 1
            logger.warning(
                "Failed to stat staging lock %s/%s during cleanup: %s",
                work_dir,
                marker_name,
                exc,
            )
            continue
        try:
            os.unlink(marker_name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        except OSError as exc:
            failed += 1
            logger.warning(
                "Failed to unlink staging lock %s/%s during cleanup: %s",
                work_dir,
                marker_name,
                exc,
            )
        else:
            entries += 1
            nbytes += marker_st.st_size
            if marker_name == _STAGING_LOCK_FILENAME:
                unlinked_lock = True

    if failed > 0:
        if unlinked_lock:
            _restore_staging_lock_marker(dir_fd, work_dir)
    else:
        try:
            os.rmdir(entry_name, dir_fd=parent_fd)
        except FileNotFoundError:
            if not _dir_fd_is_unlinked(dir_fd):
                failed += 1
                logger.warning(
                    "Staging directory %s moved concurrently before rmdir; "
                    "restoring %s for later reclaim",
                    work_dir,
                    _STAGING_LOCK_FILENAME,
                )
                _restore_staging_lock_marker(dir_fd, work_dir)
        except OSError as exc:
            failed += 1
            logger.warning(
                "Failed to remove staging directory %s: %s",
                work_dir,
                exc,
            )
            _restore_staging_lock_marker(dir_fd, work_dir)
        else:
            entries += 1

    return DeleteResult(nbytes=nbytes, entries=entries, failed=failed)


def _cleanup_staging_dir(
    work_dir: Path,
    release_lock: Callable[[], None] | None,
    *,
    expected_dir_id: tuple[int, int] | None = None,
    dir_fd: int | None = None,
) -> DeleteResult:
    """Open *work_dir* and its parent safely, verify identity, and clean up.

    If *dir_fd* is provided, this function takes ownership and always closes it.
    """
    parent_fd: int | None = None
    delegated = False
    try:
        if dir_fd is None:
            try:
                parent_fd = os.open(work_dir.parent, DIR_OPEN_FLAGS)
                dir_fd = os.open(work_dir.name, DIR_OPEN_FLAGS, dir_fd=parent_fd)
            except FileNotFoundError:
                return DeleteResult(0, 0)
            except OSError as exc:
                logger.warning(
                    "Failed to open staging directory %s for cleanup: %s",
                    work_dir,
                    exc,
                )
                return DeleteResult(0, 0, failed=1)

        try:
            st = os.fstat(dir_fd)
        except OSError as exc:
            logger.warning(
                "Failed to stat staging directory %s for cleanup: %s",
                work_dir,
                exc,
            )
            return DeleteResult(0, 0, failed=1)

        if not stat.S_ISDIR(st.st_mode):
            logger.warning(
                "Staging path %s is not a directory; refusing to clean up",
                work_dir,
            )
            return DeleteResult(0, 0, failed=1)

        actual_dir_id = (st.st_dev, st.st_ino)
        if expected_dir_id is not None and actual_dir_id != expected_dir_id:
            logger.warning(
                "Staging directory %s identity changed before cleanup; "
                "refusing to delete swapped directory",
                work_dir,
            )
            return DeleteResult(0, 0, failed=1)

        if parent_fd is None:
            try:
                parent_fd = os.open(work_dir.parent, DIR_OPEN_FLAGS)
            except OSError as exc:
                log = logger.debug if exc.errno == errno.ENOENT else logger.warning
                log(
                    "Failed to open parent directory %s for staging cleanup "
                    "(skipping rmdir, clearing payloads via pinned fd): %s",
                    work_dir.parent,
                    exc,
                )
                parent_fd = None

        delegated = True
        return _cleanup_opened_staging_dir(
            work_dir,
            release_lock,
            dir_fd=dir_fd,
            parent_fd=parent_fd,
            entry_name=work_dir.name,
            expected_dir_id=actual_dir_id,
        )
    finally:
        if not delegated and release_lock is not None:
            release_lock()
        if dir_fd is not None:
            with contextlib.suppress(OSError):
                os.close(dir_fd)
        if parent_fd is not None:
            with contextlib.suppress(OSError):
                os.close(parent_fd)


def _reclaim_staging_entry(
    root_fd: int,
    root: Path,
    entry_name: str,
    *,
    older_than: float | None,
) -> tuple[bool, bool]:
    """Attempt to reclaim one ``db-backup-*`` staging entry; return ``(reclaimed, seen)``."""
    entry = root / entry_name
    try:
        entry_fd = os.open(entry_name, DIR_OPEN_FLAGS, dir_fd=root_fd)
    except OSError:
        return (False, False)

    close_lock: Callable[[], None] | None = None
    try:
        euid = os.geteuid()
        try:
            st = os.fstat(entry_fd)
        except OSError:
            return (False, False)
        if not _is_private_owned_dir(st, euid):
            return (False, False)
        if older_than is not None and st.st_mtime >= older_than:
            return (False, False)
        try:
            pre_lock_st = os.lstat(_STAGING_LOCK_FILENAME, dir_fd=entry_fd)
        except OSError:
            return (False, False)
        if not _is_private_owned_lock_file(pre_lock_st, euid):
            return (False, False)
        try:
            lock_fd = os.open(_STAGING_LOCK_FILENAME, _LOCK_OPEN_FLAGS, dir_fd=entry_fd)
        except OSError:
            return (False, False)
        close_lock = _make_fd_closer(lock_fd)
        try:
            lock_st = os.fstat(lock_fd)
        except OSError:
            return (False, False)
        if not _is_private_owned_lock_file(lock_st, euid):
            return (False, False)
        try:
            _flock_ex_nb(lock_fd)
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (
                errno.EAGAIN,
                errno.EWOULDBLOCK,
            ):
                return (False, False)
            logger.debug("Startup reclaim: flock failed on %s: %s", entry, exc)
            return (False, False)
        try:
            post_lock_st = os.lstat(_STAGING_LOCK_FILENAME, dir_fd=entry_fd)
        except OSError:
            return (False, False)
        if not (
            _is_private_owned_lock_file(post_lock_st, euid)
            and (post_lock_st.st_dev, post_lock_st.st_ino)
            == (lock_st.st_dev, lock_st.st_ino)
        ):
            return (False, False)
        expected_dir_id = (st.st_dev, st.st_ino)
        try:
            cur_st = os.lstat(entry_name, dir_fd=root_fd)
        except OSError:
            return (False, False)
        if not (
            _matches_dir_identity(cur_st, expected_dir_id)
            and _is_private_owned_dir(cur_st, euid)
        ):
            return (False, False)
        if older_than is not None and cur_st.st_mtime >= older_than:
            return (False, False)
        result = _cleanup_opened_staging_dir(
            entry,
            close_lock,
            dir_fd=entry_fd,
            parent_fd=root_fd,
            entry_name=entry_name,
            expected_dir_id=expected_dir_id,
        )
        return (result.failed == 0, True)
    finally:
        if close_lock is not None:
            close_lock()
        with contextlib.suppress(OSError):
            os.close(entry_fd)


def _reclaim_root_fd(
    dir_fd: int,
    dir_path: Path,
    *,
    older_than: float | None,
    sweep_direct: bool = True,
) -> tuple[int, int, list[str]]:
    """Sweep ``db-backup-*`` staging entries directly inside *dir_fd*.

    When *sweep_direct* is ``False`` (non-rename-safe shared roots), direct
    ``db-backup-*`` entries are skipped and only matching
    ``.db-backup-staging`` / ``.db-backup-staging-*`` container names are
    collected. Returns ``(reclaimed, seen, container_names)``.
    """
    try:
        all_names = sorted(os.listdir(dir_fd))
    except FileNotFoundError:
        return (0, 0, [])
    except OSError:
        logger.warning(
            "Startup reclaim: cannot list %s for abandoned database backups",
            dir_path,
            exc_info=True,
        )
        return (0, 0, [])

    reclaimed = 0
    seen = 0
    container_names: list[str] = []
    container_prefix = f"{_STAGING_PARENT_PREFIX}-"
    for name in all_names:
        if name == _STAGING_PARENT_PREFIX or name.startswith(container_prefix):
            container_names.append(name)
        elif sweep_direct and name.startswith("db-backup-"):
            entry_reclaimed, entry_seen = _reclaim_staging_entry(
                dir_fd, dir_path, name, older_than=older_than
            )
            if entry_seen:
                seen += 1
            if entry_reclaimed:
                reclaimed += 1
    return (reclaimed, seen, container_names)


def reclaim_abandoned_backups(
    roots: Iterable[Path],
    *,
    older_than: float | None = None,
) -> tuple[int, int]:
    """Sweep leftover ``db-backup-*`` staging directories left by crashed processes.

    Direct ``db-backup-*`` entries are swept only on rename-safe roots
    (owner-only writable or root/service-owned sticky directories), while
    private service-owned ``.db-backup-staging`` / ``.db-backup-staging-<uid>``
    container subdirectories are always swept. Only service-owned, private (no
    group/other permissions) non-symlink directories whose name starts with
    ``db-backup-`` under non-symlink root directories, containing an unlocked
    service-owned private single-link regular staging lock marker file, are
    removed. Directories missing the marker (e.g. operator-created folders) or
    currently locked by an active worker are skipped without counting toward
    *seen*. When *older_than* is given, directories modified at or after that
    epoch timestamp are skipped. Returns ``(reclaimed, seen)``: the number of
    directories fully removed and the number of eligible directories attempted.
    """
    seen_root_ids: set[tuple[int, int]] = set()
    euid = os.geteuid()
    reclaimed = 0
    seen = 0
    for root in roots:
        try:
            root_fd = os.open(root, DIR_OPEN_FLAGS)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                logger.warning(
                    "Startup reclaim: cannot open %s for abandoned database backups: %s",
                    root,
                    exc,
                )
            continue
        try:
            try:
                root_st = os.fstat(root_fd)
            except OSError:
                continue
            root_id = (root_st.st_dev, root_st.st_ino)
            if root_id in seen_root_ids:
                continue
            seen_root_ids.add(root_id)

            direct_safe = _is_rename_safe_parent(root_st, euid)
            dir_reclaimed, dir_seen, container_names = _reclaim_root_fd(
                root_fd, root, older_than=older_than, sweep_direct=direct_safe
            )
            reclaimed += dir_reclaimed
            seen += dir_seen

            for sub_name in container_names:
                sub_path = root / sub_name
                try:
                    sub_fd = os.open(sub_name, DIR_OPEN_FLAGS, dir_fd=root_fd)
                except OSError as exc:
                    if exc.errno == errno.EACCES:
                        logger.debug(
                            "Startup reclaim: skipping inaccessible staging container %s: %s",
                            sub_path,
                            exc,
                        )
                    elif exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        logger.warning(
                            "Startup reclaim: cannot open staging container %s: %s",
                            sub_path,
                            exc,
                        )
                    continue
                try:
                    try:
                        sub_st = os.fstat(sub_fd)
                    except OSError:
                        continue
                    if _is_private_owned_dir(sub_st, euid):
                        sub_id = (sub_st.st_dev, sub_st.st_ino)
                        if sub_id not in seen_root_ids:
                            seen_root_ids.add(sub_id)
                            sub_reclaimed, sub_seen, _ = _reclaim_root_fd(
                                sub_fd,
                                sub_path,
                                older_than=older_than,
                                sweep_direct=True,
                            )
                            reclaimed += sub_reclaimed
                            seen += sub_seen
                finally:
                    with contextlib.suppress(OSError):
                        os.close(sub_fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(root_fd)
    if reclaimed:
        logger.info(
            "Startup reclaim: deleted %d abandoned database backup staging dir(s)",
            reclaimed,
        )
    return (reclaimed, seen)


def is_source_db_missing(db_path: Path, *, reraise_io_errors: bool) -> bool:
    """Return True if *db_path* does not exist as a regular file.

    When *reraise_io_errors* is ``True``, unexpected ``OSError`` instances
    propagate; when ``False``, they return ``False`` so callers can preserve
    their original error.
    """
    try:
        db_st = os.stat(db_path)
    except FileNotFoundError, NotADirectoryError:
        return True
    except OSError:
        if reraise_io_errors:
            raise
        return False
    return not stat.S_ISREG(db_st.st_mode)


def create_compressed_db_backup(
    db_path: Path,
    *,
    temp_root: Path | None = None,
    cancel_event: threading.Event | None = None,
) -> DatabaseBackupArtifact:
    """Create a verified, gzip-compressed online SQLite backup.

    Intended to be invoked off the event loop (``asyncio.to_thread``).
    Caller owns the returned :class:`DatabaseBackupArtifact` and must call
    :meth:`DatabaseBackupArtifact.cleanup` when done.
    """

    def _check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise BackupCancelledError("Database backup cancelled")

    _check_cancelled()
    if is_source_db_missing(db_path, reraise_io_errors=True):
        raise BackupSourceMissingError(f"Database file not found: {db_path.name}")

    try:
        resolved_db_path = db_path.resolve()
        footprint, source_id = _source_footprint_and_id(resolved_db_path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise BackupSourceMissingError(
            f"Database file not found: {db_path.name}"
        ) from exc

    required_bytes = _required_free_bytes(footprint)
    euid = os.geteuid()
    release_lock: Callable[[], None] | None = None
    work_dir: Path | None = None
    work_dir_id: tuple[int, int] | None = None
    work_dir_fd: int | None = None
    archive_read_fd: int | None = None
    work_dir, work_dir_fd, work_dir_id, release_lock = _select_work_root(
        db_path,
        temp_root=temp_root,
        required_bytes=required_bytes,
        accept=lambda candidate: _create_staging_work_dir(candidate, euid=euid),
    )
    try:
        started = time.monotonic()
        src_uri = f"{resolved_db_path.as_uri()}?mode=rw"

        busy_since: float | None = None
        best_remaining: int | None = None

        def _backup_progress(status: int, remaining: int, _total: int) -> None:
            nonlocal busy_since, best_remaining
            _check_cancelled()
            # Bound continuous BUSY/LOCKED or non-advancing restart streaks so a persistently locked or busy rollback-journal source cannot livelock src.backup().
            if status not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and (
                remaining == 0 or best_remaining is None or remaining < best_remaining
            ):
                best_remaining = remaining
                busy_since = None
            else:
                now = time.monotonic()
                if busy_since is None:
                    busy_since = now
                if now - busy_since >= _SQLITE_CONNECT_TIMEOUT_SECONDS:
                    raise sqlite3.OperationalError("database is locked")

        snap_init_fd = os.open(
            "snapshot.db",
            os.O_RDWR
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=work_dir_fd,
        )
        with contextlib.ExitStack() as snap_stack:

            def _close_snap_init_fd() -> None:
                with contextlib.suppress(OSError):
                    os.close(snap_init_fd)

            snap_stack.callback(_close_snap_init_fd)
            snap_init_st = os.fstat(snap_init_fd)
            snap_init_id = (snap_init_st.st_dev, snap_init_st.st_ino)
            seed_app_id, seed_user_ver = _seed_snapshot_fd(snap_init_fd)

            with contextlib.ExitStack() as backup_stack:
                dst_target = _snapshot_connect_target(
                    work_dir, work_dir_fd, work_dir_id
                )
                dst_uri = f"{Path(os.path.abspath(dst_target)).as_uri()}?mode=rw"
                dst = backup_stack.enter_context(
                    contextlib.closing(sqlite3.connect(dst_uri, uri=True))
                )
                dst.execute("PRAGMA query_only = ON")
                try:
                    got_app_id = dst.execute("PRAGMA application_id").fetchone()
                    got_user_ver = dst.execute("PRAGMA user_version").fetchone()
                except sqlite3.DatabaseError as exc:
                    raise BackupStagingError(
                        "Backup snapshot destination failed inode verification"
                    ) from exc
                if got_app_id != (seed_app_id,) or got_user_ver != (seed_user_ver,):
                    raise BackupStagingError(
                        "Backup snapshot destination failed inode verification"
                    )
                dst.execute("PRAGMA query_only = OFF")
                dst.execute("PRAGMA locking_mode = EXCLUSIVE")
                dst.execute("PRAGMA journal_mode = OFF")
                write_nonce = secrets.randbelow(0x7FFF_FFFE) + 1
                while write_nonce == seed_app_id:
                    write_nonce = secrets.randbelow(0x7FFF_FFFE) + 1
                dst.execute(f"PRAGMA application_id = {write_nonce}")
                hdr = os.pread(snap_init_fd, 72, 0)
                if (
                    len(hdr) < 72
                    or hdr[:16] != b"SQLite format 3\x00"
                    or int.from_bytes(hdr[68:72], "big") != write_nonce
                ):
                    raise BackupStagingError(
                        "Backup snapshot destination failed inode verification"
                    )
                with contextlib.ExitStack() as src_stack:
                    pre_src_fds = _snapshot_open_fd_inodes()
                    try:
                        src = src_stack.enter_context(
                            contextlib.closing(
                                sqlite3.connect(
                                    src_uri,
                                    uri=True,
                                    timeout=_SQLITE_SETUP_BUSY_TIMEOUT_SECONDS,
                                    isolation_level=None,
                                )
                            )
                        )
                    except sqlite3.OperationalError as exc:
                        if is_source_db_missing(db_path, reraise_io_errors=False):
                            raise BackupSourceMissingError(
                                f"Database file not found: {db_path.name}"
                            ) from exc
                        raise

                    _verify_open_sqlite_inode(
                        expected_id=source_id,
                        expected_path=resolved_db_path,
                        error_message="Source database file was replaced before backup opened it",
                        before_fds=pre_src_fds,
                        ignore_dir=work_dir,
                        verify_path_stat=True,
                    )

                    def _rollback_src() -> None:
                        if src.in_transaction:
                            with contextlib.suppress(sqlite3.Error):
                                src.execute("ROLLBACK")

                    src_stack.callback(_rollback_src)

                    # Pin a WAL read snapshot so concurrent commits do not restart the
                    # stepped backup in a livelock while still allowing writers through.
                    setup_deadline = time.monotonic() + _SQLITE_CONNECT_TIMEOUT_SECONDS
                    while True:
                        _check_cancelled()
                        try:
                            journal_mode_row = src.execute(
                                "PRAGMA journal_mode"
                            ).fetchone()
                            if (
                                journal_mode_row
                                and str(journal_mode_row[0]).lower() == "wal"
                            ):
                                src.execute("BEGIN DEFERRED")
                                src.execute(
                                    "SELECT 1 FROM sqlite_master LIMIT 1"
                                ).fetchone()
                            # A valid SQLite DB reports page_count >= 1 (only a 0-byte
                            # file reports 0); after a preflight footprint > 0, (0,)
                            # means src opened a swapped 0-byte decoy.
                            if footprint > 0:
                                page_count_row = src.execute(
                                    "PRAGMA page_count"
                                ).fetchone()
                                if page_count_row == (0,):
                                    raise BackupStagingError(
                                        "Source database file was replaced before backup opened it"
                                    )
                            break
                        except sqlite3.OperationalError as exc:
                            if not _is_sqlite_lock_error(exc):
                                raise
                            _rollback_src()
                            _check_cancelled()
                            remaining = setup_deadline - time.monotonic()
                            if remaining <= 0:
                                raise
                            sleep_for = min(
                                _SQLITE_SETUP_RETRY_SLEEP_SECONDS, remaining
                            )
                            if cancel_event is not None:
                                cancel_event.wait(sleep_for)
                            else:
                                time.sleep(sleep_for)
                            _check_cancelled()

                    src.backup(
                        dst,
                        pages=_BACKUP_PAGES_PER_STEP,
                        progress=_backup_progress,
                        sleep=_BACKUP_SLEEP_SECONDS,
                    )

            _check_cancelled()
            proc_snap_path = f"/proc/self/fd/{snap_init_fd}"
            try:
                proc_snap_st = os.stat(proc_snap_path)
            except OSError:
                proc_snap_st = None
            if (
                proc_snap_st is not None
                and stat.S_ISREG(proc_snap_st.st_mode)
                and (proc_snap_st.st_dev, proc_snap_st.st_ino) == snap_init_id
            ):
                qc_uri = f"file:{proc_snap_path}?mode=ro&immutable=1"
            else:
                qc_target = _snapshot_connect_target(work_dir, work_dir_fd, work_dir_id)
                qc_uri = (
                    f"{Path(os.path.abspath(qc_target)).as_uri()}?mode=ro&immutable=1"
                )

            with contextlib.closing(sqlite3.connect(qc_uri, uri=True)) as qc_conn:
                quick_check_done = threading.Event()
                watcher: threading.Thread | None = None
                try:
                    if cancel_event is not None:
                        qc_conn.set_progress_handler(
                            lambda: 1 if cancel_event.is_set() else 0,
                            _QUICK_CHECK_PROGRESS_STEPS,
                        )

                        def _watch_quick_check_cancel() -> None:
                            # OP_IntegrityCk runs in one VDBE op and polls sqlite3_interrupt, not the progress handler.
                            while not quick_check_done.is_set():
                                if cancel_event.wait(0.005):
                                    if not quick_check_done.is_set():
                                        with contextlib.suppress(sqlite3.Error):
                                            qc_conn.interrupt()
                                    if quick_check_done.wait(0.005):
                                        return

                        watcher_thread = threading.Thread(
                            target=_watch_quick_check_cancel,
                            name="db-backup-quick-check-cancel",
                            daemon=True,
                        )
                        watcher_thread.start()
                        watcher = watcher_thread
                    check_rows = qc_conn.execute("PRAGMA quick_check").fetchall()
                except sqlite3.OperationalError as exc:
                    if (
                        cancel_event is not None
                        and cancel_event.is_set()
                        and (
                            getattr(exc, "sqlite_errorcode", None)
                            == sqlite3.SQLITE_INTERRUPT
                            or "interrupted" in str(exc).lower()
                        )
                    ):
                        raise BackupCancelledError(
                            "Database backup cancelled"
                        ) from None
                    raise
                finally:
                    quick_check_done.set()
                    if watcher is not None:
                        watcher.join()
                    if cancel_event is not None:
                        qc_conn.set_progress_handler(None, 0)
                _check_cancelled()
                if check_rows != [("ok",)]:
                    issues = "; ".join(
                        str(row[0]) if row else repr(row) for row in check_rows
                    )
                    raise BackupIntegrityError(
                        f"Database backup integrity check failed "
                        f"({len(check_rows)} issue(s)): {issues}"
                    )
                page_count = qc_conn.execute("PRAGMA page_count").fetchone()[0]
                page_size = qc_conn.execute("PRAGMA page_size").fetchone()[0]
                expected_snap_bytes = int(page_count) * int(page_size)
                _verify_open_snapshot_inode(
                    work_dir, work_dir_id, snap_init_fd, snap_init_id
                )

            filename = default_backup_filename()
            archive_path = work_dir / filename

            compressor = zlib.compressobj(level=_GZIP_COMPRESS_LEVEL, wbits=_GZIP_WBITS)
            hasher = hashlib.sha256()
            compressed_bytes = 0

            snap_fd = os.open(
                "snapshot.db",
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
                dir_fd=work_dir_fd,
            )
            try:
                snap_st = os.fstat(snap_fd)
                if not stat.S_ISREG(snap_st.st_mode):
                    raise BackupIntegrityError("Backup snapshot is not a regular file")
                if not (
                    (snap_st.st_dev, snap_st.st_ino) == snap_init_id
                    and snap_st.st_size == expected_snap_bytes > 0
                ):
                    raise BackupIntegrityError(
                        "Backup snapshot identity or size mismatch before compression"
                    )
                uncompressed_bytes = snap_st.st_size
                src_fh = os.fdopen(snap_fd, "rb")
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(snap_fd)
                raise

            with src_fh:
                out_fd = os.open(
                    filename,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                    dir_fd=work_dir_fd,
                )
                try:
                    dst_fh = os.fdopen(out_fd, "wb")
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.close(out_fd)
                    raise
                with dst_fh:
                    while raw_chunk := src_fh.read(_COMPRESS_CHUNK_BYTES):
                        _check_cancelled()
                        compressed = compressor.compress(raw_chunk)
                        if compressed:
                            dst_fh.write(compressed)
                            hasher.update(compressed)
                            compressed_bytes += len(compressed)
                    _check_cancelled()
                    tail = compressor.flush()
                    _check_cancelled()
                    if tail:
                        dst_fh.write(tail)
                        hasher.update(tail)
                        compressed_bytes += len(tail)
                    dst_fh.flush()
                    written_st = os.fstat(out_fd)
                    archive_read_fd = os.open(
                        filename,
                        os.O_RDONLY
                        | getattr(os, "O_NOFOLLOW", 0)
                        | getattr(os, "O_CLOEXEC", 0),
                        dir_fd=work_dir_fd,
                    )
                    read_st = os.fstat(archive_read_fd)
                    if not (
                        stat.S_ISREG(read_st.st_mode)
                        and (read_st.st_dev, read_st.st_ino)
                        == (written_st.st_dev, written_st.st_ino)
                        and read_st.st_size == compressed_bytes
                    ):
                        raise BackupIntegrityError(
                            "Database backup archive identity or size changed after creation"
                        )

        _unlink_sqlite_files("snapshot.db", dir_fd=work_dir_fd)
        _check_cancelled()
        duration_seconds = time.monotonic() - started

        logger.info(
            "Database backup created: filename=%s uncompressed=%d compressed=%d duration=%.2fs",
            filename,
            uncompressed_bytes,
            compressed_bytes,
            duration_seconds,
        )
        take_archive_fd = _make_fd_taker(archive_read_fd)
        take_dir_fd = _make_fd_taker(work_dir_fd)
        artifact = DatabaseBackupArtifact(
            work_dir=work_dir,
            archive_path=archive_path,
            filename=filename,
            uncompressed_bytes=uncompressed_bytes,
            compressed_bytes=compressed_bytes,
            sha256=hasher.hexdigest(),
            duration_seconds=duration_seconds,
            _release_lock=release_lock,
            _dir_id=work_dir_id,
            _take_archive_fd=take_archive_fd,
            _take_dir_fd=take_dir_fd,
        )
        archive_read_fd = None
        work_dir_fd = None
        return artifact
    except BaseException as exc:
        if archive_read_fd is not None:
            with contextlib.suppress(OSError):
                os.close(archive_read_fd)
            archive_read_fd = None
        cleanup_dir_fd = work_dir_fd
        work_dir_fd = None
        if work_dir_id is not None and work_dir is not None:
            _cleanup_staging_dir(
                work_dir,
                release_lock,
                expected_dir_id=work_dir_id,
                dir_fd=cleanup_dir_fd,
            )
        elif cleanup_dir_fd is not None:
            with contextlib.suppress(OSError):
                os.close(cleanup_dir_fd)
        if _is_disk_full_error(exc) and not isinstance(exc, BackupStorageError):
            raise BackupStorageError(
                f"Disk space exhausted during database backup: {exc}"
            ) from exc
        raise
    finally:
        if work_dir_fd is not None:
            with contextlib.suppress(OSError):
                os.close(work_dir_fd)
