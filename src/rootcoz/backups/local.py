"""Local filesystem backup destination plugin (``local``).

Storage-agnostic: works identically against an OpenShift PVC, NFS mount,
Docker volume, host bind mount, or plain local directory.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar

from rootcoz import get_child_logger
from rootcoz.backups.base import (
    BackupConfigError,
    BackupDestination,
    BackupDestinationError,
    BackupEntry,
    BackupNotFoundError,
    BackupProbeResult,
    is_valid_backup_filename,
    parse_backup_timestamp,
)

if TYPE_CHECKING:
    from rootcoz.config import Settings

logger = get_child_logger(__name__)

_COPY_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_OWNER_MARKER_FILENAME = ".rootcoz-backup-owner"

# Strict regexes for staging/probe files created by LocalBackupDestination.
# cleanup_abandoned() ONLY unlinks regular files matching one of these two
# patterns and never touches completed archives or unrelated files.
_ORPHAN_PART_RE = re.compile(
    r"^\.rootcoz-results-\d{8}T\d{6}Z(?:-[0-9a-f]{4,8})?\.db\.gz\.[0-9a-f]{12}\.part$"
)
_ORPHAN_PROBE_RE = re.compile(r"^\.rootcoz-probe-[0-9a-f]{16}\.tmp$")

# Process-wide tracker of staging/probe filenames currently active in-flight so
# concurrent cleanup_abandoned() calls never unlink a live write or probe.
_active_staging_lock = threading.Lock()
_active_staging_files: set[tuple[int, int, str]] = set()


def _try_flock_exclusive(fd: int) -> bool:
    """Attempt a non-blocking exclusive advisory flock on *fd*; return False if busy."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX platforms
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return False
        raise
    return True


_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_READ_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
_FILE_WRITE_EXCL_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def validate_local_backup_dir_syntax(raw_path: str) -> str:
    """Validate syntax of a configured local backup directory path (zero filesystem I/O).

    Returns the normalized path string (stripped; trailing slash trimmed except
    for root). Empty string is returned as ``""`` so callers that allow an unset
    path (e.g. while scheduled backups are disabled) can distinguish empty vs
    malformed.
    """
    cleaned = (raw_path or "").strip()
    if not cleaned:
        return ""
    if "\x00" in cleaned:
        raise BackupConfigError(
            "db_backup_dir must not contain null bytes",
            reason="invalid_path",
        )
    path = Path(cleaned)
    if not path.is_absolute():
        raise BackupConfigError(
            "db_backup_dir must be an absolute directory path",
            reason="relative_path",
        )
    if ".." in path.parts:
        raise BackupConfigError(
            "db_backup_dir must not contain '..' path traversal components",
            reason="path_traversal",
        )
    return os.path.normpath(cleaned)


