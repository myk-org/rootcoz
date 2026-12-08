"""Consistent, zstd-compressed SQLite database backup creation and single-flight guard."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import os
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from compression import zstd
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from rootcoz import get_child_logger
from rootcoz.temp_paths import DeleteResult, delete_tree, rootcoz_temp_base

logger = get_child_logger(__name__)

_COMPRESS_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_MIN_FREE_HEADROOM_BYTES = 16 * 1024 * 1024  # 16 MiB safety floor
_BACKUP_PAGES_PER_STEP = 1000
_BACKUP_SLEEP_SECONDS = 0.05
_SQLITE_CONNECT_TIMEOUT_SECONDS = 60.0
_STAGING_LOCK_FILENAME = ".rootcoz-db-backup-staging.lock"

_backup_lock = threading.Lock()


class BackupCancelledError(RuntimeError):
    """Raised when an in-progress database backup is cancelled."""


class BackupStorageError(OSError):
    """Raised when no writable staging directory has enough free disk space."""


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

    def cleanup(self) -> None:
        """Idempotently remove the staging directory and its contents."""
        _cleanup_staging_dir(self.work_dir, self._release_lock)


def try_acquire_backup_slot() -> bool:
    """Claim the single-flight backup slot without blocking.

    Returns ``True`` if acquired, ``False`` if another backup is already active.
    """
    return _backup_lock.acquire(blocking=False)


def release_backup_slot() -> None:
    """Release the single-flight backup slot."""
    with contextlib.suppress(RuntimeError):
        _backup_lock.release()


def default_backup_filename(now: datetime | None = None) -> str:
    """Build the canonical UTC timestamped archive filename."""
    ts = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"rootcoz-results-{ts}.db.zst"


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
    rdonly_flag = getattr(os, "ST_RDONLY", 0)
    uid = os.getuid()

    for candidate, is_primary in candidates:
        try:
            try:
                lstat_res = os.lstat(candidate)
            except FileNotFoundError:
                if not is_primary:
                    logger.debug(
                        "Skipping backup work root %s: directory does not exist",
                        candidate,
                    )
                    continue
                candidate.mkdir(parents=True, mode=0o700, exist_ok=True)
                lstat_res = os.lstat(candidate)
        except OSError as exc:
            logger.debug("Skipping backup work root %s: %s", candidate, exc)
            continue

        if stat.S_ISLNK(lstat_res.st_mode):
            logger.debug("Skipping backup work root %s: symlink", candidate)
            continue
        if not stat.S_ISDIR(lstat_res.st_mode):
            logger.debug("Skipping backup work root %s: not a directory", candidate)
            continue
        if is_primary and lstat_res.st_uid != uid:
            logger.debug(
                "Skipping primary backup work root %s: uid %d != %d",
                candidate,
                lstat_res.st_uid,
                uid,
            )
            continue

        try:
            resolved = candidate.resolve()
        except OSError as exc:
            logger.debug("Skipping backup work root %s: %s", candidate, exc)
            continue
        if resolved in seen:
            continue
        seen.add(resolved)

        if not os.access(candidate, os.W_OK | os.X_OK):
            logger.debug("Skipping backup work root %s: not writable", candidate)
            continue
        try:
            vfs = os.statvfs(candidate)
        except OSError as exc:
            logger.debug(
                "Skipping backup work root %s: statvfs failed: %s", candidate, exc
            )
            continue
        if rdonly_flag and (vfs.f_flag & rdonly_flag):
            logger.debug(
                "Skipping backup work root %s: read-only filesystem", candidate
            )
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

    available = max(best_free, 0)
    raise BackupStorageError(
        f"Insufficient free disk space for database backup "
        f"(required {required_bytes} bytes, available {available} bytes)"
    )


def _unlink_sqlite_files(snap_path: Path) -> None:
    """Remove the intermediate snapshot and any SQLite sidecar files."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{snap_path}{suffix}").unlink(missing_ok=True)


def _make_fd_closer(fd: int) -> Callable[[], None]:
    """Return an idempotent, thread-safe callback that closes *fd* once."""
    closed = False
    fd_lock = threading.Lock()

    def _close() -> None:
        nonlocal closed
        with fd_lock:
            if closed:
                return
            closed = True
            with contextlib.suppress(OSError):
                os.close(fd)

    return _close


