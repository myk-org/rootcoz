"""Unit and API tests for online SQLite database backup (#734)."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Awaitable, Callable, Generator
from compression import zstd
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import ClientDisconnect

from rootcoz import db_backup, storage
from tests.conftest import admin_login, make_app_client

_FILENAME_RE = re.compile(r"^rootcoz-results-\d{8}T\d{6}Z\.db\.zst$")
_DISPOSITION_RE = re.compile(
    r'^attachment; filename="rootcoz-results-\d{8}T\d{6}Z\.db\.zst"$'
)
_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_SAME_ORIGIN_HEADERS = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture(autouse=True)
def _isolate_backup_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[Path]:
    """Redirect backup staging to ``tmp_path`` and always release the lock."""
    staging = tmp_path / "backup-staging"
    monkeypatch.setattr(db_backup, "rootcoz_temp_base", lambda: staging)
    try:
        yield staging
    finally:
        db_backup.release_backup_slot()


@pytest.fixture
def api_client(temp_db_path: Path):
    """TestClient backed by an isolated temporary database."""
    yield from make_app_client(temp_db_path)


def _leaked_backup_dirs(*roots: Path) -> list[Path]:
    """Return any leftover ``db-backup-*`` staging directories under *roots*."""
    leaked: list[Path] = []
    for root in roots:
        if root.is_dir():
            leaked.extend(root.glob("db-backup-*"))
    return leaked


def _db_backup_audit_events() -> list[dict[str, Any]]:
    return asyncio.run(storage.list_audit_events(action="admin.db_backup"))["events"]


def _make_db_backup_asgi_scope(
    headers: list[tuple[bytes, bytes]],
    *,
    spec_version: str = "2.4",
    root_path: str = "",
) -> dict[str, Any]:
    path = f"{root_path}/api/admin/db-backup"
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "root_path": root_path,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


def _make_asgi_receive(
    disconnect_event: asyncio.Event | None = None,
) -> Callable[[], Awaitable[dict[str, Any]]]:
    """Return an ASGI-compliant ``receive`` callable.

    Delivers the empty ``http.request`` message once, then waits for
    *disconnect_event* (returning ``http.disconnect``) or blocks indefinitely
    until cancelled if no event is supplied.
    """
    sent_request = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        if disconnect_event is not None:
            await disconnect_event.wait()
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    return receive


# ---------------------------------------------------------------------------
# Unit tests: rootcoz.db_backup
# ---------------------------------------------------------------------------


class TestCreateCompressedDbBackup:
    def test_wal_uncheckpointed_writes_integrity_perms_and_cleanup(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        staging = tmp_path / "staging"

        # Keep the writer connection open with autocheckpoint disabled so
        # committed rows stay in the WAL file rather than the main DB file.
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchall() == [("wal",)]
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.executemany(
                "INSERT INTO items (id, label) VALUES (?, ?)",
                [(1, "wal-row-one"), (2, "wal-row-two"), (3, "wal-row-three")],
            )
            conn.commit()

            wal_path = Path(f"{db_path}-wal")
            assert wal_path.is_file() and wal_path.stat().st_size > 0

            artifact = db_backup.create_compressed_db_backup(db_path, temp_root=staging)
            try:
                assert _FILENAME_RE.match(artifact.filename)
                assert artifact.archive_path.is_file()
                assert not (artifact.work_dir / "snapshot.db").exists()
                assert stat.S_IMODE(artifact.work_dir.stat().st_mode) == 0o700
                assert stat.S_IMODE(artifact.archive_path.stat().st_mode) == 0o600

                compressed = artifact.archive_path.read_bytes()
                assert len(compressed) == artifact.compressed_bytes
                assert hashlib.sha256(compressed).hexdigest() == artifact.sha256

                decompressed = zstd.decompress(compressed)
                assert len(decompressed) == artifact.uncompressed_bytes

                restored = tmp_path / "restored.db"
                restored.write_bytes(decompressed)
                with sqlite3.connect(str(restored)) as check_conn:
                    assert check_conn.execute("PRAGMA integrity_check").fetchall() == [
                        ("ok",)
                    ]
                    rows = check_conn.execute(
                        "SELECT id, label FROM items ORDER BY id"
                    ).fetchall()
                assert rows == [
                    (1, "wal-row-one"),
                    (2, "wal-row-two"),
                    (3, "wal-row-three"),
                ]
            finally:
                artifact.cleanup()

            assert not artifact.work_dir.exists()
            # Idempotent second cleanup must not raise.
            artifact.cleanup()
        finally:
            conn.close()

    def test_missing_db_raises_source_missing_error(self, tmp_path: Path) -> None:
        missing = tmp_path / "does-not-exist.db"
        with pytest.raises(db_backup.BackupSourceMissingError):
            db_backup.create_compressed_db_backup(missing, temp_root=tmp_path)

    def test_cantopen_on_existing_db_propagates_operational_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()
        assert db_path.is_file()

        staging = tmp_path / "staging"
        real_connect = sqlite3.connect

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            if kwargs.get("uri"):
                err = sqlite3.OperationalError("unable to open database file")
                err.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
                raise err
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)

        with pytest.raises(sqlite3.OperationalError) as exc_info:
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert not isinstance(exc_info.value, db_backup.BackupSourceMissingError)
        assert exc_info.value.sqlite_errorcode == sqlite3.SQLITE_CANTOPEN
        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_wal_backup_completes_without_livelock_under_concurrent_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        staging = tmp_path / "staging"

        initial_rows = 60
        with sqlite3.connect(str(db_path)) as init_conn:
            assert init_conn.execute("PRAGMA journal_mode=WAL").fetchall() == [("wal",)]
            init_conn.execute(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, payload TEXT)"
            )
            init_conn.executemany(
                "INSERT INTO items (payload) VALUES (?)",
                [(f"init-{i}-" + "x" * 2048,) for i in range(initial_rows)],
            )
            init_conn.commit()

        # Force multi-step backup without sleeping between steps.
        monkeypatch.setattr(db_backup, "_BACKUP_PAGES_PER_STEP", 2)
        monkeypatch.setattr(db_backup, "_BACKUP_SLEEP_SECONDS", 0.0)

        writer_conn = sqlite3.connect(str(db_path), timeout=0.5)
        real_connect = sqlite3.connect
        steps = 0
        writer_commits = 0
        prev_remaining: int | None = None

        class _ConcurrentWriteBackupConnection(sqlite3.Connection):
            def backup(
                self, target: sqlite3.Connection, *args: Any, **kwargs: Any
            ) -> None:
                user_progress = kwargs.get("progress")

                def _observing_progress(
                    status: int, remaining: int, total: int
                ) -> None:
                    nonlocal steps, writer_commits, prev_remaining
                    steps += 1
                    assert steps <= total + 2, (
                        f"backup livelocked after {steps} steps (total={total})"
                    )
                    if prev_remaining is not None:
                        assert remaining < prev_remaining
                    prev_remaining = remaining
                    if remaining > 0:
                        writer_commits += 1
                        writer_conn.execute(
                            "INSERT INTO items (payload) VALUES (?)",
                            (f"concurrent-{writer_commits}-" + "w" * 512,),
                        )
                        writer_conn.commit()
                    if user_progress is not None:
                        user_progress(status, remaining, total)

                kwargs["progress"] = _observing_progress
                super().backup(target, *args, **kwargs)

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            if kwargs.get("uri"):
                kwargs["factory"] = _ConcurrentWriteBackupConnection
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)

        try:
            artifact = db_backup.create_compressed_db_backup(db_path, temp_root=staging)
            try:
                assert steps >= 3
                assert writer_commits >= 2

                restored = tmp_path / "restored-wal.db"
                restored.write_bytes(
                    zstd.decompress(artifact.archive_path.read_bytes())
                )
                with sqlite3.connect(str(restored)) as check_conn:
                    assert check_conn.execute("PRAGMA integrity_check").fetchall() == [
                        ("ok",)
                    ]
                    restored_count = check_conn.execute(
                        "SELECT COUNT(*) FROM items"
                    ).fetchone()[0]
                assert restored_count == initial_rows

                source_count = writer_conn.execute(
                    "SELECT COUNT(*) FROM items"
                ).fetchone()[0]
                assert source_count == initial_rows + writer_commits
            finally:
                artifact.cleanup()
        finally:
            writer_conn.close()

        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_insufficient_disk_space_raises_storage_error_without_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        staging = tmp_path / "staging"
        monkeypatch.setattr(
            os,
            "statvfs",
            lambda _path: SimpleNamespace(f_bavail=1, f_frsize=4096, f_flag=0),
        )

        with pytest.raises(db_backup.BackupStorageError):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_quick_check_failure_raises_integrity_error_without_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        staging = tmp_path / "staging"
        real_connect = sqlite3.connect

        class _FailingCheckConnection(sqlite3.Connection):
            def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
                if sql.strip().upper() == "PRAGMA QUICK_CHECK":
                    return SimpleNamespace(
                        fetchall=lambda: [("row 1 missing from index idx_corrupt",)]
                    )
                return super().execute(sql, *args, **kwargs)

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            if Path(database).name == "snapshot.db":
                kwargs["factory"] = _FailingCheckConnection
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)

        with pytest.raises(db_backup.BackupIntegrityError):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_single_flight_slot_acquire_and_release(self) -> None:
        assert db_backup.try_acquire_backup_slot() is True
        try:
            assert db_backup.try_acquire_backup_slot() is False
        finally:
            db_backup.release_backup_slot()

        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

    def test_choose_work_root_prefers_primary_falls_back_and_skips_symlinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        primary = tmp_path / "primary"
        primary.mkdir()
        db_dir = tmp_path / "db-parent"
        db_dir.mkdir()
        db_path = db_dir / "results.db"
        db_path.write_bytes(b"")

        required = 100 * 1024 * 1024
        free_by_dir: dict[Path, int] = {
            primary.resolve(): required,
            db_dir.resolve(): required * 10,
        }

        def fake_statvfs(path: os.PathLike[str] | str) -> Any:
            free_bytes = free_by_dir[Path(path).resolve()]
            return SimpleNamespace(f_bavail=free_bytes // 4096, f_frsize=4096, f_flag=0)

        monkeypatch.setattr(os, "statvfs", fake_statvfs)

        # Primary wins whenever it satisfies required_bytes, even if db_path.parent has more space.
        chosen = db_backup._choose_work_root(
            db_path, temp_root=primary, required_bytes=required
        )
        assert chosen == primary

        # Falls back to db_path.parent when primary lacks space.
        free_by_dir[primary.resolve()] = required // 2
        chosen = db_backup._choose_work_root(
            db_path, temp_root=primary, required_bytes=required
        )
        assert chosen == db_dir

        # Skips symlink primary and falls back to db_path.parent.
        real_target = tmp_path / "real-target"
        real_target.mkdir()
        free_by_dir[real_target.resolve()] = required * 20
        symlink_primary = tmp_path / "symlink-primary"
        symlink_primary.symlink_to(real_target)
        chosen = db_backup._choose_work_root(
            db_path, temp_root=symlink_primary, required_bytes=required
        )
        assert chosen == db_dir

        # Skips symlink db_path.parent as well -> BackupStorageError when no real dir remains.
        symlink_db_dir = tmp_path / "symlink-db-dir"
        symlink_db_dir.symlink_to(db_dir)
        with pytest.raises(db_backup.BackupStorageError):
            db_backup._choose_work_root(
                symlink_db_dir / "results.db",
                temp_root=symlink_primary,
                required_bytes=required,
            )

    def test_default_backup_filename_normalizes_non_utc_timezone_to_utc(self) -> None:
        neg_offset = datetime(
            2026, 4, 15, 23, 30, 45, tzinfo=timezone(timedelta(hours=-5))
        )
        assert (
            db_backup.default_backup_filename(now=neg_offset)
            == "rootcoz-results-20260416T043045Z.db.zst"
        )

        pos_offset = datetime(
            2026, 4, 15, 12, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))
        )
        assert (
            db_backup.default_backup_filename(now=pos_offset)
            == "rootcoz-results-20260415T063000Z.db.zst"
        )

    def test_enospc_during_compression_maps_to_storage_error_without_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        staging = tmp_path / "staging"

        class _EnospcCompressor:
            def compress(self, _data: bytes) -> bytes:
                raise OSError(errno.ENOSPC, "No space left on device")

            def flush(self) -> bytes:
                return b""

        monkeypatch.setattr(db_backup.zstd, "ZstdCompressor", _EnospcCompressor)

        with pytest.raises(db_backup.BackupStorageError):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_sqlite_full_during_backup_maps_to_storage_error_without_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        staging = tmp_path / "staging"
        real_connect = sqlite3.connect

        class _FullBackupConnection(sqlite3.Connection):
            def backup(self, *_args: Any, **_kwargs: Any) -> None:
                err = sqlite3.OperationalError("database or disk is full")
                err.sqlite_errorcode = sqlite3.SQLITE_FULL
                raise err

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            if kwargs.get("uri"):
                kwargs["factory"] = _FullBackupConnection
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)

        with pytest.raises(db_backup.BackupStorageError):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_cancel_event_before_and_during_backup_raises_and_cleans_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, payload TEXT)")
            conn.executemany(
                "INSERT INTO t (payload) VALUES (?)",
                [("x" * 2048,) for _ in range(40)],
            )
            conn.commit()

        staging = tmp_path / "staging"

        # Case 1: cancel_event already set before starting.
        pre_cancelled = threading.Event()
        pre_cancelled.set()
        with pytest.raises(db_backup.BackupCancelledError):
            db_backup.create_compressed_db_backup(
                db_path, temp_root=staging, cancel_event=pre_cancelled
            )
        assert _leaked_backup_dirs(staging, db_path.parent) == []

        # Case 2: cancel_event set mid-backup after work_dir has been created.
        mid_cancelled = threading.Event()
        saw_work_dir = False
        real_connect = sqlite3.connect

        class _CancellingSourceConnection(sqlite3.Connection):
            def backup(
                self, target: sqlite3.Connection, *args: Any, **kwargs: Any
            ) -> None:
                nonlocal saw_work_dir
                progress = kwargs.get("progress")
                assert progress is not None
                saw_work_dir = bool(_leaked_backup_dirs(staging))
                mid_cancelled.set()
                progress(0, 1, 2)

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            if kwargs.get("uri"):
                kwargs["factory"] = _CancellingSourceConnection
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)

        with pytest.raises(db_backup.BackupCancelledError):
            db_backup.create_compressed_db_backup(
                db_path, temp_root=staging, cancel_event=mid_cancelled
            )

        assert saw_work_dir is True
        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_reclaim_abandoned_backups_respects_age_and_ignores_symlinks_and_unrelated(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        cutoff = 1_700_000_000.0

        stale_dir = root / "db-backup-stale"
        stale_dir.mkdir()
        (stale_dir / "snapshot.db").write_bytes(b"leftover")
        (stale_dir / db_backup._STAGING_LOCK_FILENAME).write_bytes(b"")
        os.utime(stale_dir, (cutoff - 60, cutoff - 60))

        fresh_dir = root / "db-backup-fresh"
        fresh_dir.mkdir()
        (fresh_dir / db_backup._STAGING_LOCK_FILENAME).write_bytes(b"")
        os.utime(fresh_dir, (cutoff + 60, cutoff + 60))

        unrelated_dir = root / "other-workdir"
        unrelated_dir.mkdir()
        os.utime(unrelated_dir, (cutoff - 60, cutoff - 60))

        unrelated_file = root / "db-backup-not-a-dir"
        unrelated_file.write_bytes(b"keep")
        os.utime(unrelated_file, (cutoff - 60, cutoff - 60))

        link_target = tmp_path / "real-external-dir"
        link_target.mkdir()
        (link_target / "important.txt").write_bytes(b"keep")
        symlink_dir = root / "db-backup-symlink"
        symlink_dir.symlink_to(link_target)

        reclaimed, seen = db_backup.reclaim_abandoned_backups(
            [root, root, tmp_path / "missing-root"], older_than=cutoff
        )

        assert (reclaimed, seen) == (1, 1)
        assert not stale_dir.exists()
        assert fresh_dir.is_dir()
        assert unrelated_dir.is_dir()
        assert unrelated_file.is_file()
        assert symlink_dir.is_symlink()
        assert (link_target / "important.txt").read_bytes() == b"keep"

        # Symlinked root directory is skipped without touching its target.
        symlink_root_target = tmp_path / "symlink-root-target"
        symlink_root_target.mkdir()
        nested_stale = symlink_root_target / "db-backup-in-symlink-target"
        nested_stale.mkdir()
        (nested_stale / db_backup._STAGING_LOCK_FILENAME).write_bytes(b"")
        os.utime(nested_stale, (cutoff - 60, cutoff - 60))
        symlink_root = tmp_path / "symlink-root"
        symlink_root.symlink_to(symlink_root_target)

        assert db_backup.reclaim_abandoned_backups([symlink_root]) == (0, 0)
        assert nested_stale.is_dir()

    def test_reclaim_abandoned_backups_preserves_operator_dirs_without_regular_lock(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        cutoff = 1_700_000_000.0

        # Operator folder without a staging lock file must be ignored.
        operator_dir = root / "db-backup-operator-2026"
        operator_dir.mkdir()
        (operator_dir / "manual.db").write_bytes(b"operator-data")
        os.utime(operator_dir, (cutoff - 60, cutoff - 60))

        # Folder whose lock marker is a symlink must also be ignored.
        external_lock = tmp_path / "external-lock"
        external_lock.write_bytes(b"outside")
        symlink_lock_dir = root / "db-backup-operator-symlink-lock"
        symlink_lock_dir.mkdir()
        (symlink_lock_dir / "manual.db").write_bytes(b"keep-me")
        (symlink_lock_dir / db_backup._STAGING_LOCK_FILENAME).symlink_to(external_lock)
        os.utime(symlink_lock_dir, (cutoff - 60, cutoff - 60))

        assert db_backup.reclaim_abandoned_backups([root], older_than=cutoff) == (0, 0)
        assert operator_dir.is_dir()
        assert (operator_dir / "manual.db").read_bytes() == b"operator-data"
        assert symlink_lock_dir.is_dir()
        assert (symlink_lock_dir / "manual.db").read_bytes() == b"keep-me"
        assert (symlink_lock_dir / db_backup._STAGING_LOCK_FILENAME).is_symlink()
        assert external_lock.read_bytes() == b"outside"

    def test_reclaim_abandoned_backups_protects_live_backup_and_reclaims_after_crash(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (1)")
            conn.commit()

        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=tmp_path)
        try:
            future_cutoff = time.time() + 3600
            # Live backup holds an exclusive flock on its staging lock file.
            assert db_backup.reclaim_abandoned_backups(
                [tmp_path], older_than=future_cutoff
            ) == (0, 0)
            assert artifact.work_dir.is_dir()

            # Simulate worker crash: release lock fd without deleting the staging dir.
            assert artifact._release_lock is not None
            artifact._release_lock()

            assert db_backup.reclaim_abandoned_backups(
                [tmp_path], older_than=future_cutoff
            ) == (1, 1)
            assert not artifact.work_dir.exists()
        finally:
            artifact.cleanup()

    def test_cleanup_staging_dir_preserves_lock_on_payload_unlink_failure_for_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (1)")
            conn.commit()

        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=tmp_path)
        real_unlink = os.unlink
        failed_once = False

        def _flaky_unlink(path: Any, *, dir_fd: int | None = None) -> None:
            nonlocal failed_once
            if (
                not failed_once
                and os.path.basename(os.fspath(path)) == artifact.filename
            ):
                failed_once = True
                raise OSError(errno.EBUSY, "Device or resource busy")
            if dir_fd is None:
                real_unlink(path)
            else:
                real_unlink(path, dir_fd=dir_fd)

        try:
            monkeypatch.setattr(os, "unlink", _flaky_unlink)
            artifact.cleanup()

            assert failed_once is True
            assert artifact.work_dir.is_dir()
            assert (artifact.work_dir / db_backup._STAGING_LOCK_FILENAME).is_file()

            monkeypatch.setattr(os, "unlink", real_unlink)
            assert db_backup.reclaim_abandoned_backups(
                [tmp_path], older_than=time.time() + 3600
            ) == (1, 1)
            assert not artifact.work_dir.exists()
        finally:
            monkeypatch.setattr(os, "unlink", real_unlink)
            artifact.cleanup()


# ---------------------------------------------------------------------------
# API endpoint tests: GET /api/admin/db-backup
# ---------------------------------------------------------------------------


class TestAdminDbBackupEndpoint:
    def test_unauthenticated_is_rejected(self, api_client) -> None:
        resp = api_client.get("/api/admin/db-backup")
        assert resp.status_code == 403

    @pytest.mark.parametrize("role", ["viewer", "reviewer", "operator"])
    def test_non_admin_roles_return_403(
        self, api_client, temp_db_path: Path, role: str
    ) -> None:
        _, api_key = asyncio.run(storage.create_user(f"user-{role}", role=role))
        resp = api_client.get(
            "/api/admin/db-backup",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        assert resp.status_code == 403
        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["actor"] == f"user-{role}"
        assert events[0]["outcome"] == "denied"
        assert events[0]["target_id"] == temp_db_path.name

    def test_openapi_declares_binary_zstd_response_schema(self) -> None:
        from rootcoz.main import app

        content = app.openapi()["paths"]["/api/admin/db-backup"]["get"]["responses"][
            "200"
        ]["content"]
        assert content["application/zstd"] == {
            "schema": {"type": "string", "format": "binary"}
        }
        assert "application/json" not in content

    @pytest.mark.parametrize(
        "extra_headers",
        [
            {"Sec-Fetch-Site": "cross-site"},
            {},
        ],
        ids=["cross-site", "missing-origin-headers"],
    )
    def test_cookie_auth_rejects_cross_origin_or_missing_origin_headers(
        self,
        api_client,
        temp_db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        extra_headers: dict[str, str],
    ) -> None:
        def _fail_if_worker_starts(
            *_args: Any, **_kwargs: Any
        ) -> db_backup.DatabaseBackupArtifact:
            raise AssertionError("backup worker must not run")

        monkeypatch.setattr(
            db_backup, "create_compressed_db_backup", _fail_if_worker_starts
        )

        cookies = admin_login(api_client)
        resp = api_client.get(
            "/api/admin/db-backup",
            cookies=cookies,
            headers=extra_headers,
        )
        assert resp.status_code == 403

        # Backup slot must remain free.
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["actor"] == "admin"
        assert events[0]["outcome"] == "denied"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "cross_origin"

    def test_bearer_auth_succeeds_without_origin_headers(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
    ) -> None:
        resp = api_client.get(
            "/api/admin/db-backup",
            headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/zstd"
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

    def test_admin_backup_streams_valid_zstd_without_gzip_and_audits(
        self,
        api_client,
        tmp_path: Path,
        temp_db_path: Path,
        _isolate_backup_state: Path,
    ) -> None:
        cookies = admin_login(api_client)

        resp = api_client.get(
            "/api/admin/db-backup",
            cookies=cookies,
            headers={**_SAME_ORIGIN_HEADERS, "Accept-Encoding": "gzip"},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/zstd"
        assert resp.headers["cache-control"] == "no-store"
        assert "content-encoding" not in resp.headers
        assert _DISPOSITION_RE.match(resp.headers["content-disposition"])

        body = resp.content
        assert len(body) > 0
        assert int(resp.headers["content-length"]) == len(body)
        expected_sha = hashlib.sha256(body).hexdigest()
        assert resp.headers["x-backup-sha256"] == expected_sha

        decompressed = zstd.decompress(body)
        assert int(resp.headers["x-backup-uncompressed-bytes"]) == len(decompressed)

        restored = tmp_path / "downloaded.db"
        restored.write_bytes(decompressed)
        with sqlite3.connect(str(restored)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]

        # Staging cleaned up and slot released.
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

        events = _db_backup_audit_events()
        assert len(events) == 1
        event = events[0]
        assert event["action"] == "admin.db_backup"
        assert event["actor"] == "admin"
        assert event["outcome"] == "success"
        assert event["target_id"] == temp_db_path.name
        details = event["details"]
        assert _FILENAME_RE.match(details["backup_filename"])
        assert details["uncompressed_bytes"] == len(decompressed)
        assert details["compressed_bytes"] == len(body)
        assert details["bytes_sent"] == details["compressed_bytes"]
        assert details["backup_sha256"] == expected_sha
        assert isinstance(details["duration_seconds"], (int, float))

    def test_concurrent_backup_returns_409_and_audits_denied(
        self, api_client, temp_db_path: Path
    ) -> None:
        cookies = admin_login(api_client)
        assert db_backup.try_acquire_backup_slot() is True
        try:
            resp = api_client.get(
                "/api/admin/db-backup",
                cookies=cookies,
                headers=_SAME_ORIGIN_HEADERS,
            )
        finally:
            db_backup.release_backup_slot()

        assert resp.status_code == 409
        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["outcome"] == "denied"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "backup_in_progress"

    def test_missing_db_returns_404_without_creating_empty_db(
        self,
        api_client,
        tmp_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        missing_db = tmp_path / "missing.db"
        assert not missing_db.exists()
        monkeypatch.setattr(storage, "DB_PATH", missing_db)

        resp = api_client.get(
            "/api/admin/db-backup",
            headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
        )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Database file not found."
        # _audit() must NOT open SQLite on a missing DB and create an empty file.
        assert not missing_db.exists()
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()
        assert _leaked_backup_dirs(_isolate_backup_state, missing_db.parent) == []

    @pytest.mark.parametrize(
        ("exc_factory", "expected_status", "expected_reason", "forbidden_substring"),
        [
            (
                lambda: db_backup.BackupStorageError("no space on /mnt/secret-pvc"),
                507,
                "insufficient_disk_space",
                "/mnt/secret-pvc",
            ),
            (
                lambda: db_backup.BackupIntegrityError(
                    "corrupt page in /var/lib/secret-host/results.db"
                ),
                500,
                "integrity_check_failed",
                "/var/lib/secret-host",
            ),
            (
                lambda: RuntimeError("unexpected boom at /etc/secret-host/results.db"),
                500,
                "backup_failed",
                "/etc/secret-host",
            ),
        ],
    )
    def test_backup_errors_map_status_audit_release_slot_and_hide_paths(
        self,
        api_client,
        temp_db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc_factory,
        expected_status: int,
        expected_reason: str,
        forbidden_substring: str | None,
    ) -> None:
        cookies = admin_login(api_client)

        def fail_backup(
            _db_path: Path, **_kwargs: Any
        ) -> db_backup.DatabaseBackupArtifact:
            raise exc_factory()

        monkeypatch.setattr(db_backup, "create_compressed_db_backup", fail_backup)

        resp = api_client.get(
            "/api/admin/db-backup",
            cookies=cookies,
            headers=_SAME_ORIGIN_HEADERS,
        )
        assert resp.status_code == expected_status
        detail = resp.json()["detail"]
        if forbidden_substring is not None:
            assert forbidden_substring not in detail
        if expected_reason == "backup_failed":
            assert detail == "Database backup failed."

        # Single-flight slot must be released on every failure path.
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == expected_reason

    def test_cantopen_on_existing_db_returns_500_not_404(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert temp_db_path.is_file()
        cookies = admin_login(api_client)
        real_connect = sqlite3.connect

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            if kwargs.get("uri"):
                err = sqlite3.OperationalError("unable to open database file")
                err.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
                raise err
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)

        resp = api_client.get(
            "/api/admin/db-backup",
            cookies=cookies,
            headers=_SAME_ORIGIN_HEADERS,
        )
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Database backup failed."
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "backup_failed"

    def test_mid_stream_disconnect_cleans_workdir_and_releases_slot(
        self,
        api_client,
        temp_db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Populate enough incompressible data so the zstd archive spans > 1
        # streaming chunk (65536 bytes) and genuinely aborts before EOF.
        with sqlite3.connect(str(temp_db_path)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS _blob_pad (data BLOB)")
            conn.execute(
                "INSERT INTO _blob_pad (data) VALUES (?)",
                (hashlib.shake_256(b"midstream-disconnect-seed").digest(200_000),),
            )
            conn.commit()

        staged_dirs: list[Path] = []
        real_create = db_backup.create_compressed_db_backup

        def tracking_create(
            db_path: Path,
            *,
            temp_root: Path | None = None,
            cancel_event: threading.Event | None = None,
        ) -> db_backup.DatabaseBackupArtifact:
            artifact = real_create(
                db_path, temp_root=temp_root, cancel_event=cancel_event
            )
            staged_dirs.append(artifact.work_dir)
            return artifact

        monkeypatch.setattr(db_backup, "create_compressed_db_backup", tracking_create)

        from rootcoz.main import app

        body_chunks_seen = 0
        workdir_existed_mid_stream = False

        async def _drive_disconnect() -> None:
            nonlocal body_chunks_seen, workdir_existed_mid_stream
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ]
            )

            async def send(message: dict[str, Any]) -> None:
                nonlocal body_chunks_seen, workdir_existed_mid_stream
                if message["type"] == "http.response.body":
                    body_chunks_seen += 1
                    assert message.get("more_body") is True
                    workdir_existed_mid_stream = staged_dirs[0].exists()
                    raise ConnectionResetError("client closed mid-stream")

            with pytest.raises((ClientDisconnect, ConnectionResetError)):
                await app(scope, _make_asgi_receive(), send)

            # Cleanup and slot release must happen deterministically before
            # asyncio.run() shuts down async generators (no gc.collect()).
            assert not staged_dirs[0].exists()
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive_disconnect())

        assert body_chunks_seen == 1
        assert workdir_existed_mid_stream is True
        assert len(staged_dirs) == 1
        assert not staged_dirs[0].exists()

        # Aborted stream must record stream_interrupted failure, never success.
        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert (
            events[0]["details"]["bytes_sent"]
            < events[0]["details"]["compressed_bytes"]
        )

        # Single-flight slot was released; next backup succeeds.
        cookies = admin_login(api_client)
        next_resp = api_client.get(
            "/api/admin/db-backup",
            cookies=cookies,
            headers=_SAME_ORIGIN_HEADERS,
        )
        assert next_resp.status_code == 200
        assert len(staged_dirs) == 2
        assert not staged_dirs[1].exists()

    @pytest.mark.parametrize("root_path", ["", "/sub"])
    def test_single_chunk_disconnect_on_first_body_frame_audits_zero_bytes_sent(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
        root_path: str,
    ) -> None:
        staged_artifacts: list[db_backup.DatabaseBackupArtifact] = []
        real_create = db_backup.create_compressed_db_backup

        def tracking_create(
            db_path: Path,
            *,
            temp_root: Path | None = None,
            cancel_event: threading.Event | None = None,
        ) -> db_backup.DatabaseBackupArtifact:
            artifact = real_create(
                db_path, temp_root=temp_root, cancel_event=cancel_event
            )
            staged_artifacts.append(artifact)
            return artifact

        monkeypatch.setattr(db_backup, "create_compressed_db_backup", tracking_create)

        from rootcoz.main import app

        body_chunks_seen = 0

        async def _drive_disconnect() -> None:
            nonlocal body_chunks_seen
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                    (b"accept-encoding", b"gzip"),
                ],
                root_path=root_path,
            )

            async def send(message: dict[str, Any]) -> None:
                nonlocal body_chunks_seen
                if message["type"] == "http.response.body":
                    body_chunks_seen += 1
                    assert staged_artifacts[0].compressed_bytes <= 65536
                    assert (
                        len(message.get("body", b""))
                        == staged_artifacts[0].compressed_bytes
                    )
                    raise ConnectionResetError("client closed on first body chunk")

            with pytest.raises((ClientDisconnect, ConnectionResetError)):
                await app(scope, _make_asgi_receive(), send)

            assert not staged_artifacts[0].work_dir.exists()
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive_disconnect())

        assert body_chunks_seen == 1
        assert len(staged_artifacts) == 1
        assert staged_artifacts[0].compressed_bytes <= 65536
        assert not staged_artifacts[0].work_dir.exists()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert events[0]["details"]["bytes_sent"] == 0

    def test_multi_chunk_disconnect_on_final_body_chunk_audits_partial_bytes_sent(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with sqlite3.connect(str(temp_db_path)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS _blob_pad (data BLOB)")
            conn.execute(
                "INSERT INTO _blob_pad (data) VALUES (?)",
                (hashlib.shake_256(b"final-chunk-disconnect-seed").digest(200_000),),
            )
            conn.commit()

        staged_artifacts: list[db_backup.DatabaseBackupArtifact] = []
        real_create = db_backup.create_compressed_db_backup

        def tracking_create(
            db_path: Path,
            *,
            temp_root: Path | None = None,
            cancel_event: threading.Event | None = None,
        ) -> db_backup.DatabaseBackupArtifact:
            artifact = real_create(
                db_path, temp_root=temp_root, cancel_event=cancel_event
            )
            staged_artifacts.append(artifact)
            return artifact

        monkeypatch.setattr(db_backup, "create_compressed_db_backup", tracking_create)

        from rootcoz.main import app

        body_chunks_seen = 0
        delivered_bytes = 0
        failed_on_final_chunk = False

        async def _drive_disconnect() -> None:
            nonlocal body_chunks_seen, delivered_bytes, failed_on_final_chunk
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ]
            )

            async def send(message: dict[str, Any]) -> None:
                nonlocal body_chunks_seen, delivered_bytes, failed_on_final_chunk
                if message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    body_chunks_seen += 1
                    if not message.get("more_body", False) or (
                        body
                        and delivered_bytes + len(body)
                        >= staged_artifacts[0].compressed_bytes
                    ):
                        failed_on_final_chunk = True
                        raise ConnectionResetError("client closed on final body chunk")
                    delivered_bytes += len(body)

            with pytest.raises((ClientDisconnect, ConnectionResetError)):
                await app(scope, _make_asgi_receive(), send)

            assert not staged_artifacts[0].work_dir.exists()
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive_disconnect())

        assert failed_on_final_chunk is True
        assert len(staged_artifacts) == 1
        assert staged_artifacts[0].compressed_bytes > 128 * 1024
        assert body_chunks_seen >= 3
        assert not staged_artifacts[0].work_dir.exists()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert (
            0
            < events[0]["details"]["bytes_sent"]
            < events[0]["details"]["compressed_bytes"]
        )
        assert events[0]["details"]["bytes_sent"] == delivered_bytes

    def test_asgi_2_3_silent_send_disconnect_audits_stream_interrupted(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with sqlite3.connect(str(temp_db_path)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS _blob_pad (data BLOB)")
            conn.execute(
                "INSERT INTO _blob_pad (data) VALUES (?)",
                (hashlib.shake_256(b"asgi-2-3-silent-send-seed").digest(200_000),),
            )
            conn.commit()

        staged_artifacts: list[db_backup.DatabaseBackupArtifact] = []
        real_create = db_backup.create_compressed_db_backup

        def tracking_create(
            db_path: Path,
            *,
            temp_root: Path | None = None,
            cancel_event: threading.Event | None = None,
        ) -> db_backup.DatabaseBackupArtifact:
            artifact = real_create(
                db_path, temp_root=temp_root, cancel_event=cancel_event
            )
            staged_artifacts.append(artifact)
            return artifact

        monkeypatch.setattr(db_backup, "create_compressed_db_backup", tracking_create)

        from rootcoz.main import app

        body_chunks_seen = 0
        disconnected = False

        async def _drive_disconnect() -> None:
            nonlocal body_chunks_seen, disconnected
            disconnect_event = asyncio.Event()
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ],
                spec_version="2.3",
            )
            receive = _make_asgi_receive(disconnect_event)

            async def send(message: dict[str, Any]) -> None:
                nonlocal body_chunks_seen, disconnected
                if disconnected:
                    return
                if message["type"] == "http.response.body":
                    body_chunks_seen += 1
                    assert message.get("more_body") is True
                    disconnected = True
                    disconnect_event.set()
                    return

            # Uvicorn's RequestResponseCycle silently drops post-disconnect
            # send() calls without raising ConnectionResetError.
            await app(scope, receive, send)

            assert not staged_artifacts[0].work_dir.exists()
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive_disconnect())

        assert disconnected is True
        assert body_chunks_seen == 1
        assert len(staged_artifacts) == 1
        assert staged_artifacts[0].compressed_bytes > 128 * 1024
        assert not staged_artifacts[0].work_dir.exists()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert (
            events[0]["details"]["bytes_sent"]
            < events[0]["details"]["compressed_bytes"]
        )

    def test_pre_header_disconnect_cancels_worker_cleans_up_and_audits(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from rootcoz import main as app_main

        worker_entered = threading.Event()
        seen_cancel_events: list[threading.Event | None] = []
        cancel_observed_in_worker = False
        staged_dirs: list[Path] = []
        real_create = db_backup.create_compressed_db_backup

        def waiting_backup(
            db_path: Path,
            *,
            temp_root: Path | None = None,
            cancel_event: threading.Event | None = None,
        ) -> db_backup.DatabaseBackupArtifact:
            nonlocal cancel_observed_in_worker
            seen_cancel_events.append(cancel_event)
            artifact = real_create(db_path, temp_root=temp_root)
            staged_dirs.append(artifact.work_dir)
            worker_entered.set()
            assert cancel_event is not None
            cancel_observed_in_worker = cancel_event.wait(timeout=5.0)
            return artifact

        monkeypatch.setattr(db_backup, "create_compressed_db_backup", waiting_backup)

        sent_statuses: list[int] = []

        async def _drive_pre_header_disconnect() -> None:
            disconnect_event = asyncio.Event()
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ]
            )
            receive = _make_asgi_receive(disconnect_event)

            async def send(message: dict[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    sent_statuses.append(message["status"])

            loop = asyncio.get_running_loop()
            before_bg = set(app_main._background_tasks)
            req_task = asyncio.create_task(app_main.app(scope, receive, send))
            assert await asyncio.to_thread(worker_entered.wait, 5.0)

            bg_tasks = [
                t
                for t in app_main._background_tasks - before_bg
                if t.get_loop() is loop
            ]
            assert len(bg_tasks) == 1

            disconnect_event.set()
            await req_task
            await asyncio.gather(*bg_tasks, return_exceptions=True)

        asyncio.run(_drive_pre_header_disconnect())

        assert cancel_observed_in_worker is True
        assert seen_cancel_events[0] is not None and seen_cancel_events[0].is_set()
        assert sent_statuses == [499]
        assert len(staged_dirs) == 1
        assert not staged_dirs[0].exists()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "client_disconnected"

    def test_request_cancel_holds_slot_until_worker_exits_and_cleans_up(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from rootcoz import main as app_main

        worker_entered = threading.Event()
        release_worker = threading.Event()
        seen_cancel_events: list[threading.Event | None] = []
        staged_dirs: list[Path] = []
        real_create = db_backup.create_compressed_db_backup

        def blocking_once(
            db_path: Path,
            *,
            temp_root: Path | None = None,
            cancel_event: threading.Event | None = None,
        ) -> db_backup.DatabaseBackupArtifact:
            if seen_cancel_events:
                return real_create(
                    db_path, temp_root=temp_root, cancel_event=cancel_event
                )
            seen_cancel_events.append(cancel_event)
            # Stage a real db-backup-* work_dir before pausing so cleanup is verified.
            artifact = real_create(db_path, temp_root=temp_root)
            staged_dirs.append(artifact.work_dir)
            worker_entered.set()
            assert release_worker.wait(timeout=5.0)
            return artifact

        monkeypatch.setattr(db_backup, "create_compressed_db_backup", blocking_once)

        slot_held_while_worker_active = False
        cancel_signalled_to_worker = False

        async def _cancel_while_worker_active() -> None:
            nonlocal slot_held_while_worker_active, cancel_signalled_to_worker
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ]
            )

            async def send(_message: dict[str, Any]) -> None:
                pass

            loop = asyncio.get_running_loop()
            before_bg = set(app_main._background_tasks)
            req_task = asyncio.create_task(
                app_main.app(scope, _make_asgi_receive(), send)
            )
            assert await asyncio.to_thread(worker_entered.wait, 5.0)

            bg_tasks = [
                t
                for t in app_main._background_tasks - before_bg
                if t.get_loop() is loop
            ]
            assert len(bg_tasks) == 1
            req_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await req_task

            # Handler must signal cancellation and keep the slot held until the worker exits.
            cancel_signalled_to_worker = (
                seen_cancel_events[0] is not None and seen_cancel_events[0].is_set()
            )
            slot_held_while_worker_active = not db_backup.try_acquire_backup_slot()
            if not slot_held_while_worker_active:
                db_backup.release_backup_slot()

            release_worker.set()
            await asyncio.gather(*bg_tasks, return_exceptions=True)

        asyncio.run(_cancel_while_worker_active())

        assert cancel_signalled_to_worker is True
        assert slot_held_while_worker_active is True
        assert len(staged_dirs) == 1
        assert not staged_dirs[0].exists()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        # Cancelled pre-streaming request must record client_cancelled failure.
        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "client_cancelled"

        # Once the worker exited, the slot was released and the next backup succeeds.
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

        cookies = admin_login(api_client)
        next_resp = api_client.get(
            "/api/admin/db-backup",
            cookies=cookies,
            headers=_SAME_ORIGIN_HEADERS,
        )
        assert next_resp.status_code == 200
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

    def test_root_path_prefix_bypasses_gzip_and_audits_success(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
    ) -> None:
        from rootcoz.main import app

        status_code: int | None = None
        response_headers: dict[bytes, bytes] = {}
        body_chunks: list[bytes] = []

        async def _drive_download() -> None:
            nonlocal status_code
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                    (b"accept-encoding", b"gzip"),
                ],
                root_path="/sub",
            )

            async def send(message: dict[str, Any]) -> None:
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                    response_headers.update(
                        (k.lower(), v) for k, v in message.get("headers", [])
                    )
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        body_chunks.append(body)

            await app(scope, _make_asgi_receive(), send)

        asyncio.run(_drive_download())

        body = b"".join(body_chunks)
        assert status_code == 200
        assert b"content-encoding" not in response_headers
        assert response_headers[b"content-type"] == b"application/zstd"
        assert len(body) > 0
        assert int(response_headers[b"content-length"]) == len(body)
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "success"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["compressed_bytes"] == len(body)
        assert (
            events[0]["details"]["bytes_sent"]
            == events[0]["details"]["compressed_bytes"]
        )

    def test_root_path_prefix_auth_middleware_rejects_unauth_and_non_admin_consistently(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
    ) -> None:
        from rootcoz.main import app

        async def _send_request(
            headers: list[tuple[bytes, bytes]],
        ) -> tuple[int, dict[str, Any]]:
            status_code: int | None = None
            body_chunks: list[bytes] = []
            scope = _make_db_backup_asgi_scope(headers, root_path="/sub")
            assert scope["root_path"] == "/sub"
            assert scope["path"] == "/sub/api/admin/db-backup"

            async def send(message: dict[str, Any]) -> None:
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        body_chunks.append(body)

            await app(scope, _make_asgi_receive(), send)
            assert status_code is not None
            return status_code, json.loads(b"".join(body_chunks))

        unauth_status, unauth_body = asyncio.run(
            _send_request([(b"host", b"testserver")])
        )
        assert unauth_status == 403
        assert unauth_body == {"detail": "Admin access required"}
        assert _db_backup_audit_events() == []

        _, non_admin_key = asyncio.run(
            storage.create_user("subpath-viewer", role="viewer")
        )
        non_admin_status, non_admin_body = asyncio.run(
            _send_request(
                [
                    (b"authorization", f"Bearer {non_admin_key}".encode()),
                    (b"host", b"testserver"),
                ]
            )
        )
        assert non_admin_status == 403
        assert non_admin_body == {"detail": "Admin access required"}

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["actor"] == "subpath-viewer"
        assert events[0]["outcome"] == "denied"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "admin_required"
