"""Pluggable database backup destination contract, types, and isolated I/O runner.

Adding a new backup destination (for example ``s3`` or ``gdrive``) requires only
a subclass of :class:`BackupDestination` in ``src/rootcoz/backups/`` and a
registration entry in :mod:`rootcoz.backups.registry`. Settings metadata,
scheduler cadence, retention pruning, metrics, alerts, and routes consume this
contract without destination-specific branches.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import re
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar, Literal

if TYPE_CHECKING:
    from rootcoz.config import Settings

#: Canonical filename pattern created by ``db_backup.create_compressed_db_backup``.
#: All listing, downloading, deleting, and retention pruning are strictly scoped
#: to this pattern so unrelated files in a shared directory are never touched.
BACKUP_FILENAME_RE = re.compile(r"^rootcoz-results-\d{8}T\d{6}Z\.db\.gz$")

#: Supported structured schedule cadences (no raw cron syntax).
SCHEDULE_MODES: tuple[str, ...] = ("minutes", "hourly", "daily", "weekly")

#: Supported UTC weekdays for weekly backups.
SCHEDULE_WEEKDAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

#: Weekday string -> ``datetime.weekday()`` integer (Monday = 0 .. Sunday = 6).
WEEKDAY_TO_INDEX: dict[str, int] = {
    day: idx for idx, day in enumerate(SCHEDULE_WEEKDAYS)
}

#: Strict ``HH:MM`` 24-hour UTC time-of-day pattern.
SCHEDULE_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

# Separate bounded executors for destination writes vs reads/probes/downloads so
# an active upload cannot starve concurrent reads or chunked downloads, while a
# wedged hard-mounted NFS syscall still stays isolated from asyncio's default pool.
_WRITE_MAX_WORKERS = 1
_READ_MAX_WORKERS = 4
_io_lock = threading.Lock()
_write_executor: concurrent.futures.ThreadPoolExecutor | None = None
_read_executor: concurrent.futures.ThreadPoolExecutor | None = None
_read_in_flight_count = 0
_write_in_flight = False


class BackupConfigError(ValueError):
    """Raised when a backup destination or schedule configuration is invalid."""

    def __init__(self, message: str, *, reason: str = "invalid_config") -> None:
        super().__init__(message)
        self.reason = reason


class BackupDestinationError(RuntimeError):
    """Raised when a backup destination operation fails."""

    def __init__(self, message: str, *, reason: str = "destination_error") -> None:
        super().__init__(message)
        self.reason = reason


class BackupDestinationTimeoutError(BackupDestinationError):
    """Raised when a destination I/O call exceeds the configured hard timeout."""

    def __init__(self, message: str, *, reason: str = "io_timeout") -> None:
        super().__init__(message, reason=reason)


class BackupNotFoundError(BackupDestinationError):
    """Raised when a requested backup file does not exist or is out of scope."""

    def __init__(self, message: str, *, reason: str = "not_found") -> None:
        super().__init__(message, reason=reason)


class BackupInProgressError(RuntimeError):
    """Raised when a backup run or destination write is already in flight."""

    def __init__(self, message: str, *, reason: str = "backup_in_progress") -> None:
        super().__init__(message)
        self.reason = reason


def is_valid_backup_filename(filename: str) -> bool:
    """Return True iff *filename* matches RootCoz's strict backup filename pattern."""
    return isinstance(filename, str) and bool(BACKUP_FILENAME_RE.fullmatch(filename))


def parse_backup_timestamp(filename: str) -> datetime | None:
    """Parse the UTC timestamp embedded in a valid backup filename, or ``None``."""
    if not is_valid_backup_filename(filename):
        return None
    stamp = filename[len("rootcoz-results-") : -len(".db.gz")]
    try:
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def parse_schedule_time(value: str) -> tuple[int, int]:
    """Parse ``HH:MM`` (24-hour UTC) into ``(hour, minute)`` or raise ``ValueError``."""
    cleaned = (value or "").strip()
    if not SCHEDULE_TIME_RE.fullmatch(cleaned):
        raise ValueError(
            f"db_backup_schedule_time must be in 24-hour HH:MM UTC format (got {value!r})"
        )
    hour_str, minute_str = cleaned.split(":", 1)
    return int(hour_str), int(minute_str)