def _cleanup_staging_dir(
    work_dir: Path, release_lock: Callable[[], None] | None
) -> DeleteResult:
    """Remove staging payloads while locked, release lock, then delete *work_dir*.

    Releasing the lock before unlinking the lock marker avoids NFS ``.nfs*``
    silly-rename files that would keep *work_dir* non-empty during ``rmdir``.
    If any payload entry fails to delete, the lock marker is left intact so
    ``reclaim_abandoned_backups`` can retry cleanup on a later startup.
    """
    dir_open_flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    payload_failed = 0
    payload_entries = 0
    payload_bytes = 0
    try:
        try:
            dir_fd = os.open(work_dir, dir_open_flags)
        except FileNotFoundError:
            return DeleteResult(0, 0)
        except OSError as exc:
            payload_failed += 1
            logger.warning(
                "Failed to open staging directory %s for cleanup: %s",
                work_dir,
                exc,
            )
            dir_fd = -1
        if dir_fd >= 0:
            try:
                try:
                    with os.scandir(dir_fd) as entries:
                        names = [
                            entry.name
                            for entry in entries
                            if entry.name != _STAGING_LOCK_FILENAME
                        ]
                except FileNotFoundError:
                    return DeleteResult(0, 0)
                except OSError as exc:
                    payload_failed += 1
                    logger.warning(
                        "Failed to scan staging directory %s for cleanup: %s",
                        work_dir,
                        exc,
                    )
                    names = []
                for name in names:
                    try:
                        child_st = os.lstat(name, dir_fd=dir_fd)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        payload_failed += 1
                        logger.warning(
                            "Failed to stat staging entry %s/%s during cleanup: %s",
                            work_dir,
                            name,
                            exc,
                        )
                        continue
                    if stat.S_ISDIR(child_st.st_mode):
                        sub = delete_tree(work_dir / name)
                        payload_bytes += sub.nbytes
                        payload_entries += sub.entries
                        payload_failed += sub.failed
                    else:
                        try:
                            os.unlink(name, dir_fd=dir_fd)
                        except FileNotFoundError:
                            continue
                        except OSError as exc:
                            payload_failed += 1
                            logger.warning(
                                "Failed to unlink staging entry %s/%s during cleanup: %s",
                                work_dir,
                                name,
                                exc,
                            )
                        else:
                            payload_entries += 1
                            payload_bytes += child_st.st_size
            finally:
                with contextlib.suppress(OSError):
                    os.close(dir_fd)
    finally:
        if release_lock is not None:
            release_lock()
    if payload_failed > 0:
        logger.warning(
            "Staging cleanup left %d undeleted payload item(s) in %s; "
            "keeping %s for later reclaim",
            payload_failed,
            work_dir,
            _STAGING_LOCK_FILENAME,
        )
        return DeleteResult(
            nbytes=payload_bytes,
            entries=payload_entries,
            failed=payload_failed,
        )
    final = delete_tree(work_dir)
    return DeleteResult(
        nbytes=payload_bytes + final.nbytes,
        entries=payload_entries + final.entries,
        failed=final.failed,
    )


