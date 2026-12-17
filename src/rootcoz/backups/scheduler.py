"""Destination-agnostic scheduled database backup engine.

Implements two-phase execution:
1. Build and ``PRAGMA quick_check``-verify the ``.db.gz`` archive locally via
   :func:`rootcoz.db_backup.create_compressed_db_backup` (and its single-flight
   slot), then immediately release the backup slot so slow or wedged mounts
   never hold a SQLite WAL lock.
2. Store the verified archive through the active :class:`BackupDestination`
   plugin on the dedicated bounded I/O executor with a hard timeout, then prune
   oldest backups **only after** the new backup succeeds.
"""

from __future__ import annotations

import asyncio
import sqlite3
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
    parse_schedule_time,
    run_destination_io,
)
from rootcoz.backups.registry import get_destination, get_destination_class
from rootcoz.config import get_settings
from rootcoz.monitoring import dispatch_alert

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

    if mode == "hourly":
        interval_hours = max(1, int(settings.db_backup_interval_hours))
        if last_dt is not None:
            return last_dt + timedelta(hours=interval_hours)
        # Deterministic wall-clock boundary on the N-hour UTC grid so repeated
        # status queries stay stable and the first run does not fire instantly
        # while the operator is still finishing settings edits.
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
    failure alert on transition, and return a ``failure`` result (the caller
    can inspect ``result.status`` / ``result.error_reason``).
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
        timeout_seconds = float(cfg.db_backup_io_timeout_seconds)

        async def _finish_failure(error_msg: str, error_reason: str) -> BackupRunResult:
            finished_iso = now_fn().astimezone(UTC).isoformat()
            duration = time.monotonic() - started_mono
            should_alert = not was_alerting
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

        # Validate destination config BEFORE acquiring the SQLite backup slot.
        try:
            destination = get_destination(dest_name, cfg, db_path=target_db)
            destination.validate_config()
        except (BackupConfigError, BackupDestinationError) as exc:
            logger.warning(
                "Database backup configuration invalid for destination '%s': %s",
                dest_name,
                exc,
            )
            return await _finish_failure(str(exc), exc.reason)

        # Phase 1: create & PRAGMA quick_check-verify compressed local snapshot.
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

        artifact: db_backup.DatabaseBackupArtifact | None = None
        try:
            artifact = await asyncio.to_thread(
                db_backup.create_compressed_db_backup, target_db
            )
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
        finally:
            # Release the SQLite single-flight slot BEFORE Phase 2 I/O so a slow
            # or wedged destination mount never blocks SQLite or on-demand exports.
            db_backup.release_backup_slot()

        # Phase 2: deliver verified archive to destination plugin, then prune.
        try:
            stored_entry = await run_destination_io(
                destination.store,
                artifact.archive_path,
                artifact.filename,
                timeout=timeout_seconds,
                is_write=True,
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
                # Never prune the archive we just wrote even under clock skew.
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

            finished_iso = now_fn().astimezone(UTC).isoformat()
            duration = time.monotonic() - started_mono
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
    """Assemble the complete backup schedule + last-run status payload (never does destination I/O)."""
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
    next_dt = compute_next_run(
        cfg,
        now=now_utc,
        last_scheduled_run_at=state.get("last_scheduled_run_at"),
    )

    payload: dict[str, Any] = {
        "enabled": bool(cfg.db_backup_schedule_enabled),
        "destination": dest_name,
        "destination_display_name": display_name,
        "destination_configured": configured,
        "destination_config_error": config_error,
        "schedule_mode": cfg.db_backup_schedule_mode,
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


async def run_backup_scheduler(
    *,
    poll_seconds: float = _SCHEDULER_POLL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    runner: Callable[..., Awaitable[BackupRunResult]] = run_backup_once,
    audit_fn: Callable[..., Awaitable[Any]] | None = None,
) -> None:
    """Background loop that checks settings every *poll_seconds* and runs due backups.

    Spawned unconditionally at app startup (just like ``run_health_monitor``) so
    enabling or reconfiguring scheduled backups in Server Settings takes effect
    at runtime with no restart required.
    """
    was_enabled: bool | None = None
    armed_signature: tuple[Any, ...] | None = None
    armed_next_due: datetime | None = None
    logger.debug(
        "DB backup scheduler loop running (settings poll every %.0fs)",
        poll_seconds,
    )
    while True:
        try:
            settings = get_settings()
            if not settings.db_backup_schedule_enabled:
                if was_enabled is not False:
                    logger.debug("Scheduled DB backups disabled")
                was_enabled = False
                armed_signature = None
                armed_next_due = None
            else:
                if was_enabled is not True:
                    logger.info(
                        "Scheduled DB backups enabled (destination=%s mode=%s)",
                        settings.db_backup_destination,
                        settings.db_backup_schedule_mode,
                    )
                was_enabled = True
                now_utc = now_fn().astimezone(UTC)
                state = await storage.get_db_backup_state()
                last_scheduled = state.get("last_scheduled_run_at")
                sig = (
                    settings.db_backup_schedule_mode,
                    int(settings.db_backup_interval_hours),
                    int(settings.db_backup_interval_days),
                    settings.db_backup_schedule_weekday,
                    settings.db_backup_schedule_time,
                )
                if last_scheduled is not None:
                    armed_signature = None
                    armed_next_due = None
                    next_due = compute_next_run(
                        settings,
                        now=now_utc,
                        last_scheduled_run_at=last_scheduled,
                    )
                else:
                    # Before the first scheduled run is persisted, pin the computed
                    # initial deadline so crossing it triggers rather than rolling
                    # forward to the following period.
                    if armed_next_due is None or armed_signature != sig:
                        armed_signature = sig
                        armed_next_due = compute_next_run(
                            settings, now=now_utc, last_scheduled_run_at=None
                        )
                    next_due = armed_next_due
                if next_due is not None and now_utc >= next_due:
                    result = await runner(
                        trigger="scheduled",
                        actor=storage.AI_SYSTEM_USERNAME,
                        settings=settings,
                        audit_fn=audit_fn,
                    )
                    if result.status != "skipped":
                        armed_next_due = None
                        armed_signature = None
            await sleep(poll_seconds)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("DB backup scheduler tick failed; continuing", exc_info=True)
            await sleep(poll_seconds)
