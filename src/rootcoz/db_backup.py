"""Consistent, zstd-compressed SQLite database backup creation and single-flight guard."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import secrets
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from compression import zstd
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from rootcoz import get_child_logger
from rootcoz.temp_paths import (
    DIR_OPEN_FLAGS,
    DeleteResult,
    clear_dir_fd,
    rootcoz_temp_base,
)
from rootcoz.utils import (
    default_backup_filename as default_backup_filename,  # noqa: PLC0414
)

logger = get_child_logger(__name__)

_COMPRESS_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_MIN_FREE_HEADROOM_BYTES = 16 * 1024 * 1024  # 16 MiB safety floor
_BACKUP_PAGES_PER_STEP = 1000
_BACKUP_SLEEP_SECONDS = 0.05
_QUICK_CHECK_PROGRESS_STEPS = 10_000
_SQLITE_CONNECT_TIMEOUT_SECONDS = 60.0
_SQLITE_SETUP_BUSY_TIMEOUT_SECONDS = 0.25
_SQLITE_SETUP_RETRY_SLEEP_SECONDS = 0.05
_STAGING_LOCK_FILENAME = ".rootcoz-db-backup-staging.lock"
_STAGING_LOCK_INIT_FILENAME = ".rootcoz-db-backup-staging.lock.init"
_STAGING_CLEANUP_MAX_FD_DEPTH = 128
_LOCK_OPEN_FLAGS = (
    os.O_RDWR
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)

_backup_lock = threading.Lock()


class BackupCancelledError(RuntimeError):
    """Raised when an in-progress database backup is cancelled."""


class BackupStorageError(OSError):
    """Raised when no writable staging directory has enough free disk space."""


class BackupStagingError(RuntimeError):
    """Raised when backup staging cannot be safely prepared or verified."""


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


def _source_footprint_bytes(db_path: Path) -> int:
    """Total on-disk footprint of the SQLite file plus any active WAL file."""
    total = db_path.stat().st_size
    wal_path = Path(f"{db_path}-wal")
    with contextlib.suppress(OSError):
        if wal_path.is_file():
            total += wal_path.stat().st_size
    return total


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


def _choose_work_root(
    db_path: Path,
    *,
    temp_root: Path | None,
    required_bytes: int,
) -> Path:
    """Prefer the primary temp root when writable with enough space; else fall back."""
    primary = temp_root if temp_root is not None else rootcoz_temp_base()
    candidates = [(primary, True), (db_path.parent, False)]

    seen: set[Path] = set()
    best_free = -1
    rejections: list[str] = []
    disk_full_exc: OSError | None = None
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
        best_free = max(best_free, free_bytes)
        if free_bytes >= required_bytes:
            return candidate
        logger.debug(
            "Skipping backup work root %s: insufficient free space (%d < %d bytes)",
            candidate,
            free_bytes,
            required_bytes,
        )

    if best_free < 0:
        if disk_full_exc is not None:
            raise BackupStorageError(
                "Disk space exhausted preparing backup staging directory: "
                f"{disk_full_exc}"
            ) from disk_full_exc
        detail = f" ({'; '.join(rejections)})" if rejections else ""
        raise BackupStagingError(
            f"No safe writable staging directory available for database backup{detail}"
        )
    raise BackupStorageError(
        f"Insufficient free disk space for database backup "
        f"(required {required_bytes} bytes, available {best_free} bytes)"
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


def _is_private_owned_dir(st_info: os.stat_result, euid: int) -> bool:
    """Return True if *st_info* is a directory owned by *euid* with no group/other perms."""
    return (
        stat.S_ISDIR(st_info.st_mode)
        and st_info.st_uid == euid
        and (st_info.st_mode & 0o077) == 0
    )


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


def _verify_open_snapshot_inode(
    work_dir: Path,
    work_dir_id: tuple[int, int],
    snap_init_fd: int,
    snap_init_id: tuple[int, int],
) -> None:
    """Verify the open ``quick_check`` SQLite connection is bound to ``snap_init_id``.

    Without /proc/self/fd, falls back to verifying the snapshot pathname still
    resolves to the expected directory and inode identities.
    """
    try:
        fd_names = os.listdir("/proc/self/fd")
    except OSError:
        try:
            work_st = os.lstat(work_dir)
            snap_st = os.lstat(work_dir / "snapshot.db")
        except OSError as exc:
            raise BackupStagingError(
                "Backup snapshot verification failed inode check"
            ) from exc
        if not (
            _matches_dir_identity(work_st, work_dir_id)
            and stat.S_ISREG(snap_st.st_mode)
            and (snap_st.st_dev, snap_st.st_ino) == snap_init_id
        ):
            raise BackupStagingError("Backup snapshot verification failed inode check")
        return

    snap_fd_name = str(snap_init_fd)
    for name in fd_names:
        if name == snap_fd_name:
            continue
        try:
            fd_st = os.stat(f"/proc/self/fd/{name}")
        except OSError:
            continue
        if stat.S_ISREG(fd_st.st_mode) and (fd_st.st_dev, fd_st.st_ino) == snap_init_id:
            return
    raise BackupStagingError("Backup snapshot verification failed inode check")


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
    that would keep *work_dir* non-empty during ``rmdir``. If any payload entry
    fails to delete, lock marker(s) remain intact so ``reclaim_abandoned_backups``
    can retry cleanup on a later startup. When *parent_fd* is ``None``, the
    parent-side entry check and ``rmdir`` are skipped and the skipped ``rmdir``
    is recorded in ``DeleteResult.failed``.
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
    failed = 0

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

    if failed == 0:
        if parent_fd is None:
            failed += 1
        else:
            try:
                cur_st = os.lstat(entry_name, dir_fd=parent_fd)
            except FileNotFoundError:
                cur_st = None
            except OSError as exc:
                failed += 1
                cur_st = None
                logger.warning(
                    "Failed to verify staging directory %s before rmdir: %s",
                    work_dir,
                    exc,
                )

            if failed == 0 and cur_st is not None:
                if not _matches_dir_identity(cur_st, expected_dir_id):
                    failed += 1
                    logger.warning(
                        "Staging directory %s identity changed before rmdir; "
                        "refusing to remove swapped entry",
                        work_dir,
                    )
                else:
                    try:
                        os.rmdir(entry_name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        failed += 1
                        logger.warning(
                            "Failed to remove staging directory %s: %s",
                            work_dir,
                            exc,
                        )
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


def reclaim_abandoned_backups(
    roots: Iterable[Path],
    *,
    older_than: float | None = None,
) -> tuple[int, int]:
    """Sweep leftover ``db-backup-*`` staging directories left by crashed processes.

    Only service-owned, private (no group/other permissions) non-symlink
    directories whose name starts with ``db-backup-`` under non-symlink root
    directories, containing an unlocked service-owned private single-link
    regular staging lock marker file, are removed. Directories missing the
    marker (e.g. operator-created folders) or currently locked by an active
    worker are skipped without counting toward *seen*. When *older_than* is
    given, directories modified at or after that epoch timestamp are skipped.
    Returns ``(reclaimed, seen)``: the number of directories fully removed and
    the number of eligible directories attempted.
    """
    seen_root_ids: set[tuple[int, int]] = set()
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
            try:
                entry_names = sorted(
                    name
                    for name in os.listdir(root_fd)
                    if name.startswith("db-backup-")
                )
            except FileNotFoundError:
                continue
            except OSError:
                logger.warning(
                    "Startup reclaim: cannot list %s for abandoned database backups",
                    root,
                    exc_info=True,
                )
                continue
            for entry_name in entry_names:
                entry_reclaimed, entry_seen = _reclaim_staging_entry(
                    root_fd, root, entry_name, older_than=older_than
                )
                if entry_seen:
                    seen += 1
                if entry_reclaimed:
                    reclaimed += 1
        finally:
            with contextlib.suppress(OSError):
                os.close(root_fd)
    if reclaimed:
        logger.info(
            "Startup reclaim: deleted %d abandoned database backup staging dir(s)",
            reclaimed,
        )
    return (reclaimed, seen)


def create_compressed_db_backup(
    db_path: Path,
    *,
    temp_root: Path | None = None,
    cancel_event: threading.Event | None = None,
) -> DatabaseBackupArtifact:
    """Create a verified, zstd-compressed online SQLite backup.

    Intended to be invoked off the event loop (``asyncio.to_thread``).
    Caller owns the returned :class:`DatabaseBackupArtifact` and must call
    :meth:`DatabaseBackupArtifact.cleanup` when done.
    """

    def _check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise BackupCancelledError("Database backup cancelled")

    _check_cancelled()
    if not db_path.is_file():
        raise BackupSourceMissingError(f"Database file not found: {db_path.name}")

    try:
        footprint = _source_footprint_bytes(db_path)
    except FileNotFoundError as exc:
        raise BackupSourceMissingError(
            f"Database file not found: {db_path.name}"
        ) from exc

    required_bytes = _required_free_bytes(footprint)
    base_dir = _choose_work_root(
        db_path, temp_root=temp_root, required_bytes=required_bytes
    )

    try:
        work_dir = Path(tempfile.mkdtemp(prefix="db-backup-", dir=str(base_dir)))
    except OSError as exc:
        if _is_disk_full_error(exc):
            raise BackupStorageError(
                f"Disk space exhausted creating backup staging directory: {exc}"
            ) from exc
        raise

    release_lock: Callable[[], None] | None = None
    work_dir_id: tuple[int, int] | None = None
    work_dir_fd: int | None = None
    archive_read_fd: int | None = None
    try:
        work_dir_fd = os.open(work_dir, DIR_OPEN_FLAGS)
        work_dir_st = os.fstat(work_dir_fd)
        if work_dir_st.st_uid != os.geteuid():
            raise BackupStagingError("Backup staging directory owner mismatch")
        work_dir_id = (work_dir_st.st_dev, work_dir_st.st_ino)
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
        started = time.monotonic()
        src_uri = f"{db_path.resolve().as_uri()}?mode=rw"

        busy_since: float | None = None

        def _backup_progress(status: int, _remaining: int, _total: int) -> None:
            nonlocal busy_since
            _check_cancelled()
            # Bound a continuous BUSY/LOCKED streak (any progress resets the window) so a persistently locked source cannot livelock src.backup().
            if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                now = time.monotonic()
                if busy_since is None:
                    busy_since = now
                if now - busy_since >= _SQLITE_CONNECT_TIMEOUT_SECONDS:
                    raise sqlite3.OperationalError("database is locked")
            else:
                busy_since = None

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
                        if not db_path.is_file():
                            raise BackupSourceMissingError(
                                f"Database file not found: {db_path.name}"
                            ) from exc
                        raise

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

            compressor = zstd.ZstdCompressor()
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
        if work_dir_id is not None:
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