def normalize_schedule_mode(value: object, *, allow_empty_default: bool = False) -> str:
    """Single-source validator/normalizer for ``db_backup_schedule_mode``."""
    cleaned = str(value).strip().lower() if value is not None else ""
    if not cleaned and allow_empty_default:
        return "daily"
    if cleaned not in SCHEDULE_MODES:
        raise ValueError(
            f"db_backup_schedule_mode must be one of {', '.join(SCHEDULE_MODES)} (got {value!r})"
        )
    return cleaned


def normalize_schedule_weekday(
    value: object, *, allow_empty_default: bool = False
) -> str:
    """Single-source validator/normalizer for ``db_backup_schedule_weekday``."""
    cleaned = str(value).strip().lower() if value is not None else ""
    if not cleaned and allow_empty_default:
        return "sun"
    if cleaned not in SCHEDULE_WEEKDAYS:
        raise ValueError(
            "db_backup_schedule_weekday must be one of "
            f"{', '.join(SCHEDULE_WEEKDAYS)} (got {value!r})"
        )
    return cleaned


def normalize_schedule_time(value: object, *, allow_empty_default: bool = False) -> str:
    """Single-source validator/normalizer for ``db_backup_schedule_time``."""
    cleaned = str(value).strip() if value is not None else ""
    if not cleaned and allow_empty_default:
        return "02:00"
    parse_schedule_time(cleaned)
    return cleaned


@dataclass(frozen=True, slots=True)
class BackupEntry:
    """Metadata for one verified backup archive stored at a destination."""

    filename: str
    size_bytes: int
    created_at: str
    destination: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "created_at": self.created_at,
            "destination": self.destination,
        }


@dataclass(frozen=True, slots=True)
class BackupProbeResult:
    """Outcome of probing a backup destination for reachability and writability."""

    ok: bool
    destination: str
    detail: str
    writable: bool = True
    stored_count: int | None = None
    stored_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "destination": self.destination,
            "detail": self.detail,
            "writable": self.writable,
            "stored_count": self.stored_count,
            "stored_bytes": self.stored_bytes,
        }


@dataclass(frozen=True, slots=True)
class BackupRunResult:
    """Outcome of one scheduled or manual database backup execution."""

    status: Literal["success", "failure", "skipped"]
    trigger: Literal["scheduled", "manual"]
    destination: str
    started_at: str
    finished_at: str
    duration_seconds: float
    filename: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    pruned_filenames: tuple[str, ...] = ()
    stored_count: int | None = None
    stored_bytes: int | None = None
    error: str | None = None
    error_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "trigger": self.trigger,
            "destination": self.destination,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": round(self.duration_seconds, 3),
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "pruned_filenames": list(self.pruned_filenames),
            "pruned_count": len(self.pruned_filenames),
            "stored_count": self.stored_count,
            "stored_bytes": self.stored_bytes,
            "error": self.error,
            "error_reason": self.error_reason,
        }


class BackupDestination(ABC):
    """Abstract contract for one pluggable database backup destination.

    Subclasses declare their configuration fields via class attributes so
    ``settings_registry.py`` derives Server Settings metadata automatically.
    ``validate_config()`` MUST remain pure (no filesystem or network I/O) so it
    can be called safely on the event loop; I/O validation belongs inside
    ``probe()``, ``store()``, ``list_backups()``, ``open_backup()``, and
    ``delete_backup()``.
    """

    name: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    settings_fields: ClassVar[tuple[str, ...]] = ()
    sensitive_settings: ClassVar[tuple[str, ...]] = ()
    restart_required_settings: ClassVar[tuple[str, ...]] = ()

    @classmethod
    @abstractmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        db_path: Path | None = None,
        overrides: dict[str, Any] | None = None,
        installation_id: str | None = None,
    ) -> BackupDestination:
        """Build a destination instance from effective *settings* and optional *overrides*."""

    @abstractmethod
    def validate_config(self) -> None:
        """Validate configuration syntax purely (zero I/O); raise :class:`BackupConfigError` if invalid."""

    @abstractmethod
    def probe(self) -> BackupProbeResult:
        """Verify destination reachability and writability."""

    @abstractmethod
    def store(self, archive_path: Path, filename: str) -> BackupEntry:
        """Store verified *archive_path* under *filename* atomically without clobbering."""

    @abstractmethod
    def list_backups(self) -> list[BackupEntry]:
        """List RootCoz-owned backups newest-first."""

    @abstractmethod
    def open_backup(self, filename: str) -> tuple[BinaryIO, BackupEntry]:
        """Open a stored backup stream for reading; caller must close the stream."""

    @abstractmethod
    def delete_backup(self, filename: str) -> bool:
        """Delete one RootCoz-owned backup; raise :class:`BackupNotFoundError` if absent."""

    def cleanup_abandoned(self) -> int:
        """Remove orphaned staging/probe artifacts left behind by a prior crash.

        Returns the count of abandoned files removed. Destinations without
        staging files inherit this no-op returning ``0``.
        """
        return 0