def reclaim_abandoned_backups(
    roots: Iterable[Path],
    *,
    older_than: float | None = None,
) -> tuple[int, int]:
    """Sweep leftover ``db-backup-*`` staging directories left by crashed processes.

    Only non-symlink directories whose name starts with ``db-backup-`` under
    non-symlink root directories, containing an unlocked non-symlink regular
    staging lock marker file, are removed. Directories missing the marker
    (e.g. operator-created folders) or currently locked by an active worker are
    skipped without counting toward *seen*. When *older_than* is given,
    directories modified at or after that epoch timestamp are skipped. Returns
    ``(reclaimed, seen)``: the number of directories fully removed and the
    number of eligible directories attempted.
    """
    seen_roots: set[Path] = set()
    reclaimed = 0
    seen = 0
    dir_open_flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    lock_open_flags = (
        os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    for root in roots:
        try:
            root_st = os.lstat(root)
        except OSError:
            continue
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            continue
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen_roots:
            continue
        seen_roots.add(resolved)
        try:
            entries = sorted(root.iterdir())
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning(
                "Startup reclaim: cannot list %s for abandoned database backups",
                root,
                exc_info=True,
            )
            continue
        for entry in entries:
            if not entry.name.startswith("db-backup-"):
                continue
            try:
                entry_fd = os.open(entry, dir_open_flags)
            except OSError:
                continue
            close_lock: Callable[[], None] | None = None
            try:
                try:
                    st = os.fstat(entry_fd)
                except OSError:
                    continue
                if older_than is not None and st.st_mtime >= older_than:
                    continue
                try:
                    pre_lock_st = os.lstat(_STAGING_LOCK_FILENAME, dir_fd=entry_fd)
                except OSError:
                    continue
                if not stat.S_ISREG(pre_lock_st.st_mode):
                    continue
                try:
                    lock_fd = os.open(
                        _STAGING_LOCK_FILENAME, lock_open_flags, dir_fd=entry_fd
                    )
                except OSError:
                    continue
                close_lock = _make_fd_closer(lock_fd)
                try:
                    lock_st = os.fstat(lock_fd)
                except OSError:
                    continue
                if not stat.S_ISREG(lock_st.st_mode):
                    continue
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if isinstance(exc, BlockingIOError) or exc.errno in (
                        errno.EAGAIN,
                        errno.EWOULDBLOCK,
                    ):
                        continue
                    logger.debug(
                        "Startup reclaim: flock failed on %s: %s",
                        entry,
                        exc,
                    )
                    continue
                try:
                    cur_st = os.lstat(entry)
                except OSError:
                    continue
                if (
                    cur_st.st_ino != st.st_ino
                    or cur_st.st_dev != st.st_dev
                    or stat.S_ISLNK(cur_st.st_mode)
                    or not stat.S_ISDIR(cur_st.st_mode)
                ):
                    continue
                if older_than is not None and cur_st.st_mtime >= older_than:
                    continue
                with contextlib.suppress(OSError):
                    os.close(entry_fd)
                entry_fd = -1
                seen += 1
                result = _cleanup_staging_dir(entry, close_lock)
                if result.failed == 0:
                    reclaimed += 1
            finally:
                if close_lock is not None:
                    close_lock()
                if entry_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(entry_fd)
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
    try:
        os.chmod(work_dir, 0o700)
        lock_path = work_dir / _STAGING_LOCK_FILENAME
        lock_fd = os.open(
            lock_path,
            os.O_RDWR
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        release_lock = _make_fd_closer(lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        snap_path = work_dir / "snapshot.db"
        src_uri = f"{db_path.resolve().as_uri()}?mode=rw"

        def _backup_progress(_status: int, _remaining: int, _total: int) -> None:
            _check_cancelled()

        with contextlib.ExitStack() as stack:
            dst = stack.enter_context(
                contextlib.closing(sqlite3.connect(str(snap_path)))
            )
            with contextlib.ExitStack() as src_stack:
                try:
                    src = src_stack.enter_context(
                        contextlib.closing(
                            sqlite3.connect(
                                src_uri,
                                uri=True,
                                timeout=_SQLITE_CONNECT_TIMEOUT_SECONDS,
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

                # Pin a WAL read snapshot so concurrent commits do not restart the
                # stepped backup in a livelock while still allowing writers through.
                journal_mode_row = src.execute("PRAGMA journal_mode").fetchone()
                if journal_mode_row and str(journal_mode_row[0]).lower() == "wal":

                    def _rollback_src() -> None:
                        if src.in_transaction:
                            with contextlib.suppress(sqlite3.Error):
                                src.execute("ROLLBACK")

                    src_stack.callback(_rollback_src)
                    src.execute("BEGIN DEFERRED")
                    src.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()

                src.backup(
                    dst,
                    pages=_BACKUP_PAGES_PER_STEP,
                    progress=_backup_progress if cancel_event is not None else None,
                    sleep=_BACKUP_SLEEP_SECONDS,
                )

            _check_cancelled()
            check_rows = dst.execute("PRAGMA quick_check").fetchall()
            if check_rows != [("ok",)]:
                issues = "; ".join(
                    str(row[0]) if row else repr(row) for row in check_rows
                )
                raise BackupIntegrityError(
                    f"Database backup integrity check failed "
                    f"({len(check_rows)} issue(s)): {issues}"
                )

        uncompressed_bytes = snap_path.stat().st_size
        filename = default_backup_filename()
        archive_path = work_dir / filename

        compressor = zstd.ZstdCompressor()
        hasher = hashlib.sha256()
        compressed_bytes = 0

        with snap_path.open("rb") as src_fh:
            out_fd = os.open(
                archive_path,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                dst_fh = os.fdopen(out_fd, "wb")
            except BaseException:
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

        _unlink_sqlite_files(snap_path)
        duration_seconds = time.monotonic() - started

        logger.info(
            "Database backup created: filename=%s uncompressed=%d compressed=%d duration=%.2fs",
            filename,
            uncompressed_bytes,
            compressed_bytes,
            duration_seconds,
        )
        return DatabaseBackupArtifact(
            work_dir=work_dir,
            archive_path=archive_path,
            filename=filename,
            uncompressed_bytes=uncompressed_bytes,
            compressed_bytes=compressed_bytes,
            sha256=hasher.hexdigest(),
            duration_seconds=duration_seconds,
            _release_lock=release_lock,
        )
    except BaseException as exc:
        _cleanup_staging_dir(work_dir, release_lock)
        if _is_disk_full_error(exc) and not isinstance(exc, BackupStorageError):
            raise BackupStorageError(
                f"Disk space exhausted during database backup: {exc}"
            ) from exc
        raise
