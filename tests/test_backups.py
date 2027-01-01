"""Tests for pluggable scheduled SQLite database backups (Issue #817)."""

from __future__ import annotations

import asyncio
import gzip
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, ClassVar
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import backups, settings_registry, storage
from rootcoz.backups.base import (
    BackupConfigError,
    BackupDestination,
    BackupDestinationTimeoutError,
    BackupEntry,
    BackupInProgressError,
    BackupNotFoundError,
    BackupProbeResult,
    is_valid_backup_filename,
    parse_backup_timestamp,
    parse_schedule_time,
    run_destination_io,
)
from rootcoz.backups.local import (
    LocalBackupDestination,
    validate_local_backup_dir_syntax,
)
from rootcoz.backups.scheduler import (
    compute_next_run,
    run_backup_once,
    run_backup_scheduler,
)
from rootcoz.config import (
    Settings,
    clear_db_settings_cache,
    clear_settings_cache,
)
from rootcoz.main import app

# ---------------------------------------------------------------------------
# Filename & syntax validation (table-driven)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("rootcoz-results-20260417T020000Z.db.gz", True),
        ("rootcoz-results-19991231T235959Z.db.gz", True),
        ("../rootcoz-results-20260417T020000Z.db.gz", False),
        ("sub/rootcoz-results-20260417T020000Z.db.gz", False),
        ("rootcoz-results-20260417T020000Z.db.gz.part", False),
        ("unrelated.txt", False),
        ("results.db", False),
        ("", False),
    ],
)
def test_is_valid_backup_filename(filename: str, expected: bool) -> None:
    assert is_valid_backup_filename(filename) is expected
    parsed = parse_backup_timestamp(filename)
    assert (parsed is not None) is expected


@pytest.mark.parametrize(
    ("raw_time", "expected"),
    [
        ("00:00", (0, 0)),
        ("02:30", (2, 30)),
        ("23:59", (23, 59)),
        ("24:00", None),
        ("2:00", None),
        ("12:60", None),
        ("0 2 * * *", None),
    ],
)
def test_parse_schedule_time(raw_time: str, expected: tuple[int, int] | None) -> None:
    if expected is None:
        with pytest.raises(ValueError):
            parse_schedule_time(raw_time)
    else:
        assert parse_schedule_time(raw_time) == expected


@pytest.mark.parametrize(
    ("raw_path", "valid"),
    [
        ("", True),
        ("/var/backups/rootcoz", True),
        ("/mnt/nfs/backups/", True),
        ("relative/path", False),
        ("/var/backups/../escape", False),
        ("/var/backups/\x00bad", False),
    ],
)
def test_validate_local_backup_dir_syntax(raw_path: str, valid: bool) -> None:
    if valid:
        normalized = validate_local_backup_dir_syntax(raw_path)
        assert isinstance(normalized, str)
    else:
        with pytest.raises(BackupConfigError):
            validate_local_backup_dir_syntax(raw_path)


# ---------------------------------------------------------------------------
# LocalBackupDestination safety & atomic operations
# ---------------------------------------------------------------------------


