"""Local filesystem backup destination plugin (``local``).

Storage-agnostic: works identically against an OpenShift PVC, NFS mount,
Docker volume, host bind mount, or plain local directory.
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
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
    """Validate syntax of a configured local backup directory path (without touching disk).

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
    # Normalize redundant slashes without resolving symlinks (we check lstat later).
    normalized = os.path.normpath(cleaned)
    return normalized


class LocalBackupDestination(BackupDestination):
    """Store verified ``.db.gz`` backups in any mounted or local directory."""

    name: ClassVar[str] = "local"
    display_name: ClassVar[str] = "Local directory"
    settings_fields: ClassVar[tuple[str, ...]] = ("db_backup_dir",)
    sensitive_settings: ClassVar[tuple[str, ...]] = ()
    restart_required_settings: ClassVar[tuple[str, ...]] = ()

    def __init__(self, backup_dir: str, *, db_path: Path | None = None) -> None:
        self.raw_backup_dir = (backup_dir or "").strip()
        self.db_path = db_path

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        db_path: Path | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> LocalBackupDestination:
        raw_dir = settings.db_backup_dir
        if (
            overrides
            and "db_backup_dir" in overrides
            and overrides["db_backup_dir"] is not None
        ):
            raw_dir = str(overrides["db_backup_dir"])
        return cls(backup_dir=raw_dir, db_path=db_path)

    def _target_path(self) -> Path:
        normalized = validate_local_backup_dir_syntax(self.raw_backup_dir)
        if not normalized:
            raise BackupConfigError(
                "db_backup_dir is required for the 'local' backup destination",
                reason="missing_backup_dir",
            )
        return Path(normalized)

    def _reject_live_db_target(self, target: Path) -> None:
        if self.db_path is None:
            return
        db_candidates = {self.db_path}
        with contextlib.suppress(OSError):
            db_candidates.add(self.db_path.resolve())
        for candidate in db_candidates:
            if target == candidate:
                raise BackupConfigError(
                    "db_backup_dir must not point to the live SQLite database file",
                    reason="live_db_target",
                )
        try:
            if (
                target.exists()
                and self.db_path.exists()
                and os.path.samefile(target, self.db_path)
            ):
                raise BackupConfigError(
                    "db_backup_dir must not point to the live SQLite database file",
                    reason="live_db_target",
                )
        except OSError:
            pass

    def validate_config(self) -> None:
        target = self._target_path()
        self._reject_live_db_target(target)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            # Directory does not exist yet — allowed; store/probe will create it.
            return
        except OSError as exc:
            raise BackupDestinationError(
                f"Cannot inspect backup directory: {exc}",
                reason="stat_failed",
            ) from exc

        if stat.S_ISLNK(st.st_mode):
            raise BackupConfigError(
                "db_backup_dir must not be a symlink",
                reason="symlink_target",
            )
        if not stat.S_ISDIR(st.st_mode):
            raise BackupConfigError(
                "db_backup_dir exists but is not a directory",
                reason="not_a_directory",
            )

    def _open_dir_fd(self, *, create: bool) -> int | None:
        """Open the validated target directory with ``O_DIRECTORY | O_NOFOLLOW``.

        Returns ``None`` when ``create=False`` and the directory does not exist.
        """
        self.validate_config()
        target = self._target_path()
        if create:
            try:
                os.makedirs(target, mode=0o750, exist_ok=True)
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed to create backup directory: {exc}",
                    reason="mkdir_failed",
                ) from exc
        try:
            dir_fd = os.open(target, _DIR_OPEN_FLAGS)
        except FileNotFoundError:
            if not create:
                return None
            raise BackupDestinationError(
                "Backup directory disappeared before open",
                reason="dir_missing",
            ) from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise BackupConfigError(
                    "db_backup_dir must not be a symlink",
                    reason="symlink_target",
                ) from exc
            if exc.errno == errno.ENOTDIR:
                raise BackupConfigError(
                    "db_backup_dir exists but is not a directory",
                    reason="not_a_directory",
                ) from exc
            raise BackupDestinationError(
                f"Cannot open backup directory: {exc}",
                reason="open_dir_failed",
            ) from exc

        try:
            st = os.fstat(dir_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise BackupConfigError(
                    "db_backup_dir is not a directory",
                    reason="not_a_directory",
                )
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(dir_fd)
            raise
        return dir_fd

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
        try:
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
                os.write(probe_fd, b"rootcoz-probe\n")
                os.fsync(probe_fd)
            finally:
                with contextlib.suppress(OSError):
                    os.close(probe_fd)
                with contextlib.suppress(OSError):
                    os.unlink(probe_name, dir_fd=dir_fd)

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
        replaced = False
        try:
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
                with (
                    archive_path.open("rb") as src_fh,
                    os.fdopen(part_fd, "wb") as dst_fh,
                ):
                    part_fd = -1  # ownership transferred to dst_fh
                    while chunk := src_fh.read(_COPY_CHUNK_BYTES):
                        dst_fh.write(chunk)
                    dst_fh.flush()
                    os.fsync(dst_fh.fileno())
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed while writing backup archive: {exc}",
                    reason="write_failed",
                ) from exc
            finally:
                if part_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(part_fd)

            try:
                os.replace(part_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                replaced = True
            except OSError as exc:
                raise BackupDestinationError(
                    f"Failed to finalize backup archive atomically: {exc}",
                    reason="rename_failed",
                ) from exc

            with contextlib.suppress(OSError):
                os.fsync(dir_fd)

            st = os.lstat(filename, dir_fd=dir_fd)
            return self._entry_from_stat(filename, st)
        finally:
            if not replaced:
                with contextlib.suppress(OSError):
                    os.unlink(part_name, dir_fd=dir_fd)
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

        # Filenames embed YYYYMMDDTHHMMSSZ so reverse lexicographical order is newest-first.
        entries.sort(key=lambda e: e.filename, reverse=True)
        return entries

    def list_backups(self) -> list[BackupEntry]:
        dir_fd = self._open_dir_fd(create=False)
        if dir_fd is None:
            return []
        try:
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