class LocalBackupDestination(BackupDestination):
    """Store verified ``.db.gz`` backups in any mounted or local directory."""

    name: ClassVar[str] = "local"
    display_name: ClassVar[str] = "Local directory"
    settings_fields: ClassVar[tuple[str, ...]] = ("db_backup_dir",)
    sensitive_settings: ClassVar[tuple[str, ...]] = ()
    restart_required_settings: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        backup_dir: str,
        *,
        db_path: Path | None = None,
        installation_id: str | None = None,
    ) -> None:
        self.raw_backup_dir = (backup_dir or "").strip()
        self.db_path = db_path
        self.installation_id = (installation_id or "").strip() or None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        db_path: Path | None = None,
        overrides: dict[str, Any] | None = None,
        installation_id: str | None = None,
    ) -> LocalBackupDestination:
        raw_dir = settings.db_backup_dir
        if (
            overrides
            and "db_backup_dir" in overrides
            and overrides["db_backup_dir"] is not None
        ):
            raw_dir = str(overrides["db_backup_dir"])
        return cls(
            backup_dir=raw_dir,
            db_path=db_path,
            installation_id=installation_id,
        )

    def _target_path(self) -> Path:
        normalized = validate_local_backup_dir_syntax(self.raw_backup_dir)
        if not normalized:
            raise BackupConfigError(
                "db_backup_dir is required for the 'local' backup destination",
                reason="missing_backup_dir",
            )
        return Path(normalized)

    def validate_config(self) -> None:
        """Pure syntax validation only (never performs filesystem syscalls)."""
        target = self._target_path()
        if self.db_path is not None and os.path.normpath(
            str(target)
        ) == os.path.normpath(str(self.db_path)):
            raise BackupConfigError(
                "db_backup_dir must not point to the live SQLite database file",
                reason="live_db_target",
            )

    def _check_not_live_db_fd(self, dir_fd: int) -> None:
        """Verify opened *dir_fd* is not the live SQLite DB inode (runs on I/O worker)."""
        if self.db_path is None:
            return
        try:
            db_st = os.lstat(self.db_path)
            dir_st = os.fstat(dir_fd)
        except OSError:
            return
        if (dir_st.st_dev, dir_st.st_ino) == (db_st.st_dev, db_st.st_ino):
            raise BackupConfigError(
                "db_backup_dir must not point to the live SQLite database file",
                reason="live_db_target",
            )

    def _verify_or_claim_owner(self, dir_fd: int, *, allow_claim: bool) -> None:
        """Ensure *dir_fd* is not owned by a different RootCoz installation.

        When ``installation_id`` is set, writes ``.rootcoz-backup-owner`` once on
        first probe/store so two installations sharing a filesystem cannot delete
        or expose each other's archives while preserving the canonical filename
        pattern.
        """
        if not self.installation_id:
            return
        try:
            marker_fd = os.open(_OWNER_MARKER_FILENAME, _FILE_READ_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            if not allow_claim:
                return
            try:
                claim_fd = os.open(
                    _OWNER_MARKER_FILENAME,
                    _FILE_WRITE_EXCL_FLAGS,
                    0o600,
                    dir_fd=dir_fd,
                )
            except FileExistsError:
                # Race: another call claimed it first — re-verify.
                self._verify_or_claim_owner(dir_fd, allow_claim=False)
                return
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed to write backup ownership marker: {exc}",
                    reason="not_writable",
                ) from exc
            try:
                os.write(claim_fd, (self.installation_id + "\n").encode("utf-8"))
                os.fsync(claim_fd)
            finally:
                with contextlib.suppress(OSError):
                    os.close(claim_fd)
            return
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise BackupConfigError(
                    "Backup directory ownership marker must not be a symlink",
                    reason="symlink_target",
                ) from exc
            raise BackupDestinationError(
                f"Cannot read backup directory ownership marker: {exc}",
                reason="open_dir_failed",
            ) from exc

        try:
            st = os.fstat(marker_fd)
            if not stat.S_ISREG(st.st_mode):
                raise BackupConfigError(
                    "Backup directory ownership marker is not a regular file",
                    reason="directory_owner_mismatch",
                )
            with os.fdopen(marker_fd, "r", encoding="utf-8") as fh:
                marker_fd = -1
                recorded = fh.read(256).strip()
        finally:
            if marker_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(marker_fd)

        if recorded and recorded != self.installation_id:
            raise BackupConfigError(
                "Backup directory is owned by another RootCoz installation; "
                "configure a dedicated directory per installation",
                reason="directory_owner_mismatch",
            )

    def _open_dir_fd(self, *, create: bool) -> int | None:
        """Open the target directory component-by-component with ``O_DIRECTORY | O_NOFOLLOW``.

        Walking from ``/`` without following symlinks on any component ensures
        neither the target directory nor any ancestor can be redirected via a
        symlink. Returns ``None`` when ``create=False`` and any component is absent.
        """
        self.validate_config()
        target = self._target_path()
        parts = [p for p in target.parts if p not in ("", "/")]

        try:
            cur_fd = os.open("/", _DIR_OPEN_FLAGS)
        except OSError as exc:
            raise BackupDestinationError(
                f"Cannot open root directory: {exc}",
                reason="open_dir_failed",
            ) from exc

        try:
            for idx, part in enumerate(parts):
                is_leaf = idx == len(parts) - 1
                try:
                    next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                except FileNotFoundError:
                    if not create:
                        return None
                    try:
                        os.mkdir(part, 0o750, dir_fd=cur_fd)
                    except FileExistsError:
                        pass
                    except OSError as mk_exc:
                        raise BackupDestinationError(
                            f"Failed to create backup directory: {mk_exc}",
                            reason="mkdir_failed",
                        ) from mk_exc
                    try:
                        next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                    except OSError as open_exc:
                        if open_exc.errno == errno.ELOOP:
                            raise BackupConfigError(
                                "db_backup_dir must not traverse or target a symlink",
                                reason="symlink_target",
                            ) from open_exc
                        if open_exc.errno == errno.ENOTDIR:
                            raise BackupConfigError(
                                "db_backup_dir exists but is not a directory",
                                reason="not_a_directory",
                            ) from open_exc
                        raise BackupDestinationError(
                            f"Cannot open backup directory: {open_exc}",
                            reason="open_dir_failed",
                        ) from open_exc
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise BackupConfigError(
                            "db_backup_dir must not traverse or target a symlink",
                            reason="symlink_target",
                        ) from exc
                    if exc.errno == errno.ENOTDIR:
                        # POSIX allows open(symlink, O_DIRECTORY | O_NOFOLLOW) to
                        # return either ELOOP or ENOTDIR depending on kernel/fs.
                        try:
                            part_st = os.lstat(part, dir_fd=cur_fd)
                        except OSError:
                            part_st = None
                        if part_st is not None and stat.S_ISLNK(part_st.st_mode):
                            raise BackupConfigError(
                                "db_backup_dir must not traverse or target a symlink",
                                reason="symlink_target",
                            ) from exc
                        # If the leaf matches the live DB file, surface the specific reason.
                        if is_leaf and self.db_path is not None:
                            try:
                                if os.path.samefile(target, self.db_path):
                                    raise BackupConfigError(
                                        "db_backup_dir must not point to the live SQLite database file",
                                        reason="live_db_target",
                                    ) from exc
                            except OSError:
                                pass
                        raise BackupConfigError(
                            "db_backup_dir exists but is not a directory",
                            reason="not_a_directory",
                        ) from exc
                    raise BackupDestinationError(
                        f"Cannot open backup directory: {exc}",
                        reason="open_dir_failed",
                    ) from exc

                os.close(cur_fd)
                cur_fd = next_fd

            st = os.fstat(cur_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise BackupConfigError(
                    "db_backup_dir is not a directory",
                    reason="not_a_directory",
                )
            self._check_not_live_db_fd(cur_fd)
            result_fd = cur_fd
            cur_fd = -1
            return result_fd
        finally:
            if cur_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(cur_fd)

    def _entry_from_stat(self, filename: str, st: os.stat_result) -> BackupEntry:
        parsed_ts = parse_backup_timestamp(filename)
        created_dt = (
            parsed_ts
            if parsed_ts is not None
            else datetime.fromtimestamp(st.st_mtime, tz=UTC)
        )
        return BackupEntry(
            filename=filename,
            size_bytes=int(st.st_size),
            created_at=created_dt.isoformat(),
            destination=self.name,
        )

    def probe(self) -> BackupProbeResult:
        dir_fd = self._open_dir_fd(create=True)
        assert dir_fd is not None
        probe_name = f".rootcoz-probe-{secrets.token_hex(8)}.tmp"
        dir_st = os.fstat(dir_fd)
        active_key = (dir_st.st_dev, dir_st.st_ino, probe_name)
        with _active_staging_lock:
            _active_staging_files.add(active_key)
        try:
            self._verify_or_claim_owner(dir_fd, allow_claim=False)
            try:
                probe_fd = os.open(
                    probe_name, _FILE_WRITE_EXCL_FLAGS, 0o600, dir_fd=dir_fd
                )
            except OSError as exc:
                raise BackupDestinationError(
                    f"Backup directory is not writable: {exc}",
                    reason="not_writable",
                ) from exc
            try:
                _try_flock_exclusive(probe_fd)
                os.write(probe_fd, b"rootcoz-probe\n")
                os.fsync(probe_fd)
                with contextlib.suppress(OSError):
                    os.unlink(probe_name, dir_fd=dir_fd)
            finally:
                with contextlib.suppress(OSError):
                    os.close(probe_fd)

            entries = self._list_from_dir_fd(dir_fd)
            total_bytes = sum(e.size_bytes for e in entries)
            return BackupProbeResult(
                ok=True,
                destination=self.name,
                detail=f"Directory is reachable and writable ({len(entries)} existing backup(s)).",
                writable=True,
                stored_count=len(entries),
                stored_bytes=total_bytes,
            )
        finally:
            with _active_staging_lock:
                _active_staging_files.discard(active_key)
            with contextlib.suppress(OSError):
                os.close(dir_fd)

    def store(self, archive_path: Path, filename: str) -> BackupEntry:
        if not is_valid_backup_filename(filename):
            raise BackupConfigError(
                f"Invalid backup filename: {filename!r}",
                reason="invalid_filename",
            )
        dir_fd = self._open_dir_fd(create=True)
        assert dir_fd is not None
        part_name = f".{filename}.{secrets.token_hex(6)}.part"
        dir_st = os.fstat(dir_fd)
        active_key = (dir_st.st_dev, dir_st.st_ino, part_name)
        published = False
        with _active_staging_lock:
            _active_staging_files.add(active_key)
        try:
            self._verify_or_claim_owner(dir_fd, allow_claim=True)
            try:
                part_fd = os.open(
                    part_name, _FILE_WRITE_EXCL_FLAGS, 0o600, dir_fd=dir_fd
                )
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed to create staging file in backup directory: {exc}",
                    reason="create_part_failed",
                ) from exc

            try:
                _try_flock_exclusive(part_fd)
                with (
                    archive_path.open("rb") as src_fh,
                    os.fdopen(part_fd, "wb") as dst_fh,
                ):
                    part_fd = -1  # ownership transferred to dst_fh
                    while chunk := src_fh.read(_COPY_CHUNK_BYTES):
                        dst_fh.write(chunk)
                    dst_fh.flush()
                    os.fsync(dst_fh.fileno())

                    # Atomic no-clobber publish while still holding the flock on
                    # part_fd so another server process cannot reclaim part_name
                    # between fsync and publication.
                    try:
                        os.link(
                            part_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd
                        )
                        published = True
                        with contextlib.suppress(OSError):
                            os.unlink(part_name, dir_fd=dir_fd)
                    except FileExistsError as exc:
                        raise BackupDestinationError(
                            f"Backup archive already exists: {filename}",
                            reason="filename_exists",
                        ) from exc
                    except OSError as exc:
                        if exc.errno in (
                            errno.EPERM,
                            errno.EOPNOTSUPP,
                            errno.ENOSYS,
                            errno.EXDEV,
                        ):
                            try:
                                os.lstat(filename, dir_fd=dir_fd)
                            except FileNotFoundError:
                                pass
                            else:
                                raise BackupDestinationError(
                                    f"Backup archive already exists: {filename}",
                                    reason="filename_exists",
                                ) from None
                            try:
                                os.replace(
                                    part_name,
                                    filename,
                                    src_dir_fd=dir_fd,
                                    dst_dir_fd=dir_fd,
                                )
                                published = True
                            except OSError as rep_exc:
                                raise BackupDestinationError(
                                    f"Failed to finalize backup archive atomically: {rep_exc}",
                                    reason="rename_failed",
                                ) from rep_exc
                        else:
                            raise BackupDestinationError(
                                f"Failed to finalize backup archive atomically: {exc}",
                                reason="rename_failed",
                            ) from exc
            except BackupDestinationError:
                raise
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed while writing backup archive: {exc}",
                    reason="write_failed",
                ) from exc
            finally:
                if part_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(part_fd)

            with contextlib.suppress(OSError):
                os.fsync(dir_fd)

            st = os.lstat(filename, dir_fd=dir_fd)
            return self._entry_from_stat(filename, st)
        finally:
            if not published:
                with contextlib.suppress(OSError):
                    os.unlink(part_name, dir_fd=dir_fd)
            with _active_staging_lock:
                _active_staging_files.discard(active_key)
            with contextlib.suppress(OSError):
                os.close(dir_fd)

    def cleanup_abandoned(self) -> int:
        """Safely unlink orphaned ``.part`` / ``.tmp`` staging files left by a prior crash.

        Never touches completed backup archives, unrelated files, symlinks,
        directories, or any file currently tracked as active in-flight in this
        process.
        """
        dir_fd = self._open_dir_fd(create=False)
        if dir_fd is None:
            return 0
        removed = 0
        try:
            self._verify_or_claim_owner(dir_fd, allow_claim=False)
            dir_st = os.fstat(dir_fd)
            dir_id = (dir_st.st_dev, dir_st.st_ino)
            try:
                names = os.listdir(dir_fd)
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed to list backup directory during crash recovery: {exc}",
                    reason="list_failed",
                ) from exc

            for name in names:
                if not (
                    _ORPHAN_PART_RE.fullmatch(name) or _ORPHAN_PROBE_RE.fullmatch(name)
                ):
                    continue
                active_key = (dir_id[0], dir_id[1], name)
                with _active_staging_lock:
                    if active_key in _active_staging_files:
                        continue
                try:
                    cand_fd = os.open(name, _FILE_READ_FLAGS, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    continue
                try:
                    st = os.fstat(cand_fd)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    # Acquire non-blocking exclusive flock so a staging file held
                    # open by another live server process is never unlinked.
                    if not _try_flock_exclusive(cand_fd):
                        continue
                    with _active_staging_lock:
                        if active_key in _active_staging_files:
                            continue
                        try:
                            cur_st = os.lstat(name, dir_fd=dir_fd)
                        except OSError:
                            continue
                        if (cur_st.st_dev, cur_st.st_ino) != (st.st_dev, st.st_ino):
                            continue
                        try:
                            os.unlink(name, dir_fd=dir_fd)
                            removed += 1
                        except FileNotFoundError:
                            continue
                        except OSError as exc:
                            logger.warning(
                                "Failed to remove orphaned backup staging file %s: %s",
                                name,
                                exc,
                            )
                finally:
                    with contextlib.suppress(OSError):
                        os.close(cand_fd)
            if removed:
                logger.info(
                    "Backup destination '%s': reclaimed %d abandoned staging/probe file(s)",
                    self.name,
                    removed,
                )
            return removed
        finally:
            with contextlib.suppress(OSError):
                os.close(dir_fd)

    def _list_from_dir_fd(self, dir_fd: int) -> list[BackupEntry]:
        entries: list[BackupEntry] = []
        try:
            names = os.listdir(dir_fd)
        except OSError as exc:
            raise BackupDestinationError(
                f"Failed to list backup directory: {exc}",
                reason="list_failed",
            ) from exc

        for name in names:
            if not is_valid_backup_filename(name):
                continue
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            entries.append(self._entry_from_stat(name, st))

        entries.sort(key=lambda e: e.filename, reverse=True)
        return entries

    def list_backups(self) -> list[BackupEntry]:
        dir_fd = self._open_dir_fd(create=False)
        if dir_fd is None:
            return []
        try:
            self._verify_or_claim_owner(dir_fd, allow_claim=False)
            return self._list_from_dir_fd(dir_fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(dir_fd)

    def open_backup(self, filename: str) -> tuple[BinaryIO, BackupEntry]:
        if not is_valid_backup_filename(filename):
            raise BackupNotFoundError(
                f"Backup file not found: {filename!r}",
                reason="invalid_filename",
            )
        dir_fd = self._open_dir_fd(create=False)
        if dir_fd is None:
            raise BackupNotFoundError(
                f"Backup file not found: {filename}",
                reason="not_found",
            )
        try:
            self._verify_or_claim_owner(dir_fd, allow_claim=False)
            try:
                file_fd = os.open(filename, _FILE_READ_FLAGS, dir_fd=dir_fd)
            except FileNotFoundError:
                raise BackupNotFoundError(
                    f"Backup file not found: {filename}",
                    reason="not_found",
                ) from None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise BackupNotFoundError(
                        f"Backup file not found: {filename}",
                        reason="symlink_rejected",
                    ) from exc
                raise BackupDestinationError(
                    f"Failed to open backup file: {exc}",
                    reason="open_failed",
                ) from exc

            try:
                st = os.fstat(file_fd)
                if not stat.S_ISREG(st.st_mode):
                    raise BackupNotFoundError(
                        f"Backup file not found: {filename}",
                        reason="not_regular_file",
                    )
                entry = self._entry_from_stat(filename, st)
                stream = os.fdopen(file_fd, "rb")
                file_fd = -1
                return stream, entry
            finally:
                if file_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(file_fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(dir_fd)

    def delete_backup(self, filename: str) -> bool:
        if not is_valid_backup_filename(filename):
            raise BackupNotFoundError(
                f"Backup file not found: {filename!r}",
                reason="invalid_filename",
            )
        dir_fd = self._open_dir_fd(create=False)
        if dir_fd is None:
            raise BackupNotFoundError(
                f"Backup file not found: {filename}",
                reason="not_found",
            )
        try:
            self._verify_or_claim_owner(dir_fd, allow_claim=False)
            try:
                st = os.lstat(filename, dir_fd=dir_fd)
            except FileNotFoundError:
                raise BackupNotFoundError(
                    f"Backup file not found: {filename}",
                    reason="not_found",
                ) from None
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed to inspect backup file: {exc}",
                    reason="stat_failed",
                ) from exc

            if not stat.S_ISREG(st.st_mode):
                raise BackupNotFoundError(
                    f"Backup file not found: {filename}",
                    reason="not_regular_file",
                )
            try:
                os.unlink(filename, dir_fd=dir_fd)
            except FileNotFoundError:
                raise BackupNotFoundError(
                    f"Backup file not found: {filename}",
                    reason="not_found",
                ) from None
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed to delete backup file: {exc}",
                    reason="delete_failed",
                ) from exc
            return True
        finally:
            with contextlib.suppress(OSError):
                os.close(dir_fd)