def _get_write_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _write_executor
    with _io_lock:
        if _write_executor is None:
            _write_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=_WRITE_MAX_WORKERS,
                thread_name_prefix="rootcoz-backup-write",
            )
        return _write_executor


def _get_read_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _read_executor
    with _io_lock:
        if _read_executor is None:
            _read_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=_READ_MAX_WORKERS,
                thread_name_prefix="rootcoz-backup-read",
            )
        return _read_executor


def is_destination_write_in_flight() -> bool:
    """Return True if a backup destination write is currently executing or wedged."""
    with _io_lock:
        return _write_in_flight


def is_destination_io_busy() -> bool:
    """Return True if any backup-I/O worker (read or write) is currently running or wedged."""
    with _io_lock:
        return _write_in_flight or _read_in_flight_count > 0


async def wait_for_destination_io(poll: float = 0.05) -> None:
    """Block until no backup-I/O worker is running. The caller sets the time limit."""
    while is_destination_io_busy():
        await asyncio.sleep(poll)


def shutdown_io_executor() -> None:
    """Shut down the dedicated backup-I/O executors without blocking on wedged threads."""
    global _write_executor, _read_executor
    with _io_lock:
        w_exec = _write_executor
        r_exec = _read_executor
        _write_executor = None
        _read_executor = None
    if w_exec is not None:
        w_exec.shutdown(wait=False, cancel_futures=True)
    if r_exec is not None:
        r_exec.shutdown(wait=False, cancel_futures=True)


async def run_destination_io[T](
    func: Callable[..., T],
    *args: Any,
    timeout: float,
    is_write: bool = False,
    **kwargs: Any,
) -> T:
    """Run blocking destination I/O on a dedicated bounded executor with a hard timeout.

    Writes and reads use separate bounded pools so an active upload never starves
    concurrent reads or downloads. If a previous thread is wedged (for example on
    a hard-mounted NFS share), the in-flight counters remain held until that thread
    actually exits so subsequent requests fail fast without hanging the event loop.
    """
    global _read_in_flight_count, _write_in_flight

    with _io_lock:
        if is_write:
            if _write_in_flight:
                raise BackupInProgressError(
                    "A previous backup destination write is still in progress or timed out.",
                    reason="write_in_flight",
                )
            _write_in_flight = True
        else:
            if _read_in_flight_count >= _READ_MAX_WORKERS:
                raise BackupDestinationTimeoutError(
                    "Backup destination read workers are busy (previous operation still in flight).",
                    reason="io_saturated",
                )
            _read_in_flight_count += 1

    def _release_slot(_done: object = None) -> None:
        global _read_in_flight_count, _write_in_flight
        with _io_lock:
            if is_write:
                _write_in_flight = False
            else:
                _read_in_flight_count = max(0, _read_in_flight_count - 1)

    executor = _get_write_executor() if is_write else _get_read_executor()
    try:
        future = executor.submit(func, *args, **kwargs)
    except Exception:
        _release_slot()
        raise
    # On the future, not inside the worker: a job that is cancelled while it is still
    # queued never runs, and would hold its slot until the next restart (#914).
    future.add_done_callback(_release_slot)

    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)
    except TimeoutError as exc:
        raise BackupDestinationTimeoutError(
            f"Backup destination I/O timed out after {timeout:.0f}s",
            reason="io_timeout",
        ) from exc