def test_local_destination_rejects_symlink_parent_file_owner_and_live_db(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "results.db"
    db_file.write_bytes(b"sqlite")
    real_dir = tmp_path / "real_backups"
    real_dir.mkdir()
    symlink_dir = tmp_path / "link_backups"
    symlink_dir.symlink_to(real_dir)
    parent_link_child = symlink_dir / "nested"
    regular_file = tmp_path / "not_a_dir"
    regular_file.write_text("hi")

    # Syntax-only validation rejects empty & lexical live DB without touching disk.
    for bad_path, expected_reason in [
        ("", "missing_backup_dir"),
        (str(db_file), "live_db_target"),
    ]:
        dest = LocalBackupDestination(bad_path, db_path=db_file)
        with pytest.raises(BackupConfigError) as exc_info:
            dest.validate_config()
        assert exc_info.value.reason == expected_reason

    # Filesystem checks (symlinks, parent symlinks, non-dir) run during I/O ops.
    for bad_path, expected_reason in [
        (str(symlink_dir), "symlink_target"),
        (str(parent_link_child), "symlink_target"),
        (str(regular_file), "not_a_directory"),
    ]:
        dest = LocalBackupDestination(bad_path, db_path=db_file)
        dest.validate_config()  # pure syntax check does not touch disk
        with pytest.raises(BackupConfigError) as exc_info:
            dest.probe()
        assert exc_info.value.reason == expected_reason

    # Directory owned by another installation is refused across list/open/delete/store.
    shared_dir = tmp_path / "owned_dir"
    shared_dir.mkdir()
    src_archive = tmp_path / "staged.db.gz"
    src_archive.write_bytes(gzip.compress(b"data"))
    inst_a = LocalBackupDestination(str(shared_dir), installation_id="install-a")
    inst_b = LocalBackupDestination(str(shared_dir), installation_id="install-b")
    fname = "rootcoz-results-20260417T030000Z.db.gz"
    inst_a.store(src_archive, fname)

    for op in (
        lambda: inst_b.probe(),
        lambda: inst_b.list_backups(),
        lambda: inst_b.open_backup(fname),
        lambda: inst_b.delete_backup(fname),
        lambda: inst_b.store(src_archive, "rootcoz-results-20260417T030001Z.db.gz"),
    ):
        with pytest.raises(BackupConfigError) as exc_info:
            op()
        assert exc_info.value.reason == "directory_owner_mismatch"

    # Same-second store refuses overwrite (no-clobber).
    with pytest.raises(backups.BackupDestinationError) as exc_info:
        inst_a.store(src_archive, fname)
    assert exc_info.value.reason == "filename_exists"


def test_local_destination_probe_store_list_open_delete_and_scoping(
    tmp_path: Path,
) -> None:
    backup_dir = tmp_path / "backups"
    src_archive = tmp_path / "staged.db.gz"
    payload = gzip.compress(b"verified-sqlite-payload")
    src_archive.write_bytes(payload)

    dest = LocalBackupDestination(str(backup_dir))
    probe = dest.probe()
    assert probe.ok is True
    assert probe.writable is True
    assert probe.stored_count == 0
    assert list(backup_dir.iterdir()) == []

    # Plant unrelated file and a symlink disguised with a valid backup filename.
    unrelated = backup_dir / "keep-me.txt"
    unrelated.write_text("do not touch")
    symlink_target = tmp_path / "secret.txt"
    symlink_target.write_text("secret")
    sneaky_link = backup_dir / "rootcoz-results-20260101T000000Z.db.gz"
    sneaky_link.symlink_to(symlink_target)

    fname1 = "rootcoz-results-20260417T010000Z.db.gz"
    fname2 = "rootcoz-results-20260417T020000Z.db.gz"
    entry1 = dest.store(src_archive, fname1)
    entry2 = dest.store(src_archive, fname2)
    assert entry1.size_bytes == len(payload)
    assert entry2.filename == fname2

    # No leftover .part files.
    assert not any(p.name.endswith(".part") for p in backup_dir.iterdir())

    listed = dest.list_backups()
    assert [e.filename for e in listed] == [fname2, fname1]

    # Open returns exact stored bytes; out-of-scope and symlink names are refused.
    stream, meta = dest.open_backup(fname2)
    with stream:
        assert stream.read() == payload
    assert meta.size_bytes == len(payload)

    for forbidden in (
        "keep-me.txt",
        "../secret.txt",
        sneaky_link.name,
        "rootcoz-results-20990101T000000Z.db.gz",
    ):
        with pytest.raises(BackupNotFoundError):
            dest.open_backup(forbidden)
        with pytest.raises(BackupNotFoundError):
            dest.delete_backup(forbidden)

    assert dest.delete_backup(fname1) is True
    assert [e.filename for e in dest.list_backups()] == [fname2]
    assert unrelated.exists()


def test_local_destination_cleanup_abandoned_reclaims_orphans_and_skips_active(
    tmp_path: Path,
) -> None:
    from rootcoz.backups import local as local_mod

    backup_dir = tmp_path / "reclaim_dir"
    backup_dir.mkdir()

    # Completed archive + unrelated file + symlink disguised as orphan must survive.
    completed = backup_dir / "rootcoz-results-20260417T020000Z.db.gz"
    completed.write_bytes(gzip.compress(b"valid-archive"))
    unrelated = backup_dir / "notes.txt"
    unrelated.write_text("keep")
    link_target = tmp_path / "external.txt"
    link_target.write_text("do-not-unlink")
    orphan_symlink = backup_dir / ".rootcoz-probe-abcdef0123456789.tmp"
    orphan_symlink.symlink_to(link_target)

    # Genuine orphaned staging files (plain + suffixed timestamp + probe tmp).
    orphan_part1 = (
        backup_dir / ".rootcoz-results-20260417T010000Z.db.gz.0123456789ab.part"
    )
    orphan_part2 = (
        backup_dir / ".rootcoz-results-20260417T010001Z-a1b2c3.db.gz.fedcba987654.part"
    )
    orphan_probe = backup_dir / ".rootcoz-probe-0123456789abcdef.tmp"
    active_part = (
        backup_dir / ".rootcoz-results-20260417T030000Z.db.gz.aabbccddeeff.part"
    )
    peer_locked_part = (
        backup_dir / ".rootcoz-results-20260417T030001Z.db.gz.1122334455aa.part"
    )
    for f in (orphan_part1, orphan_part2, orphan_probe, active_part, peer_locked_part):
        f.write_bytes(b"partial")

    import fcntl

    dir_st = backup_dir.stat()
    active_key = (dir_st.st_dev, dir_st.st_ino, active_part.name)
    with local_mod._active_staging_lock:
        local_mod._active_staging_files.add(active_key)
    with peer_locked_part.open("rb") as peer_fh:
        fcntl.flock(peer_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            dest = LocalBackupDestination(str(backup_dir))
            removed = dest.cleanup_abandoned()
        finally:
            with local_mod._active_staging_lock:
                local_mod._active_staging_files.discard(active_key)

    assert removed == 3
    assert not orphan_part1.exists()
    assert not orphan_part2.exists()
    assert not orphan_probe.exists()
    assert active_part.exists()
    assert peer_locked_part.exists()
    assert completed.exists()
    assert unrelated.exists()
    assert orphan_symlink.is_symlink()
    assert link_target.exists()

    # Once both active tracking and peer flock are released, cleanup reclaims both leftover files.
    assert dest.cleanup_abandoned() == 2
    assert not peer_locked_part.exists()
    assert not active_part.exists()


@pytest.mark.asyncio
async def test_reclaim_abandoned_destination_files_startup_and_schedule_rearm(
    backup_db: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, backup_dir = backup_db
    backup_dir.mkdir(parents=True)
    orphan = backup_dir / ".rootcoz-results-20260417T000000Z.db.gz.112233445566.part"
    orphan.write_bytes(b"sigkill-leftover")
    valid = backup_dir / "rootcoz-results-20260417T000000Z.db.gz"
    valid.write_bytes(gzip.compress(b"good"))

    daily_cfg = Settings(
        db_backup_schedule_enabled=True,
        db_backup_destination="local",
        db_backup_dir=str(backup_dir),
        db_backup_schedule_mode="daily",
        db_backup_interval_days=1,
        db_backup_schedule_time="02:00",
    )
    removed = await backups.reclaim_abandoned_destination_files(
        settings=daily_cfg, db_path=db_path
    )
    assert removed == 1
    assert not orphan.exists()
    assert valid.exists()

    # Record a past daily scheduled run (yesterday 02:00 UTC) under daily signature.
    await storage.record_db_backup_run(
        trigger="scheduled",
        destination="local",
        status="success",
        started_at="2026-04-16T02:00:00+00:00",
        finished_at="2026-04-16T02:00:02+00:00",
        duration_seconds=2.0,
        filename=valid.name,
        size_bytes=valid.stat().st_size,
        next_run_at="2026-04-17T02:00:00+00:00",
        schedule_signature=backups.scheduler._schedule_signature(daily_cfg),
    )

    # Admin switches to `minutes` (every 2m) at 10:00:10 UTC:
    # build_backup_status and scheduler must re-arm fresh from `now` (10:02:00),
    # NOT anchored to yesterday's 02:00 + 2m!
    minutes_cfg = Settings(
        db_backup_schedule_enabled=True,
        db_backup_destination="local",
        db_backup_dir=str(backup_dir),
        db_backup_schedule_mode="minutes",
        db_backup_interval_minutes=2,
    )
    now_t0 = datetime(2026, 4, 17, 10, 0, 10, tzinfo=UTC)
    status = await backups.build_backup_status(
        settings=minutes_cfg, db_path=db_path, now=now_t0, include_recent_runs=False
    )
    assert status["schedule_mode"] == "minutes"
    assert status["interval_minutes"] == 2
    assert status["next_run_at"] == "2026-04-17T10:02:00+00:00"

    # Also verify changing daily time from 02:00 -> 15:30 re-arms to today 15:30, not overdue 02:00.
    daily_changed = Settings(
        db_backup_schedule_enabled=True,
        db_backup_destination="local",
        db_backup_dir=str(backup_dir),
        db_backup_schedule_mode="daily",
        db_backup_interval_days=1,
        db_backup_schedule_time="15:30",
    )
    status_daily = await backups.build_backup_status(
        settings=daily_changed, db_path=db_path, now=now_t0, include_recent_runs=False
    )
    assert status_daily["next_run_at"] == "2026-04-17T15:30:00+00:00"

    # Verify scheduler persists new signature + next_run_at without firing immediately
    # at 10:00:10, and DOES fire once clock crosses 10:02:00.
    monkeypatch.setattr("rootcoz.backups.scheduler.get_settings", lambda: minutes_cfg)
    ticks = iter(
        [
            datetime(2026, 4, 17, 10, 0, 10, tzinfo=UTC),
            datetime(2026, 4, 17, 10, 1, 0, tzinfo=UTC),
            datetime(2026, 4, 17, 10, 2, 1, tzinfo=UTC),
        ]
    )
    triggered_at: list[int] = []
    tick_idx = 0

    async def _fake_runner(**kwargs: Any):
        triggered_at.append(tick_idx)
        return backups.BackupRunResult(
            status="success",
            trigger="scheduled",
            destination="local",
            started_at="2026-04-17T10:02:01+00:00",
            finished_at="2026-04-17T10:02:02+00:00",
            duration_seconds=1.0,
            filename="rootcoz-results-20260417T100201Z.db.gz",
            size_bytes=100,
        )

    async def _fake_sleep(_s: float) -> None:
        nonlocal tick_idx
        tick_idx += 1
        if tick_idx >= 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_backup_scheduler(
            poll_seconds=15.0,
            sleep=_fake_sleep,
            now_fn=lambda: next(ticks),
            runner=_fake_runner,
        )
    assert triggered_at == [2]
    persisted = await storage.get_db_backup_state()
    assert persisted["schedule_signature"] == backups.scheduler._schedule_signature(
        minutes_cfg
    )
    assert persisted["next_run_at"] == "2026-04-17T10:02:00+00:00"


@pytest.mark.asyncio
async def test_scheduler_retries_reclaim_after_transient_failure(
    backup_db: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, backup_dir = backup_db
    cfg = Settings(
        db_backup_schedule_enabled=True,
        db_backup_destination="local",
        db_backup_dir=str(backup_dir),
        db_backup_schedule_mode="hourly",
        db_backup_interval_hours=6,
    )
    monkeypatch.setattr("rootcoz.backups.scheduler.get_settings", lambda: cfg)

    outcomes = iter([None, 1, 0])
    reclaim_calls = 0

    async def _fake_reclaim(**kwargs: Any) -> int | None:
        nonlocal reclaim_calls
        reclaim_calls += 1
        return next(outcomes)

    monkeypatch.setattr(
        "rootcoz.backups.scheduler.reclaim_abandoned_destination_files", _fake_reclaim
    )

    sleeps = 0

    async def _fake_sleep(_s: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_backup_scheduler(
            poll_seconds=15.0,
            sleep=_fake_sleep,
            now_fn=lambda: datetime(2026, 4, 17, 10, 0, tzinfo=UTC),
        )
    # Tick 1 failed (None -> NOT cached), Tick 2 succeeded (1 -> cached), Tick 3 skipped!
    assert reclaim_calls == 2


# ---------------------------------------------------------------------------
# Dedicated bounded I/O executor timeout isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_destination_io_times_out_without_blocking_event_loop() -> None:
    gate = threading.Event()

    def _wedged_write() -> str:
        gate.wait(timeout=5.0)
        return "done"

    try:
        with pytest.raises(BackupDestinationTimeoutError) as exc_info:
            await run_destination_io(_wedged_write, timeout=0.05, is_write=True)
        assert exc_info.value.reason == "io_timeout"
        assert backups.is_destination_io_busy() is True

        # Overlapping write fails fast while the wedged thread is still blocked,
        # while reads on the separate read executor still succeed!
        with pytest.raises(BackupInProgressError):
            await run_destination_io(lambda: "second", timeout=1.0, is_write=True)
        assert await run_destination_io(lambda: "read-ok", timeout=1.0) == "read-ok"
    finally:
        gate.set()
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_write", [True, False])
async def test_run_destination_io_cancelled_before_it_starts_frees_its_slot(
    monkeypatch: pytest.MonkeyPatch, is_write: bool
) -> None:
    """A queued job that never runs must not count as running forever (#914)."""
    gate = threading.Event()
    ran: list[bool] = []
    with ThreadPoolExecutor(max_workers=1) as busy_pool:
        name = "_get_write_executor" if is_write else "_get_read_executor"
        monkeypatch.setattr(backups.base, name, lambda: busy_pool)
        busy_pool.submit(gate.wait, 5.0)
        try:
            job = asyncio.create_task(
                run_destination_io(
                    lambda: ran.append(True), timeout=5.0, is_write=is_write
                )
            )
            await asyncio.sleep(0)
            assert backups.is_destination_io_busy() is True
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            assert backups.is_destination_io_busy() is False
        finally:
            gate.set()
    assert ran == []


# ---------------------------------------------------------------------------
# Registry & declarative settings derivation
# ---------------------------------------------------------------------------


def test_registry_derives_plugin_settings_declaratively() -> None:
    class _DummyS3Destination(BackupDestination):
        name: ClassVar[str] = "dummy_s3"
        display_name: ClassVar[str] = "Dummy S3"
        settings_fields: ClassVar[tuple[str, ...]] = ("dummy_bucket", "dummy_secret")
        sensitive_settings: ClassVar[tuple[str, ...]] = ("dummy_secret",)

        @classmethod
        def from_settings(
            cls,
            settings: Settings,
            *,
            db_path: Path | None = None,
            overrides: dict[str, Any] | None = None,
            installation_id: str | None = None,
        ):
            return cls()

        def validate_config(self) -> None:
            return None

        def probe(self) -> BackupProbeResult:
            return BackupProbeResult(ok=True, destination=self.name, detail="ok")

        def store(self, archive_path: Path, filename: str) -> BackupEntry:
            raise NotImplementedError

        def list_backups(self) -> list[BackupEntry]:
            return []

        def open_backup(self, filename: str) -> tuple[BinaryIO, BackupEntry]:
            raise NotImplementedError

        def delete_backup(self, filename: str) -> bool:
            return False

    specs = settings_registry._build_backup_destination_specs((_DummyS3Destination,))
    by_key = {s.key: s for s in specs}
    assert set(by_key) == {"dummy_bucket", "dummy_secret"}
    assert by_key["dummy_bucket"].sensitive is False
    assert by_key["dummy_secret"].sensitive is True
    assert by_key["dummy_bucket"].visible_when == {
        "key": "db_backup_destination",
        "in": ["dummy_s3"],
    }


# ---------------------------------------------------------------------------
# Schedule cadence calculations (table-driven)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "now", "last_run", "expected"),
    [
        # Disabled
        (
            {"db_backup_schedule_enabled": False},
            datetime(2026, 4, 17, 10, 0, tzinfo=UTC),
            None,
            None,
        ),
        # Hourly without prior run -> deterministic next N-hour UTC boundary
        (
            {
                "db_backup_schedule_enabled": True,
                "db_backup_schedule_mode": "minutes",
                "db_backup_interval_minutes": 15,
            },
            datetime(2026, 4, 17, 7, 17, 30, tzinfo=UTC),
            None,
            datetime(2026, 4, 17, 7, 30, tzinfo=UTC),
        ),
        (
            {
                "db_backup_schedule_enabled": True,
                "db_backup_schedule_mode": "minutes",
                "db_backup_interval_minutes": 2,
            },
            datetime(2026, 4, 17, 7, 17, 30, tzinfo=UTC),
            datetime(2026, 4, 17, 7, 16, 0, tzinfo=UTC),
            datetime(2026, 4, 17, 7, 18, 0, tzinfo=UTC),
        ),
        (
            {
                "db_backup_schedule_enabled": True,
                "db_backup_schedule_mode": "hourly",
                "db_backup_interval_hours": 6,
            },
            datetime(2026, 4, 17, 7, 15, tzinfo=UTC),
            None,
            datetime(2026, 4, 17, 12, 0, tzinfo=UTC),
        ),
        # Hourly with prior run -> last + interval
        (
            {
                "db_backup_schedule_enabled": True,
                "db_backup_schedule_mode": "hourly",
                "db_backup_interval_hours": 4,
            },
            datetime(2026, 4, 17, 10, 0, tzinfo=UTC),
            datetime(2026, 4, 17, 8, 30, tzinfo=UTC),
            datetime(2026, 4, 17, 12, 30, tzinfo=UTC),
        ),
        # Daily before today's HH:MM -> today at HH:MM
        (
            {
                "db_backup_schedule_enabled": True,
                "db_backup_schedule_mode": "daily",
                "db_backup_interval_days": 1,
                "db_backup_schedule_time": "03:30",
            },
            datetime(2026, 4, 17, 1, 0, tzinfo=UTC),
            None,
            datetime(2026, 4, 17, 3, 30, tzinfo=UTC),
        ),
        # Daily after today's HH:MM -> tomorrow at HH:MM
        (
            {
                "db_backup_schedule_enabled": True,
                "db_backup_schedule_mode": "daily",
                "db_backup_interval_days": 1,
                "db_backup_schedule_time": "03:30",
            },
            datetime(2026, 4, 17, 4, 0, tzinfo=UTC),
            None,
            datetime(2026, 4, 18, 3, 30, tzinfo=UTC),
        ),
        # Daily with interval_days=3 and prior run
        (
            {
                "db_backup_schedule_enabled": True,
                "db_backup_schedule_mode": "daily",
                "db_backup_interval_days": 3,
                "db_backup_schedule_time": "02:00",
            },
            datetime(2026, 4, 18, 12, 0, tzinfo=UTC),
            datetime(2026, 4, 17, 2, 0, tzinfo=UTC),
            datetime(2026, 4, 20, 2, 0, tzinfo=UTC),
        ),
        # Weekly (2026-04-17 is Friday; target Sunday 02:00 -> 2026-04-19 02:00)
        (
            {
                "db_backup_schedule_enabled": True,
                "db_backup_schedule_mode": "weekly",
                "db_backup_schedule_weekday": "sun",
                "db_backup_schedule_time": "02:00",
            },
            datetime(2026, 4, 17, 12, 0, tzinfo=UTC),
            None,
            datetime(2026, 4, 19, 2, 0, tzinfo=UTC),
        ),
    ],
)
def test_compute_next_run(
    kwargs: dict[str, Any],
    now: datetime,
    last_run: datetime | None,
    expected: datetime | None,
) -> None:
    cfg = Settings(**kwargs)
    assert compute_next_run(cfg, now=now, last_scheduled_run_at=last_run) == expected


# ---------------------------------------------------------------------------
# Two-phase backup, retention pruning, alerts & scheduler loop
# ---------------------------------------------------------------------------


@pytest.fixture
async def backup_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "results.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("SECURE_COOKIES", "false")
    clear_db_settings_cache()
    clear_settings_cache()
    await storage.init_db()
    yield db_path, tmp_path / "backups"
    clear_db_settings_cache()
    clear_settings_cache()


@pytest.mark.asyncio
async def test_run_backup_once_prunes_only_after_success_and_alerts_on_transitions(
    backup_db: tuple[Path, Path],
) -> None:
    db_path, backup_dir = backup_db
    cfg = Settings(
        db_backup_schedule_enabled=True,
        db_backup_destination="local",
        db_backup_dir=str(backup_dir),
        db_backup_retention_count=2,
        db_backup_io_timeout_seconds=30,
    )

    # Plant two older verified backups so retention=2 prunes the oldest after a new success.
    backup_dir.mkdir(parents=True)
    old1 = backup_dir / "rootcoz-results-20260401T000000Z.db.gz"
    old2 = backup_dir / "rootcoz-results-20260402T000000Z.db.gz"
    old1.write_bytes(gzip.compress(b"old1"))
    old2.write_bytes(gzip.compress(b"old2"))

    alerts: list[tuple[str, str]] = []

    async def _fake_dispatch(event_type: str, message: str, **kwargs: Any) -> None:
        alerts.append((event_type, message))

    with patch("rootcoz.backups.scheduler.dispatch_alert", side_effect=_fake_dispatch):
        res1 = await run_backup_once(
            trigger="scheduled",
            actor=storage.AI_SYSTEM_USERNAME,
            settings=cfg,
            db_path=db_path,
        )
        assert res1.status == "success"
        assert res1.filename is not None
        assert res1.pruned_filenames == (old1.name,)
        assert not old1.exists()
        assert old2.exists()
        assert (backup_dir / res1.filename).exists()
        assert alerts == []

        # Verify stored archive decompresses to a valid SQLite DB passing quick_check.
        extracted = backup_dir / "check.db"
        extracted.write_bytes(
            gzip.decompress((backup_dir / res1.filename).read_bytes())
        )
        with sqlite3.connect(extracted) as conn:
            assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        extracted.unlink()

        # Two consecutive failures: alert fires ONCE; good backups are NEVER deleted.
        bad_cfg = Settings(
            db_backup_schedule_enabled=True,
            db_backup_destination="local",
            db_backup_dir="",
            db_backup_retention_count=1,
        )
        fail1 = await run_backup_once(
            trigger="scheduled",
            actor=storage.AI_SYSTEM_USERNAME,
            settings=bad_cfg,
            db_path=db_path,
        )
        fail2 = await run_backup_once(
            trigger="scheduled",
            actor=storage.AI_SYSTEM_USERNAME,
            settings=bad_cfg,
            db_path=db_path,
        )
        assert fail1.status == "failure"
        assert fail2.status == "failure"
        assert [a[0] for a in alerts] == ["db_backup_failed"]
        assert old2.exists() and (backup_dir / res1.filename).exists()

        # Next success fires recovery alert ONCE.
        rec = await run_backup_once(
            trigger="manual",
            actor="admin",
            settings=cfg,
            db_path=db_path,
        )
        assert rec.status == "success"
        assert [a[0] for a in alerts] == ["db_backup_failed", "db_backup_recovered"]

    state = await storage.get_db_backup_state()
    assert state["last_status"] == "success"
    assert state["total_failures"] == 2
    assert state["consecutive_failures"] == 0
    assert state["alert_firing"] is False


@pytest.mark.asyncio
async def test_scheduler_triggers_when_armed_deadline_crosses_now(
    backup_db: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, backup_dir = backup_db
    cfg = Settings(
        db_backup_schedule_enabled=True,
        db_backup_destination="local",
        db_backup_dir=str(backup_dir),
        db_backup_schedule_mode="daily",
        db_backup_schedule_time="02:00",
    )
    monkeypatch.setattr("rootcoz.backups.scheduler.get_settings", lambda: cfg)

    # First tick at 01:59 arms 02:00; second tick at 02:01 triggers runner.
    times = iter(
        [
            datetime(2026, 4, 17, 1, 59, tzinfo=UTC),
            datetime(2026, 4, 17, 2, 1, tzinfo=UTC),
        ]
    )
    calls: list[str] = []

    async def _fake_runner(**kwargs: Any):
        calls.append(kwargs["trigger"])
        return backups.BackupRunResult(
            status="success",
            trigger="scheduled",
            destination="local",
            started_at="2026-04-17T02:01:00+00:00",
            finished_at="2026-04-17T02:01:01+00:00",
            duration_seconds=1.0,
            filename="rootcoz-results-20260417T020100Z.db.gz",
            size_bytes=123,
        )

    sleeps = 0

    async def _fake_sleep(_s: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_backup_scheduler(
            poll_seconds=0.01,
            sleep=_fake_sleep,
            now_fn=lambda: next(times),
            runner=_fake_runner,
        )
    assert calls == ["scheduled"]


# ---------------------------------------------------------------------------
# API endpoints, security, metrics, server-status & audit
# ---------------------------------------------------------------------------


@pytest.fixture
def api_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "api_backups.db"
    backup_dir = tmp_path / "stored_backups"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("ADMIN_KEY", "test-admin-secret-key")
    monkeypatch.setenv("SECURE_COOKIES", "false")
    monkeypatch.setenv("DB_BACKUP_DIR", str(backup_dir))
    clear_db_settings_cache()
    clear_settings_cache()
    with TestClient(app) as client:
        yield client, backup_dir
    clear_db_settings_cache()
    clear_settings_cache()


def _admin_headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-admin-secret-key"}


def test_db_backup_api_full_lifecycle_metrics_and_audit(
    api_client: tuple[TestClient, Path],
) -> None:
    client, backup_dir = api_client

    # Destinations
    dest_resp = client.get(
        "/api/admin/db-backup/destinations", headers=_admin_headers()
    )
    assert dest_resp.status_code == 200
    dests = dest_resp.json()
    assert any(d["name"] == "local" and d["configured"] is True for d in dests)

    # Test destination
    probe_resp = client.post(
        "/api/admin/db-backup/test-destination", headers=_admin_headers()
    )
    assert probe_resp.status_code == 200
    assert probe_resp.json()["ok"] is True

    # Run backup now
    run_resp = client.post("/api/admin/db-backup/run", headers=_admin_headers())
    assert run_resp.status_code == 200
    run_data = run_resp.json()
    assert run_data["status"] == "success"
    filename = run_data["filename"]
    assert is_valid_backup_filename(filename)

    # Status reflects last run
    status_resp = client.get("/api/admin/db-backup/status", headers=_admin_headers())
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    assert status_data["last_status"] == "success"
    assert status_data["last_filename"] == filename
    assert len(status_data["recent_runs"]) >= 1

    # List stored files
    files_resp = client.get("/api/admin/db-backup/files", headers=_admin_headers())
    assert files_resp.status_code == 200
    files_data = files_resp.json()
    assert files_data["total_count"] == 1
    assert files_data["backups"][0]["filename"] == filename

    # Download stored file
    dl_resp = client.get(
        f"/api/admin/db-backup/files/{filename}", headers=_admin_headers()
    )
    assert dl_resp.status_code == 200
    assert dl_resp.headers["content-type"].startswith("application/gzip")
    assert dl_resp.content == (backup_dir / filename).read_bytes()

    # Prometheus metrics include all 5 backup series
    metrics_text = client.get("/metrics").text
    for metric_name in (
        "rootcoz_db_backup_last_success_timestamp_seconds",
        "rootcoz_db_backup_last_status",
        "rootcoz_db_backup_failures_total",
        "rootcoz_db_backup_stored_count",
        "rootcoz_db_backup_stored_bytes",
    ):
        assert metric_name in metrics_text

    # Server status includes db_backup block
    ss_resp = client.get("/api/admin/server-status", headers=_admin_headers())
    assert ss_resp.status_code == 200
    assert ss_resp.json()["db_backup"]["last_filename"] == filename

    # Delete stored file (and invalid filename -> 404)
    bad_del = client.delete(
        "/api/admin/db-backup/files/not-a-backup.txt", headers=_admin_headers()
    )
    assert bad_del.status_code == 404

    del_resp = client.delete(
        f"/api/admin/db-backup/files/{filename}", headers=_admin_headers()
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted"] is True
    assert not (backup_dir / filename).exists()

    # Enabling schedule without db_backup_dir is rejected (400 from PUT /api/admin/settings).
    bad_enable = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"db_backup_schedule_enabled": "true", "db_backup_dir": ""}},
    )
    assert bad_enable.status_code == 400
    assert "db_backup_dir" in str(bad_enable.json().get("detail", ""))

    # Audit events exist for test, run, download, delete
    audit_resp = client.get("/api/admin/audit", headers=_admin_headers())
    actions = {ev["action"] for ev in audit_resp.json()["events"]}
    assert {
        "admin.db_backup_test_destination",
        "admin.db_backup_run",
        "admin.db_backup_download",
        "admin.db_backup_delete",
    } <= actions


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/admin/db-backup/destinations"),
        ("GET", "/api/admin/db-backup/status"),
        ("POST", "/api/admin/db-backup/test-destination"),
        ("POST", "/api/admin/db-backup/run"),
        ("GET", "/api/admin/db-backup/files"),
        ("GET", "/api/admin/db-backup/files/rootcoz-results-20260417T020000Z.db.gz"),
        ("DELETE", "/api/admin/db-backup/files/rootcoz-results-20260417T020000Z.db.gz"),
    ],
)
def test_db_backup_api_rejects_unauthenticated_and_non_admin(
    api_client: tuple[TestClient, Path], method: str, path: str
) -> None:
    client, _ = api_client
    resp = client.request(method, path)
    assert resp.status_code in (401, 403)
