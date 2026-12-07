"""Consistent, zstd-compressed SQLite database backup creation and single-flight guard."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import Iterable
from compression import zstd
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from rootcoz import get_child_logger
from rootcoz.temp_paths import delete_tree, rootcoz_temp_base

logger = get_child_logger(__name__)

_COMPRESS_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_MIN_FREE_HEADROOM_BYTES = 16 * 1024 * 1024  # 16 MiB safety floor
_BACKUP_PAGES_PER_STEP = 1000
_BACKUP_SLEEP_SECONDS = 0.05
_SQLITE_CONNECT_TIMEOUT_SECONDS = 60.0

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

    def cleanup(self) -> None:
        """Idempotently remove the staging directory and its contents."""
        delete_tree(self.work_dir)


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


def reclaim_abandoned_backups(
    roots: Iterable[Path],
    *,
    older_than: float | None = None,
) -> tuple[int, int]:
    """Sweep leftover ``db-backup-*`` staging directories left by crashed processes.

    Only non-symlink directories whose name starts with ``db-backup-`` under
    non-symlink root directories are removed. When *older_than* is given,
    directories modified at or after that epoch timestamp are skipped. Returns
    ``(reclaimed, seen)``: the number of directories fully removed and the
    number of eligible directories attempted.
    """
    seen_roots: set[Path] = set()
    reclaimed = 0
    seen = 0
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
                st = os.lstat(entry)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            if older_than is not None and st.st_mtime >= older_than:
                continue
            seen += 1
            result = delete_tree(entry)
            if result.failed == 0:
                reclaimed += 1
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

    try:
        os.chmod(work_dir, 0o700)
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
        )
    except BaseException as exc:
        delete_tree(work_dir)
        if _is_disk_full_error(exc) and not isinstance(exc, BackupStorageError):
            raise BackupStorageError(
                f"Disk space exhausted during database backup: {exc}"
            ) from exc
        raise
