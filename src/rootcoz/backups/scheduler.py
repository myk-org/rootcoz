"""Destination-agnostic scheduled database backup engine.

Implements two-phase execution:
1. Build and ``PRAGMA quick_check``-verify the ``.db.gz`` archive locally via
   :func:`rootcoz.db_backup.create_compressed_db_backup` (and its single-flight
   slot), releasing the slot inside the snapshot worker thread once Phase 1
   completes so slow or wedged mounts never hold a SQLite WAL lock and
   cancellation cannot release the slot prematurely.
2. Store the verified archive through the active :class:`BackupDestination`
   plugin on the dedicated bounded I/O executor with a hard timeout, then prune
   oldest backups **only after** the new backup succeeds.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from rootcoz import db_backup, get_child_logger, storage
from rootcoz.backups.base import (
    WEEKDAY_TO_INDEX,
    BackupConfigError,
    BackupDestinationError,
    BackupDestinationTimeoutError,
    BackupInProgressError,
    BackupRunResult,
    is_destination_write_in_flight,
    parse_backup_timestamp,
    parse_schedule_time,
    run_destination_io,
)
from rootcoz.backups.registry import get_destination, get_destination_class
from rootcoz.config import get_settings
from rootcoz.monitoring import dispatch_alert
from rootcoz.utils import default_backup_filename

if TYPE_CHECKING:
    from rootcoz.config import Settings

logger = get_child_logger(__name__)

# How often the background scheduler wakes up to re-read runtime settings and
# check whether a scheduled backup is due.
_SCHEDULER_POLL_SECONDS = 15.0

# Serializes full backup executions inside this process.
_run_lock = asyncio.Lock()


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _schedule_signature(settings: Settings) -> str:
    return json.dumps(
        {
            "mode": (settings.db_backup_schedule_mode or "daily").strip().lower(),
            "interval_minutes": int(settings.db_backup_interval_minutes),
            "interval_hours": int(settings.db_backup_interval_hours),
            "interval_days": int(settings.db_backup_interval_days),
            "weekday": (settings.db_backup_schedule_weekday or "sun").strip().lower(),
            "time": (settings.db_backup_schedule_time or "02:00").strip(),
        },
        sort_keys=True,
    )


def compute_next_run(
    settings: Settings,
    *,
    now: datetime | None = None,
    last_scheduled_run_at: datetime | str | None = None,
) -> datetime | None:
    """Compute the next scheduled UTC run time from structured settings.

    Returns ``None`` when ``db_backup_schedule_enabled`` is ``False``.
    The computation is deterministic for a given ``now`` and ``last_scheduled_run_at``
    so repeated UI/status polls do not slide the preview timestamp forward.
    """
    if not settings.db_backup_schedule_enabled:
        return None

    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    last_dt = (
        _parse_iso_utc(last_scheduled_run_at)
        if isinstance(last_scheduled_run_at, str)
        else (last_scheduled_run_at.astimezone(UTC) if last_scheduled_run_at else None)
    )
    mode = (settings.db_backup_schedule_mode or "daily").strip().lower()

    if mode == "minutes":
        interval_minutes = max(1, int(settings.db_backup_interval_minutes))
        if last_dt is not None:
            return last_dt + timedelta(minutes=interval_minutes)
        epoch_minute = int(now_utc.timestamp() // 60)
        next_epoch_minute = ((epoch_minute // interval_minutes) + 1) * interval_minutes
        return datetime.fromtimestamp(next_epoch_minute * 60, tz=UTC)

    if mode == "hourly":
        interval_hours = max(1, int(settings.db_backup_interval_hours))
        if last_dt is not None:
            return last_dt + timedelta(hours=interval_hours)
        epoch_hour = int(now_utc.timestamp() // 3600)
        next_epoch_hour = ((epoch_hour // interval_hours) + 1) * interval_hours
        return datetime.fromtimestamp(next_epoch_hour * 3600, tz=UTC)

    hour, minute = parse_schedule_time(settings.db_backup_schedule_time)

    if mode == "daily":
        interval_days = max(1, int(settings.db_backup_interval_days))
        if last_dt is not None:
            target_date = last_dt.date() + timedelta(days=interval_days)
            return datetime(
                target_date.year,
                target_date.month,
                target_date.day,
                hour,
                minute,
                tzinfo=UTC,
            )
        today_slot = datetime(
            now_utc.year, now_utc.month, now_utc.day, hour, minute, tzinfo=UTC
        )
        return today_slot if today_slot > now_utc else today_slot + timedelta(days=1)

    if mode == "weekly":
        weekday_key = (settings.db_backup_schedule_weekday or "sun").strip().lower()
        target_wd = WEEKDAY_TO_INDEX.get(weekday_key, 6)
        anchor = last_dt if last_dt is not None else now_utc
        days_ahead = (target_wd - anchor.weekday()) % 7
        candidate = datetime(
            anchor.year, anchor.month, anchor.day, hour, minute, tzinfo=UTC
        ) + timedelta(days=days_ahead)
        if candidate <= anchor:
            candidate += timedelta(days=7)
        return candidate

    return None


async def _dispatch_backup_alert(
    *,
    firing: bool,
    destination: str,
    detail: str,
    filename: str | None = None,
) -> None:
    """Notify admins once on failure and once on recovery via configured channels."""
    if firing:
        event_type = "db_backup_failed"
        subject = "[rootcoz Alert] Scheduled database backup failed"
        message = (
            f"RootCoz database backup to destination '{destination}' failed: {detail}"
        )
    else:
        event_type = "db_backup_recovered"
        subject = "[rootcoz Resolved] Scheduled database backup recovered"
        file_note = f" ({filename})" if filename else ""
        message = f"RootCoz database backup to destination '{destination}' recovered{file_note}."

    await dispatch_alert(
        event_type,
        message,
        subject=subject,
        bypass_throttle=True,
    )

    # Best-effort Web Push to subscribed admins when VAPID is configured.
    try:
        from rootcoz.notifications import send_admin_alert_notifications

        settings = get_settings()
        vapid_key = (settings.vapid_private_key or "").strip()
        if vapid_key and settings.vapid_claim_email:
            await send_admin_alert_notifications(
                title=subject.replace("[rootcoz Alert] ", "").replace(
                    "[rootcoz Resolved] ", ""
                ),
                body=message,
                vapid_private_key=vapid_key,
                vapid_claim_email=settings.vapid_claim_email,
                public_base_url=settings.public_base_url or None,
                path="/admin/settings",
            )
    except Exception:
        logger.debug("Backup Web Push notification failed", exc_info=True)


async def _store_without_clobber(
    destination: Any,
    archive_path: Path,
    base_filename: str,
    *,
    timeout_seconds: float,
) -> Any:
    """Store *archive_path* using *base_filename*, advancing +1s if a same-second file exists."""
    candidate = base_filename
    base_dt = parse_backup_timestamp(base_filename) or datetime.now(UTC)
    for offset in range(5):
        if offset > 0:
            candidate = default_backup_filename(base_dt + timedelta(seconds=offset))
        try:
            return await run_destination_io(
                destination.store,
                archive_path,
                candidate,
                timeout=timeout_seconds,
                is_write=True,
            )
        except BackupDestinationError as exc:
            if exc.reason == "filename_exists" and offset < 4:
                continue
            raise
    raise BackupDestinationError(
        "Unable to allocate unique backup filename after retries",
        reason="filename_exists",
    )


async def run_backup_once(
    *,
    trigger: Literal["scheduled", "manual"],
    actor: str,
    settings: Settings | None = None,
    db_path: Path | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    audit_fn: Callable[..., Awaitable[Any]] | None = None,
) -> BackupRunResult:
    """Execute one full two-phase backup (snapshot -> store -> retention prune).

    Raises :class:`BackupInProgressError` on overlapping manual triggers;
    overlapping scheduled triggers return a ``skipped`` :class:`BackupRunResult`.
    All other failures persist state, update failure counters, dispatch a
    failure alert on transition, and return a ``failure`` result.
    """
    cfg = settings if settings is not None else get_settings()
    target_db = db_path if db_path is not None else storage.current_db_path()
    dest_name = (cfg.db_backup_destination or "local").strip().lower()
    started_dt = now_fn().astimezone(UTC)
    started_iso = started_dt.isoformat()
    started_mono = time.monotonic()

    if is_destination_write_in_flight() or _run_lock.locked():
        if trigger == "manual":
            raise BackupInProgressError(
                "A database backup is already in progress. Try again shortly."
            )
        logger.warning(
            "Skipping scheduled DB backup: a previous backup or destination write is still in flight"
        )
        return BackupRunResult(
            status="skipped",
            trigger=trigger,
            destination=dest_name,
            started_at=started_iso,
            finished_at=now_fn().astimezone(UTC).isoformat(),
            duration_seconds=time.monotonic() - started_mono,
            error="Previous backup or destination write is still in flight",
            error_reason="overlapping_run",
        )

    async with _run_lock:
        if is_destination_write_in_flight():
            if trigger == "manual":
                raise BackupInProgressError(
                    "A previous backup destination write is still in progress or timed out."
                )
            return BackupRunResult(
                status="skipped",
                trigger=trigger,
                destination=dest_name,
                started_at=started_iso,
                finished_at=now_fn().astimezone(UTC).isoformat(),
                duration_seconds=time.monotonic() - started_mono,
                error="Previous backup destination write is still in flight",
                error_reason="overlapping_run",
            )

        prior_state = await storage.get_db_backup_state()
        was_alerting = bool(prior_state.get("alert_firing"))
        installation_id = await storage.ensure_db_backup_installation_id()
        timeout_seconds = float(cfg.db_backup_io_timeout_seconds)

        async def _finish_failure(error_msg: str, error_reason: str) -> BackupRunResult:
            finished_dt = now_fn().astimezone(UTC)
            finished_iso = finished_dt.isoformat()
            duration = time.monotonic() - started_mono
            should_alert = not was_alerting
            next_due = (
                compute_next_run(
                    cfg,
                    now=finished_dt,
                    last_scheduled_run_at=finished_dt,
                )
                if trigger == "scheduled" and cfg.db_backup_schedule_enabled
                else None
            )
            await storage.record_db_backup_run(
                trigger=trigger,
                destination=dest_name,
                status="failure",
                started_at=started_iso,
                finished_at=finished_iso,
                duration_seconds=duration,
                error=error_msg,
                error_reason=error_reason,
                alert_firing=True,
                next_run_at=next_due.isoformat() if next_due is not None else None,
                schedule_signature=(
                    _schedule_signature(cfg) if trigger == "scheduled" else None
                ),
            )
            if should_alert:
                await _dispatch_backup_alert(
                    firing=True,
                    destination=dest_name,
                    detail=error_msg,
                )
            if trigger == "scheduled":
                await _emit_scheduled_audit(
                    audit_fn=audit_fn,
                    actor=actor,
                    message=f"Scheduled database backup to '{dest_name}' failed ({error_reason})",
                    target_id=target_db.name,
                    outcome="failure",
                    details={
                        "destination": dest_name,
                        "reason": error_reason,
                        "duration_seconds": round(duration, 3),
                    },
                )
            return BackupRunResult(
                status="failure",
                trigger=trigger,
                destination=dest_name,
                started_at=started_iso,
                finished_at=finished_iso,
                duration_seconds=duration,
                error=error_msg,
                error_reason=error_reason,
            )

        # Pure syntax validation BEFORE acquiring the SQLite backup slot (zero I/O).
        try:
            destination = get_destination(
                dest_name,
                cfg,
                db_path=target_db,
                installation_id=installation_id,
            )
            destination.validate_config()
        except (BackupConfigError, BackupDestinationError) as exc:
            logger.warning(
                "Database backup configuration invalid for destination '%s': %s",
                dest_name,
                exc,
            )
            return await _finish_failure(str(exc), exc.reason)

        # Phase 1: create & PRAGMA quick_check-verify compressed local snapshot.
        # Release the single-flight slot inside the worker thread's own finally
        # block so coroutine cancellation can never release the slot while a
        # snapshot thread is still executing.
        if not db_backup.try_acquire_backup_slot():
            if trigger == "manual":
                raise BackupInProgressError(
                    "A database backup is already in progress. Try again shortly."
                )
            logger.warning(
                "Skipping scheduled DB backup: on-demand backup slot is busy"
            )
            return BackupRunResult(
                status="skipped",
                trigger=trigger,
                destination=dest_name,
                started_at=started_iso,
                finished_at=now_fn().astimezone(UTC).isoformat(),
                duration_seconds=time.monotonic() - started_mono,
                error="Another database backup is currently running",
                error_reason="backup_in_progress",
            )

        cancel_event = threading.Event()
        handoff_lock = threading.Lock()
        cancelled_before_handoff = False

        def _phase1_snapshot() -> db_backup.DatabaseBackupArtifact:
            try:
                created = db_backup.create_compressed_db_backup(
                    target_db, cancel_event=cancel_event
                )
            finally:
                db_backup.release_backup_slot()
            with handoff_lock:
                if cancelled_before_handoff or cancel_event.is_set():
                    with contextlib.suppress(OSError):
                        created.cleanup()
                    raise db_backup.BackupCancelledError("Database backup cancelled")
            return created

        artifact: db_backup.DatabaseBackupArtifact | None = None
        try:
            artifact = await asyncio.to_thread(_phase1_snapshot)
        except asyncio.CancelledError:
            with handoff_lock:
                cancelled_before_handoff = True
            cancel_event.set()
            raise
        except (
            db_backup.BackupSourceMissingError,
            db_backup.BackupIntegrityError,
            db_backup.BackupStorageError,
            db_backup.BackupStagingError,
            db_backup.BackupCancelledError,
            OSError,
            sqlite3.Error,
            RuntimeError,
        ) as exc:
            reason = (
                "source_missing"
                if isinstance(exc, db_backup.BackupSourceMissingError)
                else "integrity_failed"
                if isinstance(exc, db_backup.BackupIntegrityError)
                else "storage_full"
                if isinstance(exc, db_backup.BackupStorageError)
                else "staging_error"
                if isinstance(exc, db_backup.BackupStagingError)
                else "snapshot_failed"
            )
            logger.warning("Database backup Phase 1 snapshot failed: %s", exc)
            return await _finish_failure(str(exc), reason)

        # Phase 2: deliver verified archive to destination plugin, then prune.
        try:
            stored_entry = await _store_without_clobber(
                destination,
                artifact.archive_path,
                artifact.filename,
                timeout_seconds=timeout_seconds,
            )

            # Prune oldest backups ONLY after the new backup succeeded.
            pruned: list[str] = []
            stored_count: int | None = None
            stored_bytes: int | None = None
            try:
                all_entries = await run_destination_io(
                    destination.list_backups,
                    timeout=timeout_seconds,
                )
                keep_count = max(1, int(cfg.db_backup_retention_count))
                kept: list[Any] = []
                to_delete: list[Any] = []
                for entry in all_entries:
                    if entry.filename == stored_entry.filename:
                        kept.append(entry)
                for entry in all_entries:
                    if entry.filename == stored_entry.filename:
                        continue
                    if len(kept) < keep_count:
                        kept.append(entry)
                    else:
                        to_delete.append(entry)

                for old_entry in to_delete:
                    try:
                        await run_destination_io(
                            destination.delete_backup,
                            old_entry.filename,
                            timeout=timeout_seconds,
                        )
                        pruned.append(old_entry.filename)
                    except (
                        BackupConfigError,
                        BackupDestinationError,
                        BackupInProgressError,
                        OSError,
                    ) as prune_exc:
                        logger.warning(
                            "Failed to prune old backup %s from '%s': %s",
                            old_entry.filename,
                            dest_name,
                            prune_exc,
                        )
                        kept.append(old_entry)

                stored_count = len(kept)
                stored_bytes = sum(e.size_bytes for e in kept)
            except (
                BackupConfigError,
                BackupDestinationError,
                BackupInProgressError,
                OSError,
            ) as list_exc:
                logger.warning(
                    "Post-backup retention check failed for '%s' (new backup succeeded): %s",
                    dest_name,
                    list_exc,
                )

            finished_dt = now_fn().astimezone(UTC)
            finished_iso = finished_dt.isoformat()
            duration = time.monotonic() - started_mono
            next_due = (
                compute_next_run(
                    cfg,
                    now=finished_dt,
                    last_scheduled_run_at=finished_dt,
                )
                if trigger == "scheduled" and cfg.db_backup_schedule_enabled
                else None
            )
            await storage.record_db_backup_run(
                trigger=trigger,
                destination=dest_name,
                status="success",
                started_at=started_iso,
                finished_at=finished_iso,
                duration_seconds=duration,
                filename=stored_entry.filename,
                size_bytes=stored_entry.size_bytes,
                sha256=artifact.sha256,
                pruned_count=len(pruned),
                stored_count=stored_count,
                stored_bytes=stored_bytes,
                alert_firing=False,
                next_run_at=next_due.isoformat() if next_due is not None else None,
                schedule_signature=(
                    _schedule_signature(cfg) if trigger == "scheduled" else None
                ),
            )

            if was_alerting:
                await _dispatch_backup_alert(
                    firing=False,
                    destination=dest_name,
                    detail="Backup succeeded",
                    filename=stored_entry.filename,
                )

            if trigger == "scheduled":
                await _emit_scheduled_audit(
                    audit_fn=audit_fn,
                    actor=actor,
                    message=(
                        f"Scheduled database backup stored to '{dest_name}': "
                        f"{stored_entry.filename} ({stored_entry.size_bytes} bytes, "
                        f"pruned {len(pruned)})"
                    ),
                    target_id=target_db.name,
                    outcome="success",
                    details={
                        "destination": dest_name,
                        "filename": stored_entry.filename,
                        "size_bytes": stored_entry.size_bytes,
                        "sha256": artifact.sha256,
                        "pruned_count": len(pruned),
                        "duration_seconds": round(duration, 3),
                    },
                )

            logger.info(
                "Database backup stored (%s -> %s): filename=%s size=%d pruned=%d duration=%.2fs",
                trigger,
                dest_name,
                stored_entry.filename,
                stored_entry.size_bytes,
                len(pruned),
                duration,
            )
            return BackupRunResult(
                status="success",
                trigger=trigger,
                destination=dest_name,
                started_at=started_iso,
                finished_at=finished_iso,
                duration_seconds=duration,
                filename=stored_entry.filename,
                size_bytes=stored_entry.size_bytes,
                sha256=artifact.sha256,
                pruned_filenames=tuple(pruned),
                stored_count=stored_count,
                stored_bytes=stored_bytes,
            )
        except BackupDestinationTimeoutError as exc:
            logger.warning(
                "Database backup destination '%s' timed out: %s", dest_name, exc
            )
            return await _finish_failure(str(exc), exc.reason)
        except (BackupConfigError, BackupDestinationError) as exc:
            logger.warning(
                "Database backup destination '%s' failed: %s", dest_name, exc
            )
            return await _finish_failure(str(exc), exc.reason)
        except Exception as exc:
            logger.warning(
                "Unexpected database backup delivery error for '%s': %s",
                dest_name,
                exc,
                exc_info=True,
            )
            return await _finish_failure(str(exc), "unexpected_error")
        finally:
            if artifact is not None:
                artifact.cleanup()


async def build_backup_status(
    *,
    settings: Settings | None = None,
    db_path: Path | None = None,
    now: datetime | None = None,
    include_recent_runs: bool = True,
) -> dict[str, Any]:
    """Assemble the complete backup schedule + last-run status payload (zero destination I/O)."""
    cfg = settings if settings is not None else get_settings()
    target_db = db_path if db_path is not None else storage.current_db_path()
    state = await storage.get_db_backup_state()
    dest_name = (cfg.db_backup_destination or "local").strip().lower()
    dest_cls = get_destination_class(dest_name)
    display_name = (dest_cls.display_name or dest_cls.name) if dest_cls else dest_name

    configured = True
    config_error: str | None = None
    try:
        dest = get_destination(dest_name, cfg, db_path=target_db)
        dest.validate_config()
    except (BackupConfigError, BackupDestinationError) as exc:
        configured = False
        config_error = str(exc)

    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    sig = _schedule_signature(cfg)
    if not cfg.db_backup_schedule_enabled:
        next_dt = None
    elif state.get("schedule_signature") == sig:
        persisted_next = _parse_iso_utc(state.get("next_run_at"))
        if persisted_next is not None:
            next_dt = persisted_next
        else:
            next_dt = compute_next_run(
                cfg,
                now=now_utc,
                last_scheduled_run_at=state.get("last_scheduled_run_at"),
            )
    else:
        # Schedule settings changed (or never armed under this signature):
        # compute a fresh deadline from `now`, never anchored to the old schedule's
        # `last_scheduled_run_at`.
        next_dt = compute_next_run(cfg, now=now_utc, last_scheduled_run_at=None)

    payload: dict[str, Any] = {
        "enabled": bool(cfg.db_backup_schedule_enabled),
        "destination": dest_name,
        "destination_display_name": display_name,
        "destination_configured": configured,
        "destination_config_error": config_error,
        "schedule_mode": cfg.db_backup_schedule_mode,
        "interval_minutes": int(cfg.db_backup_interval_minutes),
        "interval_hours": int(cfg.db_backup_interval_hours),
        "interval_days": int(cfg.db_backup_interval_days),
        "schedule_weekday": cfg.db_backup_schedule_weekday,
        "schedule_time": cfg.db_backup_schedule_time,
        "retention_count": int(cfg.db_backup_retention_count),
        "io_timeout_seconds": int(cfg.db_backup_io_timeout_seconds),
        "next_run_at": next_dt.isoformat() if next_dt is not None else None,
        "in_progress": bool(_run_lock.locked() or is_destination_write_in_flight()),
        "last_run_at": state.get("last_run_at"),
        "last_scheduled_run_at": state.get("last_scheduled_run_at"),
        "last_success_at": state.get("last_success_at"),
        "last_status": state.get("last_status"),
        "last_trigger": state.get("last_trigger"),
        "last_destination": state.get("last_destination"),
        "last_filename": state.get("last_filename"),
        "last_size_bytes": state.get("last_size_bytes"),
        "last_duration_seconds": state.get("last_duration_seconds"),
        "last_error": state.get("last_error"),
        "last_error_reason": state.get("last_error_reason"),
        "consecutive_failures": int(state.get("consecutive_failures") or 0),
        "total_failures": int(state.get("total_failures") or 0),
        "stored_count": state.get("stored_count"),
        "stored_bytes": state.get("stored_bytes"),
        "alert_firing": bool(state.get("alert_firing")),
    }
    if include_recent_runs:
        payload["recent_runs"] = await storage.list_db_backup_runs(limit=10)
    return payload


async def backup_metrics_snapshot() -> dict[str, Any]:
    """Return non-blocking Prometheus metric values from persisted SQLite backup state."""
    state = await storage.get_db_backup_state()
    last_success_dt = _parse_iso_utc(state.get("last_success_at"))
    last_status_str = state.get("last_status")
    last_status_val: int | None = None
    if last_status_str == "success":
        last_status_val = 1
    elif last_status_str == "failure":
        last_status_val = 0

    return {
        "last_success_timestamp_seconds": (
            last_success_dt.timestamp() if last_success_dt is not None else None
        ),
        "last_status": last_status_val,
        "failures_total": int(state.get("total_failures") or 0),
        "stored_count": state.get("stored_count"),
        "stored_bytes": state.get("stored_bytes"),
    }


async def backup_status_block() -> dict[str, Any]:
    """Compact summary block for ``GET /api/admin/server-status``."""
    status = await build_backup_status(include_recent_runs=False)
    return {
        "available": True,
        "enabled": status["enabled"],
        "destination": status["destination"],
        "destination_display_name": status["destination_display_name"],
        "destination_configured": status["destination_configured"],
        "destination_config_error": status["destination_config_error"],
        "schedule_mode": status["schedule_mode"],
        "next_run_at": status["next_run_at"],
        "in_progress": status["in_progress"],
        "last_run_at": status["last_run_at"],
        "last_success_at": status["last_success_at"],
        "last_status": status["last_status"],
        "last_filename": status["last_filename"],
        "last_size_bytes": status["last_size_bytes"],
        "last_error": status["last_error"],
        "consecutive_failures": status["consecutive_failures"],
        "stored_count": status["stored_count"],
        "stored_bytes": status["stored_bytes"],
    }


async def _emit_scheduled_audit(
    *,
    audit_fn: Callable[..., Awaitable[Any]] | None,
    actor: str,
    message: str,
    target_id: str,
    outcome: Literal["success", "failure", "denied"],
    details: dict[str, Any],
) -> None:
    """Record a scheduled-backup audit row via the injected ``record_audit`` hook or storage."""
    if audit_fn is not None:
        await audit_fn(
            action="admin.db_backup_scheduled",
            actor=actor,
            message=message,
            target_type="database",
            target_id=target_id,
            outcome=outcome,
            details=details,
        )
        return
    try:
        await storage.insert_audit_event(
            action="admin.db_backup_scheduled",
            actor=actor,
            actor_role="system",
            is_admin=True,
            target_type="database",
            target_id=target_id,
            outcome=outcome,
            details=details,
        )
    except OSError, sqlite3.Error, RuntimeError:
        logger.debug("Scheduled backup audit write failed", exc_info=True)


async def reclaim_abandoned_destination_files(
    *,
    settings: Settings | None = None,
    db_path: Path | None = None,
) -> int | None:
    """Non-blocking startup/re-init reclaim of orphaned destination staging files.

    Runs ``destination.cleanup_abandoned()`` through the bounded destination-I/O
    executor with a hard timeout and swallows errors so a missing or wedged
    destination can never stall startup or ``/api/health``. Returns the count of
    removed files on success, or ``None`` if reclaim failed or was skipped so
    callers can retry on a later tick.
    """
    cfg = settings if settings is not None else get_settings()
    target_db = db_path if db_path is not None else storage.current_db_path()
    dest_name = (cfg.db_backup_destination or "local").strip().lower()
    try:
        installation_id = await storage.ensure_db_backup_installation_id()
        dest = get_destination(
            dest_name, cfg, db_path=target_db, installation_id=installation_id
        )
        dest.validate_config()
    except BackupConfigError, BackupDestinationError, OSError, sqlite3.Error:
        return None

    try:
        return await run_destination_io(
            dest.cleanup_abandoned,
            timeout=float(cfg.db_backup_io_timeout_seconds),
        )
    except (
        BackupConfigError,
        BackupDestinationError,
        BackupInProgressError,
        OSError,
    ) as exc:
        logger.warning(
            "Abandoned backup staging reclaim skipped for destination '%s': %s",
            dest_name,
            exc,
        )
        return None


async def run_backup_scheduler(
    *,
    poll_seconds: float = _SCHEDULER_POLL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    runner: Callable[..., Awaitable[BackupRunResult]] = run_backup_once,
    audit_fn: Callable[..., Awaitable[Any]] | None = None,
) -> None:
    """Background loop that checks settings every *poll_seconds* and runs due backups.

    Persists armed ``next_run_at`` and ``schedule_signature`` in SQLite so
    restarts retain pending deadlines and schedule edits re-arm cleanly from
    ``now`` rather than anchoring on an obsolete schedule's ``last_scheduled_run_at``.
    """
    was_enabled: bool | None = None
    reclaimed_targets: set[tuple[str, tuple[tuple[str, Any], ...]]] = set()
    logger.debug(
        "DB backup scheduler loop running (settings poll every %.0fs)",
        poll_seconds,
    )
    while True:
        try:
            settings = get_settings()
            sleep_for = poll_seconds
            if not settings.db_backup_schedule_enabled:
                if was_enabled is not False:
                    logger.debug("Scheduled DB backups disabled")
                    with contextlib.suppress(OSError, sqlite3.Error):
                        await storage.set_db_backup_next_run(
                            next_run_at=None, schedule_signature=None
                        )
                was_enabled = False
            else:
                if was_enabled is not True:
                    logger.info(
                        "Scheduled DB backups enabled (destination=%s mode=%s)",
                        settings.db_backup_destination,
                        settings.db_backup_schedule_mode,
                    )
                was_enabled = True
                dest_name = (settings.db_backup_destination or "local").strip().lower()
                dest_cls = get_destination_class(dest_name)
                sensitive_fields = (
                    set(dest_cls.sensitive_settings) if dest_cls else set()
                )
                target_key = (
                    dest_name,
                    tuple(
                        (field, getattr(settings, field, None))
                        for field in (dest_cls.settings_fields if dest_cls else ())
                        if field not in sensitive_fields
                    ),
                )
                if target_key not in reclaimed_targets:
                    reclaimed = await reclaim_abandoned_destination_files(
                        settings=settings
                    )
                    if reclaimed is not None:
                        reclaimed_targets.add(target_key)

                now_utc = now_fn().astimezone(UTC)
                state = await storage.get_db_backup_state()
                sig = _schedule_signature(settings)
                if state.get("schedule_signature") != sig:
                    # Schedule changed (or first time arming this signature):
                    # re-arm fresh from `now` instead of anchoring on old schedule history.
                    next_due = compute_next_run(
                        settings, now=now_utc, last_scheduled_run_at=None
                    )
                    await storage.set_db_backup_next_run(
                        next_run_at=next_due.isoformat()
                        if next_due is not None
                        else None,
                        schedule_signature=sig,
                    )
                else:
                    persisted_next = _parse_iso_utc(state.get("next_run_at"))
                    if persisted_next is not None:
                        next_due = persisted_next
                    else:
                        next_due = compute_next_run(
                            settings,
                            now=now_utc,
                            last_scheduled_run_at=state.get("last_scheduled_run_at"),
                        )
                        if next_due is not None:
                            await storage.set_db_backup_next_run(
                                next_run_at=next_due.isoformat(),
                                schedule_signature=sig,
                            )

                if next_due is not None and now_utc >= next_due:
                    await runner(
                        trigger="scheduled",
                        actor=storage.AI_SYSTEM_USERNAME,
                        settings=settings,
                        audit_fn=audit_fn,
                    )
                elif next_due is not None:
                    # Wake promptly when the next due deadline is sooner than poll_seconds.
                    remaining = (next_due - now_utc).total_seconds()
                    if remaining < poll_seconds:
                        sleep_for = max(1.0, remaining)
            await sleep(sleep_for)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("DB backup scheduler tick failed; continuing", exc_info=True)
            await sleep(poll_seconds)
