"""Unit and API tests for online SQLite database backup (#734)."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import patch

import httpx
import pytest
import uvicorn
from starlette.requests import ClientDisconnect

from rootcoz import backups, db_backup, monitoring, storage
from rootcoz.config import clear_db_settings_cache, get_settings
from tests.conftest import (
    admin_login,
    build_test_env,
    capture_main_logs,
    make_app_client,
)

_FILENAME_RE = re.compile(r"^rootcoz-results-\d{8}T\d{6}Z\.db\.gz$")
_DISPOSITION_RE = re.compile(
    r'^attachment; filename="rootcoz-results-\d{8}T\d{6}Z\.db\.gz"$'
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


def _choose_work_root(
    db_path: Path, *, temp_root: Path | None, required_bytes: int
) -> Path:
    return db_backup._select_work_root(
        db_path,
        temp_root=temp_root,
        required_bytes=required_bytes,
        accept=lambda candidate: candidate,
    )


def _make_abandoned_staging_dir(
    root: Path, name: str, *, mtime: float | None = None
) -> Path:
    """Create a private ``0o700`` staging dir with a ``0o600`` lock marker."""
    d = root / name
    d.mkdir()
    os.chmod(d, 0o700)
    lock = d / db_backup._STAGING_LOCK_FILENAME
    lock.write_bytes(b"")
    os.chmod(lock, 0o600)
    if mtime is not None:
        os.utime(d, (mtime, mtime))
    return d


def _db_backup_audit_events() -> list[dict[str, Any]]:
    return asyncio.run(storage.list_audit_events(action="admin.db_backup"))["events"]


def _seed_legacy_pre_tool_session_db(
    db_path: Path,
    *,
    sessions: list[tuple[str, str, int, int, str] | dict[str, Any]],
    chat_messages: list[tuple[str, str, str, str, str, str, str]],
    ai_session_sources: list[tuple[str, str, str, str]],
    users: list[tuple[str, str]] | None = None,
    include_sso_columns: bool = False,
) -> None:
    """Seed a pre-``is_tool_session`` SQLite schema for upgrade-migration tests."""
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                api_key_hash TEXT UNIQUE,
                role TEXT NOT NULL DEFAULT 'reviewer',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        if users:
            conn.executemany(
                "INSERT INTO users (username, role) VALUES (?, ?)",
                users,
            )
        sso_cols_ddl = (
            ",\n                auth_provider TEXT,\n                sso_tokens_enc TEXT"
            if include_sso_columns
            else ""
        )
        conn.execute(
            f"""
            CREATE TABLE sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                is_ai_session INTEGER NOT NULL DEFAULT 0,
                role TEXT NOT NULL DEFAULT 'reviewer',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL{sso_cols_ddl}
            )
            """
        )
        for row in sessions:
            if isinstance(row, tuple):
                token, username, is_admin, is_ai_session, role = row
                spec: dict[str, Any] = {
                    "token": token,
                    "username": username,
                    "is_admin": is_admin,
                    "is_ai_session": is_ai_session,
                    "role": role,
                }
            else:
                spec = row
            if "created_at" in spec:
                created_expr = "?"
                created_params: tuple[Any, ...] = (spec["created_at"],)
            else:
                created_offset = spec.get("created_offset", "+0 hours")
                created_expr = (
                    "NULL" if created_offset is None else "datetime('now', ?)"
                )
                created_params = () if created_offset is None else (created_offset,)
            if "expires_at" in spec:
                expires_expr = "?"
                expires_param = spec["expires_at"]
            else:
                expires_expr = "datetime('now', ?)"
                expires_param = spec.get("expires_offset", "+1 hour")
            params: list[Any] = [
                spec["token"],
                spec["username"],
                spec.get("is_admin", 0),
                spec.get("is_ai_session", 0),
                spec.get("role", "reviewer"),
                *created_params,
                expires_param,
            ]
            if include_sso_columns:
                params.extend([spec.get("auth_provider"), spec.get("sso_tokens_enc")])
                conn.execute(
                    "INSERT INTO sessions"
                    " (token, username, is_admin, is_ai_session, role, created_at,"
                    " expires_at, auth_provider, sso_tokens_enc)"
                    f" VALUES (?, ?, ?, ?, ?, {created_expr}, {expires_expr}, ?, ?)",
                    params,
                )
            else:
                conn.execute(
                    "INSERT INTO sessions"
                    " (token, username, is_admin, is_ai_session, role, created_at,"
                    " expires_at)"
                    f" VALUES (?, ?, ?, ?, ?, {created_expr}, {expires_expr})",
                    params,
                )
        conn.execute(
            """
            CREATE TABLE ai_session_sources (
                session_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                provider TEXT NOT NULL,
                credential_source TEXT NOT NULL,
                credential_generation INTEGER
            )
            """
        )
        conn.executemany(
            "INSERT INTO ai_session_sources"
            " (session_id, username, provider, credential_source)"
            " VALUES (?, ?, ?, ?)",
            ai_session_sources,
        )
        conn.execute(
            """
            CREATE TABLE chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                ai_provider TEXT NOT NULL DEFAULT '',
                ai_model TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'completed',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.executemany(
            "INSERT INTO chat_messages"
            " (job_id, role, content, username, ai_provider, session_id, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            chat_messages,
        )
        conn.commit()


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


def _stage_fake_backup_artifact(
    temp_root: Path, size: int
) -> db_backup.DatabaseBackupArtifact:
    """Create a synthetic staged backup artifact of *size* bytes for fast multi-chunk tests."""
    temp_root.mkdir(parents=True, exist_ok=True)
    work_dir = temp_root / f"db-backup-fake-{time.monotonic_ns()}"
    work_dir.mkdir(mode=0o700)
    filename = db_backup.default_backup_filename()
    payload = b"\x00" * size
    archive_path = work_dir / filename
    archive_path.write_bytes(payload)
    return db_backup.DatabaseBackupArtifact(
        work_dir=work_dir,
        archive_path=archive_path,
        filename=filename,
        uncompressed_bytes=size,
        compressed_bytes=size,
        sha256=hashlib.sha256(payload).hexdigest(),
        duration_seconds=0.001,
    )


def _patch_fake_backup_creation(
    monkeypatch: pytest.MonkeyPatch, size: int
) -> list[db_backup.DatabaseBackupArtifact]:
    """Monkeypatch ``create_compressed_db_backup`` to stage *size*-byte artifacts."""
    staged_artifacts: list[db_backup.DatabaseBackupArtifact] = []

    def fake_create(
        _db_path: Path,
        *,
        temp_root: Path | None = None,
        cancel_event: threading.Event | None = None,
    ) -> db_backup.DatabaseBackupArtifact:
        artifact = _stage_fake_backup_artifact(
            temp_root or db_backup.rootcoz_temp_base(), size
        )
        staged_artifacts.append(artifact)
        return artifact

    monkeypatch.setattr(db_backup, "create_compressed_db_backup", fake_create)
    return staged_artifacts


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

                decompressed = gzip.decompress(compressed)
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

    def test_stat_oserror_propagates_while_missing_or_directory_raises_source_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()
        staging = tmp_path / "staging"
        real_stat = os.stat

        for injected in (
            PermissionError(errno.EACCES, "permission denied"),
            OSError(errno.EIO, "i/o error"),
        ):

            def _fail_stat(
                path: Any, *args: Any, _exc: OSError = injected, **kwargs: Any
            ) -> os.stat_result:
                if os.fspath(path) == os.fspath(db_path):
                    raise _exc
                return real_stat(path, *args, **kwargs)

            monkeypatch.setattr(os, "stat", _fail_stat)
            with pytest.raises(type(injected)) as exc_info:
                db_backup.create_compressed_db_backup(db_path, temp_root=staging)
            assert not isinstance(exc_info.value, db_backup.BackupSourceMissingError)
            assert exc_info.value.errno == injected.errno

        monkeypatch.setattr(os, "stat", real_stat)

        dir_as_db = tmp_path / "source" / "dir.db"
        dir_as_db.mkdir()
        with pytest.raises(db_backup.BackupSourceMissingError):
            db_backup.create_compressed_db_backup(dir_as_db, temp_root=staging)

        missing_db = tmp_path / "source" / "missing.db"
        with pytest.raises(db_backup.BackupSourceMissingError):
            db_backup.create_compressed_db_backup(missing_db, temp_root=staging)

        assert _leaked_backup_dirs(staging, db_path.parent) == []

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

    @pytest.mark.parametrize(
        "fallback_stat_err",
        [
            PermissionError(errno.EACCES, "permission denied"),
            OSError(errno.EIO, "i/o error"),
        ],
        ids=["eacces", "eio"],
    )
    def test_cantopen_fallback_stat_io_error_reraises_operational_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        fallback_stat_err: OSError,
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        staging = tmp_path / "staging"
        src_uri = f"{db_path.resolve().as_uri()}?mode=rw"
        real_connect = sqlite3.connect
        real_stat = os.stat
        connect_failed = False
        fallback_stat_calls = 0

        cantopen_err = sqlite3.OperationalError("unable to open database file")
        cantopen_err.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            nonlocal connect_failed
            if kwargs.get("uri") and database == src_uri:
                connect_failed = True
                raise cantopen_err
            return real_connect(database, *args, **kwargs)

        def fake_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            nonlocal fallback_stat_calls
            if connect_failed and os.fspath(path) == os.fspath(db_path):
                fallback_stat_calls += 1
                raise fallback_stat_err
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)
        monkeypatch.setattr(os, "stat", fake_stat)

        with pytest.raises(sqlite3.OperationalError) as exc_info:
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert exc_info.value is cantopen_err
        assert not isinstance(exc_info.value, db_backup.BackupSourceMissingError)
        assert exc_info.value.sqlite_errorcode == sqlite3.SQLITE_CANTOPEN
        assert fallback_stat_calls == 1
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
                    gzip.decompress(artifact.archive_path.read_bytes())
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
            if "immutable=1" in str(database):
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
        chosen = _choose_work_root(db_path, temp_root=primary, required_bytes=required)
        assert chosen == primary

        # Falls back to db_path.parent when primary lacks space.
        free_by_dir[primary.resolve()] = required // 2
        chosen = _choose_work_root(db_path, temp_root=primary, required_bytes=required)
        assert chosen == db_dir

        # Skips symlink primary and falls back to db_path.parent.
        real_target = tmp_path / "real-target"
        real_target.mkdir()
        free_by_dir[real_target.resolve()] = required * 20
        symlink_primary = tmp_path / "symlink-primary"
        symlink_primary.symlink_to(real_target)
        chosen = _choose_work_root(
            db_path, temp_root=symlink_primary, required_bytes=required
        )
        assert chosen == db_dir

        # Skips symlink db_path.parent as well -> BackupStagingError when no real dir remains.
        symlink_db_dir = tmp_path / "symlink-db-dir"
        symlink_db_dir.symlink_to(db_dir)
        with pytest.raises(db_backup.BackupStagingError):
            _choose_work_root(
                symlink_db_dir / "results.db",
                temp_root=symlink_primary,
                required_bytes=required,
            )

    @pytest.mark.parametrize(
        ("fail_all_candidates", "fail_errno"),
        [
            (False, errno.ENOSPC),
            (False, errno.EROFS),
            (True, errno.ENOSPC),
        ],
        ids=[
            "primary-enospc-fallback",
            "primary-erofs-fallback",
            "all-candidates-enospc-raises",
        ],
    )
    def test_staging_mkdir_oserror_falls_back_or_raises_storage_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        fail_all_candidates: bool,
        fail_errno: int,
    ) -> None:
        db_dir = tmp_path / "source"
        db_dir.mkdir(mode=0o700)
        db_path = db_dir / "results.db"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("INSERT INTO items (id, label) VALUES (1, 'fallback-ok')")
            conn.commit()

        primary = tmp_path / "primary"
        primary.mkdir(mode=0o700)

        ample_free = 1024 * 1024 * 1024
        monkeypatch.setattr(
            os,
            "statvfs",
            lambda _path: SimpleNamespace(
                f_bavail=ample_free // 4096, f_frsize=4096, f_flag=0
            ),
        )

        primary_st = os.stat(primary)
        db_dir_st = os.stat(db_dir)
        primary_id = (primary_st.st_dev, primary_st.st_ino)
        db_dir_id = (db_dir_st.st_dev, db_dir_st.st_ino)
        failing_ids = {primary_id, db_dir_id} if fail_all_candidates else {primary_id}

        real_mkdir = os.mkdir
        mkdir_failures = 0

        def _failing_mkdir(
            path: Any, mode: int = 0o777, *, dir_fd: int | None = None
        ) -> None:
            nonlocal mkdir_failures
            if dir_fd is not None:
                st = os.fstat(dir_fd)
                if (st.st_dev, st.st_ino) in failing_ids:
                    mkdir_failures += 1
                    raise OSError(fail_errno, os.strerror(fail_errno))
            real_mkdir(path, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "mkdir", _failing_mkdir)

        if fail_all_candidates:
            with pytest.raises(db_backup.BackupStorageError):
                db_backup.create_compressed_db_backup(db_path, temp_root=primary)
            assert mkdir_failures == 2
            assert _leaked_backup_dirs(primary, db_dir) == []
            assert list(primary.iterdir()) == []
            return

        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=primary)
        try:
            assert mkdir_failures == 1
            assert artifact.work_dir.parent == db_dir
            assert list(primary.iterdir()) == []

            restored = tmp_path / "restored-fallback.db"
            restored.write_bytes(gzip.decompress(artifact.archive_path.read_bytes()))
            with sqlite3.connect(str(restored)) as conn:
                assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                assert conn.execute("SELECT id, label FROM items").fetchall() == [
                    (1, "fallback-ok")
                ]
        finally:
            artifact.cleanup()

        assert _leaked_backup_dirs(primary, db_dir) == []
        assert list(primary.iterdir()) == []

    def test_symlinked_db_includes_target_wal_in_preflight_footprint_and_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        target_dir = tmp_path / "target"
        target_dir.mkdir(mode=0o700)
        real_db = target_dir / "real.db"

        link_dir = tmp_path / "link"
        link_dir.mkdir(mode=0o700)
        link_path = link_dir / "results.db"

        primary = tmp_path / "primary"
        primary.mkdir(mode=0o700)

        conn = sqlite3.connect(str(real_db))
        try:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchall() == [("wal",)]
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, payload TEXT)")
            conn.executemany(
                "INSERT INTO items (id, payload) VALUES (?, ?)",
                [(i, "w" * 1024) for i in range(1, 201)],
            )
            conn.commit()

            link_path.symlink_to(real_db)

            real_wal = Path(f"{real_db}-wal")
            assert real_wal.is_file() and real_wal.stat().st_size > 0
            assert not Path(f"{link_path}-wal").exists()

            db_size = real_db.stat().st_size
            wal_size = real_wal.stat().st_size
            assert (
                db_backup._source_footprint_and_id(link_path)[0] == db_size + wal_size
            )

            db_only_required = db_backup._required_free_bytes(db_size)
            full_required = db_backup._required_free_bytes(db_size + wal_size)
            primary_free = ((db_only_required + 4095) // 4096) * 4096
            assert db_only_required <= primary_free < full_required

            free_by_dir: dict[Path, int] = {
                primary.resolve(): primary_free,
                link_dir.resolve(): full_required * 4,
                target_dir.resolve(): full_required * 4,
            }

            def _fake_statvfs(path: os.PathLike[str] | str) -> Any:
                free_bytes = free_by_dir[Path(path).resolve()]
                return SimpleNamespace(
                    f_bavail=free_bytes // 4096, f_frsize=4096, f_flag=0
                )

            monkeypatch.setattr(os, "statvfs", _fake_statvfs)

            artifact = db_backup.create_compressed_db_backup(
                link_path, temp_root=primary
            )
            try:
                assert artifact.work_dir.parent == link_dir
                assert _leaked_backup_dirs(primary) == []

                restored = tmp_path / "restored-symlink.db"
                restored.write_bytes(
                    gzip.decompress(artifact.archive_path.read_bytes())
                )
                with sqlite3.connect(str(restored)) as check_conn:
                    assert check_conn.execute("PRAGMA integrity_check").fetchall() == [
                        ("ok",)
                    ]
                    assert check_conn.execute(
                        "SELECT COUNT(*) FROM items"
                    ).fetchall() == [(200,)]
            finally:
                artifact.cleanup()

            assert _leaked_backup_dirs(primary, link_dir, target_dir) == []
        finally:
            conn.close()

    def test_default_backup_filename_normalizes_non_utc_timezone_to_utc(self) -> None:
        neg_offset = datetime(
            2026, 4, 15, 23, 30, 45, tzinfo=timezone(timedelta(hours=-5))
        )
        assert (
            db_backup.default_backup_filename(now=neg_offset)
            == "rootcoz-results-20260416T043045Z.db.gz"
        )

        pos_offset = datetime(
            2026, 4, 15, 12, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))
        )
        assert (
            db_backup.default_backup_filename(now=pos_offset)
            == "rootcoz-results-20260415T063000Z.db.gz"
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

        monkeypatch.setattr(
            db_backup.zlib,
            "compressobj",
            lambda *_args, **_kwargs: _EnospcCompressor(),
        )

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

    @pytest.mark.parametrize(
        "stage",
        ["before_start", "during_backup", "during_compress_flush"],
    )
    def test_cancel_event_before_and_during_backup_raises_and_cleans_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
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
        cancel_event = threading.Event()
        stage_triggered = False

        if stage == "before_start":
            cancel_event.set()
            stage_triggered = True
        elif stage == "during_backup":
            real_connect = sqlite3.connect

            class _CancellingSourceConnection(sqlite3.Connection):
                def backup(
                    self, target: sqlite3.Connection, *args: Any, **kwargs: Any
                ) -> None:
                    nonlocal stage_triggered
                    progress = kwargs.get("progress")
                    assert progress is not None
                    stage_triggered = bool(_leaked_backup_dirs(staging))
                    cancel_event.set()
                    progress(0, 1, 2)

            def fake_connect(
                database: str, *args: Any, **kwargs: Any
            ) -> sqlite3.Connection:
                if kwargs.get("uri"):
                    kwargs["factory"] = _CancellingSourceConnection
                return real_connect(database, *args, **kwargs)

            monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)
        else:
            real_compressobj = db_backup.zlib.compressobj

            class _CancellingFlushCompressor:
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    self._inner = real_compressobj(*args, **kwargs)

                def compress(self, data: bytes) -> bytes:
                    return self._inner.compress(data)

                def flush(self) -> bytes:
                    nonlocal stage_triggered
                    stage_triggered = True
                    cancel_event.set()
                    return self._inner.flush()

            monkeypatch.setattr(
                db_backup.zlib, "compressobj", _CancellingFlushCompressor
            )

        with pytest.raises(db_backup.BackupCancelledError):
            db_backup.create_compressed_db_backup(
                db_path, temp_root=staging, cancel_event=cancel_event
            )

        assert stage_triggered is True
        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_reclaim_abandoned_backups_respects_age_and_ignores_symlinks_and_unrelated(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        os.chmod(root, 0o700)
        cutoff = 1_700_000_000.0

        stale_dir = _make_abandoned_staging_dir(root, "db-backup-stale")
        (stale_dir / "snapshot.db").write_bytes(b"leftover")
        os.utime(stale_dir, (cutoff - 60, cutoff - 60))

        fresh_dir = _make_abandoned_staging_dir(
            root, "db-backup-fresh", mtime=cutoff + 60
        )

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
        os.chmod(symlink_root_target, 0o700)
        nested_stale = _make_abandoned_staging_dir(
            symlink_root_target, "db-backup-in-symlink-target", mtime=cutoff - 60
        )
        symlink_root = tmp_path / "symlink-root"
        symlink_root.symlink_to(symlink_root_target)

        assert db_backup.reclaim_abandoned_backups([symlink_root]) == (0, 0)
        assert nested_stale.is_dir()

    def test_reclaim_abandoned_backups_preserves_operator_dirs_without_regular_lock(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        os.chmod(root, 0o700)
        cutoff = 1_700_000_000.0

        # Operator folder without a staging lock file must be ignored.
        operator_dir = root / "db-backup-operator-2026"
        operator_dir.mkdir()
        (operator_dir / "manual.db").write_bytes(b"operator-data")
        os.chmod(operator_dir, 0o700)
        os.utime(operator_dir, (cutoff - 60, cutoff - 60))

        # Folder whose lock marker is a symlink must also be ignored.
        external_lock = tmp_path / "external-lock"
        external_lock.write_bytes(b"outside")
        os.chmod(external_lock, 0o600)
        symlink_lock_dir = root / "db-backup-operator-symlink-lock"
        symlink_lock_dir.mkdir()
        (symlink_lock_dir / "manual.db").write_bytes(b"keep-me")
        (symlink_lock_dir / db_backup._STAGING_LOCK_FILENAME).symlink_to(external_lock)
        os.chmod(symlink_lock_dir, 0o700)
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

    def test_cleanup_staging_dir_with_pinned_fd_clears_payload_when_parent_unopenable(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        real_parent = tmp_path / "real-parent"
        real_parent.mkdir()
        work_dir = real_parent / "db-backup-pinned"
        work_dir.mkdir(mode=0o700)
        os.chmod(work_dir, 0o700)
        (work_dir / "backup.db.gz").write_bytes(b"payload")
        lock_file = work_dir / db_backup._STAGING_LOCK_FILENAME
        lock_file.write_bytes(b"")
        os.chmod(lock_file, 0o600)

        dir_fd = os.open(work_dir, db_backup.DIR_OPEN_FLAGS)
        closed_by_cleanup = False
        try:
            st = os.fstat(dir_fd)
            dir_id = (st.st_dev, st.st_ino)

            symlink_parent = tmp_path / "symlink-parent"
            symlink_parent.symlink_to(real_parent)

            with capture_main_logs(
                caplog, level=logging.WARNING, logger=db_backup.logger
            ):
                closed_by_cleanup = True
                result = db_backup._cleanup_staging_dir(
                    symlink_parent / work_dir.name,
                    None,
                    expected_dir_id=dir_id,
                    dir_fd=dir_fd,
                )
        finally:
            if not closed_by_cleanup:
                os.close(dir_fd)

        assert result.failed == 1
        assert not (work_dir / "backup.db.gz").exists()
        assert list(work_dir.iterdir()) == [lock_file]
        assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600
        assert any(
            record.levelno == logging.WARNING
            and str(symlink_parent) in record.getMessage()
            for record in caplog.records
        )
        with pytest.raises(OSError):
            os.fstat(dir_fd)

    def test_reclaim_abandoned_backups_refuses_swapped_dir_identity_toctou(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        os.chmod(root, 0o700)
        target = _make_abandoned_staging_dir(root, "db-backup-toctou")
        (target / "snapshot.db").write_bytes(b"stale-payload")

        moved = root / "other-moved"
        real_cleanup = db_backup._cleanup_opened_staging_dir
        swapped = False

        def _swap_before_cleanup(*args: Any, **kwargs: Any) -> Any:
            nonlocal swapped
            if not swapped:
                swapped = True
                target.rename(moved)
                target.mkdir()
                (target / "victim.txt").write_bytes(b"do-not-delete")
            return real_cleanup(*args, **kwargs)

        monkeypatch.setattr(
            db_backup, "_cleanup_opened_staging_dir", _swap_before_cleanup
        )

        result = db_backup.reclaim_abandoned_backups(
            [root], older_than=time.time() + 60
        )

        assert swapped is True
        assert result == (0, 1)
        assert target.is_dir()
        assert (target / "victim.txt").read_bytes() == b"do-not-delete"
        assert moved.is_dir()
        assert not (moved / "snapshot.db").exists()
        moved_lock = moved / db_backup._STAGING_LOCK_FILENAME
        assert list(moved.iterdir()) == [moved_lock]
        assert stat.S_IMODE(moved_lock.stat().st_mode) == 0o600

    def test_reclaim_abandoned_backups_removes_nested_dirs_without_following_symlinks(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        os.chmod(root, 0o700)
        external_dir = tmp_path / "external-target"
        external_dir.mkdir()
        (external_dir / "keep.txt").write_bytes(b"intact")

        abandoned = _make_abandoned_staging_dir(root, "db-backup-nested")
        nested = abandoned / "nested"
        nested.mkdir()
        (nested / "sub.bin").write_bytes(b"nested-payload")
        (abandoned / "escape_link").symlink_to(external_dir)

        assert db_backup.reclaim_abandoned_backups(
            [root], older_than=time.time() + 60
        ) == (1, 1)
        assert not abandoned.exists()
        assert external_dir.is_dir()
        assert (external_dir / "keep.txt").read_bytes() == b"intact"

    def test_create_backup_lock_before_publish_protects_initializing_dir_from_reclaim(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (1)")
            conn.commit()

        temp_root = tmp_path / "staging"
        temp_root.mkdir()
        os.chmod(temp_root, 0o700)
        real_flock = db_backup._flock_ex_nb
        reclaim_results: list[tuple[int, int]] = []
        dirs_before_reclaim: list[list[Path]] = []
        dirs_after_reclaim: list[list[Path]] = []

        def _race_before_flock(fd: int) -> None:
            if not reclaim_results:
                dirs_before_reclaim.append(_leaked_backup_dirs(temp_root))
                reclaim_results.append(
                    db_backup.reclaim_abandoned_backups(
                        [temp_root], older_than=time.time() + 60
                    )
                )
                dirs_after_reclaim.append(_leaked_backup_dirs(temp_root))
            real_flock(fd)

        monkeypatch.setattr(db_backup, "_flock_ex_nb", _race_before_flock)

        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=temp_root)
        try:
            assert reclaim_results == [(0, 0)]
            assert len(dirs_before_reclaim[0]) == 1
            assert dirs_after_reclaim[0] == dirs_before_reclaim[0]

            assert artifact.archive_path.is_file()
            compressed = artifact.archive_path.read_bytes()
            assert len(compressed) == artifact.compressed_bytes
            assert hashlib.sha256(compressed).hexdigest() == artifact.sha256
            assert len(gzip.decompress(compressed)) == artifact.uncompressed_bytes

            assert db_backup.reclaim_abandoned_backups(
                [temp_root], older_than=time.time() + 60
            ) == (0, 0)
            assert artifact.work_dir.is_dir()
        finally:
            artifact.cleanup()

        assert not artifact.work_dir.exists()

    def test_create_backup_cleans_init_lock_after_rename_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        temp_root = tmp_path / "staging"
        temp_root.mkdir()
        real_rename = os.rename
        lock_released_before_init_unlink: list[bool] = []
        lock_closed = False
        real_closer_factory = db_backup._make_fd_closer

        def _tracking_closer(fd: int) -> Callable[[], None]:
            close_fn = real_closer_factory(fd)

            def _wrapped() -> None:
                nonlocal lock_closed
                lock_closed = True
                close_fn()

            return _wrapped

        real_unlink = os.unlink

        def _tracking_unlink(path: Any, *, dir_fd: int | None = None) -> None:
            if os.fspath(path) == db_backup._STAGING_LOCK_INIT_FILENAME:
                lock_released_before_init_unlink.append(lock_closed)
            if dir_fd is None:
                real_unlink(path)
            else:
                real_unlink(path, dir_fd=dir_fd)

        def _fail_rename(src: Any, dst: Any, **kwargs: Any) -> None:
            if os.fspath(src) == db_backup._STAGING_LOCK_INIT_FILENAME:
                raise OSError(errno.EIO, "Simulated rename failure")
            real_rename(src, dst, **kwargs)

        monkeypatch.setattr(db_backup, "_make_fd_closer", _tracking_closer)
        monkeypatch.setattr(os, "unlink", _tracking_unlink)
        monkeypatch.setattr(os, "rename", _fail_rename)

        with pytest.raises(OSError, match="Simulated rename failure"):
            db_backup.create_compressed_db_backup(db_path, temp_root=temp_root)

        assert lock_released_before_init_unlink == [True]
        assert _leaked_backup_dirs(temp_root) == []

    def test_reclaim_abandoned_backups_skips_replaced_lock_inode_after_flock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        os.chmod(root, 0o700)
        target = _make_abandoned_staging_dir(root, "db-backup-unlinked-lock")
        lock_path = target / db_backup._STAGING_LOCK_FILENAME
        (target / "snapshot.db").write_bytes(b"keep-me")

        real_flock = db_backup._flock_ex_nb
        replaced = False

        def _replace_lock_after_flock(fd: int) -> None:
            nonlocal replaced
            real_flock(fd)
            if not replaced:
                replaced = True
                lock_path.unlink()
                lock_path.write_bytes(b"replacement")
                os.chmod(lock_path, 0o600)

        monkeypatch.setattr(db_backup, "_flock_ex_nb", _replace_lock_after_flock)

        assert db_backup.reclaim_abandoned_backups(
            [root], older_than=time.time() + 60
        ) == (0, 0)
        assert replaced is True
        assert (target / "snapshot.db").read_bytes() == b"keep-me"

    def test_reclaim_abandoned_backups_ignores_non_private_foreign_or_hardlinked_entries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        os.chmod(root, 0o700)
        future_cutoff = time.time() + 60

        # Non-private (group-readable / group-writable) dirs with 0o600 markers.
        for mode in (0o755, 0o775):
            shared_dir = _make_abandoned_staging_dir(root, f"db-backup-mode-{mode:o}")
            (shared_dir / "manual.db").write_bytes(b"operator-data")
            os.chmod(shared_dir, mode)

        # Private 0o700 dir with a group/world-readable 0o644 marker.
        loose_lock_dir = _make_abandoned_staging_dir(root, "db-backup-loose-lock")
        (loose_lock_dir / "manual.db").write_bytes(b"keep-loose")
        os.chmod(loose_lock_dir / db_backup._STAGING_LOCK_FILENAME, 0o644)

        # Private 0o700 dir with a hard-linked (st_nlink == 2) 0o600 marker.
        hardlinked_dir = _make_abandoned_staging_dir(root, "db-backup-hardlinked")
        (hardlinked_dir / "manual.db").write_bytes(b"keep-hardlink")
        hardlink_alias = tmp_path / "external-hardlink"
        os.link(hardlinked_dir / db_backup._STAGING_LOCK_FILENAME, hardlink_alias)
        assert os.lstat(hardlinked_dir / db_backup._STAGING_LOCK_FILENAME).st_nlink == 2

        assert db_backup.reclaim_abandoned_backups(
            [root], older_than=future_cutoff
        ) == (0, 0)
        for mode in (0o755, 0o775):
            assert (
                root / f"db-backup-mode-{mode:o}" / "manual.db"
            ).read_bytes() == b"operator-data"
        assert (loose_lock_dir / "manual.db").read_bytes() == b"keep-loose"
        assert (hardlinked_dir / "manual.db").read_bytes() == b"keep-hardlink"

        # Foreign-owned private dir (effective UID differs from owner UID).
        foreign_root = tmp_path / "foreign-staging"
        foreign_root.mkdir()
        foreign_dir = _make_abandoned_staging_dir(foreign_root, "db-backup-foreign")
        (foreign_dir / "manual.db").write_bytes(b"keep-foreign")
        fake_uid = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: fake_uid)

        assert db_backup.reclaim_abandoned_backups(
            [foreign_root], older_than=future_cutoff
        ) == (0, 0)
        assert (foreign_dir / "manual.db").read_bytes() == b"keep-foreign"

    def test_reclaim_abandoned_backups_reclaims_genuine_dir_on_shared_parent(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (1)")
            conn.commit()

        shared_parent = tmp_path / "shared-pvc"
        shared_parent.mkdir()
        os.chmod(shared_parent, 0o770)
        assert stat.S_IMODE(shared_parent.stat().st_mode) == 0o770

        artifact = db_backup.create_compressed_db_backup(
            db_path, temp_root=shared_parent
        )
        try:
            staging_container = shared_parent / db_backup._staging_parent_name(
                os.geteuid()
            )
            assert artifact.work_dir.parent == staging_container
            assert stat.S_IMODE(staging_container.stat().st_mode) == 0o700
            assert stat.S_IMODE(artifact.work_dir.stat().st_mode) == 0o700
            lock_path = artifact.work_dir / db_backup._STAGING_LOCK_FILENAME
            assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600

            assert artifact._release_lock is not None
            artifact._release_lock()

            assert db_backup.reclaim_abandoned_backups(
                [shared_parent], older_than=time.time() + 3600
            ) == (1, 1)
            assert not artifact.work_dir.exists()
        finally:
            artifact.cleanup()

    def test_reclaim_abandoned_backups_logs_warning_on_unexpected_root_open_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        denied_root = tmp_path / "denied"
        denied_root.mkdir()
        missing_root = tmp_path / "does-not-exist"
        real_open = os.open

        def _fail_root(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if os.fspath(path) == os.fspath(denied_root):
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", _fail_root)
        with capture_main_logs(caplog, logger=db_backup.logger):
            assert db_backup.reclaim_abandoned_backups([missing_root, denied_root]) == (
                0,
                0,
            )
        warning_messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
            and record.name == db_backup.logger.name
        ]
        assert any(str(denied_root) in msg for msg in warning_messages)
        assert str(missing_root) not in caplog.text

    def test_open_archive_stream_is_single_use_and_fails_after_cleanup(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (42)")
            conn.commit()

        staging = tmp_path / "staging"

        # Case 1: second open_archive_stream() call fails even while file remains on disk.
        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=staging)
        try:
            with artifact.open_archive_stream() as fh:
                payload = fh.read()
            assert len(payload) == artifact.compressed_bytes
            assert hashlib.sha256(payload).hexdigest() == artifact.sha256
            assert artifact.archive_path.is_file()

            with pytest.raises(ValueError, match="already been opened or closed"):
                artifact.open_archive_stream()
        finally:
            artifact.cleanup()

        # Case 2: open_archive_stream() after cleanup() never reopens by pathname.
        artifact_after_cleanup = db_backup.create_compressed_db_backup(
            db_path, temp_root=staging
        )
        decoy_dir = artifact_after_cleanup.work_dir
        decoy_file = artifact_after_cleanup.archive_path
        artifact_after_cleanup.cleanup()
        assert not decoy_dir.exists()

        try:
            decoy_dir.mkdir(parents=True, mode=0o700)
            decoy_file.write_bytes(b"decoy-archive-data")
            with pytest.raises(ValueError, match="already been opened or closed"):
                artifact_after_cleanup.open_archive_stream()
        finally:
            shutil.rmtree(decoy_dir, ignore_errors=True)

        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_choose_work_root_rejects_world_writable_non_sticky_and_accepts_group_or_sticky(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        required = 64 * 1024
        monkeypatch.setattr(
            os,
            "statvfs",
            lambda _path: SimpleNamespace(
                f_bavail=(required * 10) // 4096, f_frsize=4096, f_flag=0
            ),
        )

        world_primary = tmp_path / "world-writable-primary"
        world_primary.mkdir()
        os.chmod(world_primary, 0o777)
        assert stat.S_IMODE(world_primary.stat().st_mode) == 0o777

        world_db_dir = tmp_path / "world-writable-db-dir"
        world_db_dir.mkdir()
        os.chmod(world_db_dir, 0o777)
        assert stat.S_IMODE(world_db_dir.stat().st_mode) == 0o777

        # Both primary and db_path.parent are 0o777 (world-writable, non-sticky) -> rejected.
        with pytest.raises(db_backup.BackupStagingError):
            _choose_work_root(
                world_db_dir / "results.db",
                temp_root=world_primary,
                required_bytes=required,
            )

        # Group-writable 0o770 (e.g. OpenShift PVC) is accepted as fallback and as primary.
        group_dir = tmp_path / "group-writable"
        group_dir.mkdir()
        os.chmod(group_dir, 0o770)
        assert stat.S_IMODE(group_dir.stat().st_mode) == 0o770

        assert (
            _choose_work_root(
                group_dir / "results.db",
                temp_root=world_primary,
                required_bytes=required,
            )
            == group_dir
        )
        assert (
            _choose_work_root(
                world_db_dir / "results.db",
                temp_root=group_dir,
                required_bytes=required,
            )
            == group_dir
        )

        # Sticky world-writable 0o1777 is accepted.
        sticky_primary = tmp_path / "sticky-world-writable"
        sticky_primary.mkdir()
        os.chmod(sticky_primary, 0o1777)
        assert stat.S_IMODE(sticky_primary.stat().st_mode) == 0o1777

        assert (
            _choose_work_root(
                world_db_dir / "results.db",
                temp_root=sticky_primary,
                required_bytes=required,
            )
            == sticky_primary
        )

    def test_choose_work_root_enospc_on_mkdir_raises_storage_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        missing_primary = tmp_path / "missing-primary"
        real_db_dir = tmp_path / "real-db-dir"
        real_db_dir.mkdir()
        symlink_db_dir = tmp_path / "symlink-db-dir"
        symlink_db_dir.symlink_to(real_db_dir)

        real_mkdir = Path.mkdir

        def _enospc_mkdir(
            path_self: Path,
            mode: int = 0o777,
            parents: bool = False,
            exist_ok: bool = False,
        ) -> None:
            if path_self == missing_primary:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_mkdir(path_self, mode=mode, parents=parents, exist_ok=exist_ok)

        monkeypatch.setattr(Path, "mkdir", _enospc_mkdir)

        with pytest.raises(db_backup.BackupStorageError) as exc_info:
            _choose_work_root(
                symlink_db_dir / "results.db",
                temp_root=missing_primary,
                required_bytes=64 * 1024,
            )
        assert not isinstance(exc_info.value, db_backup.BackupStagingError)

    def test_create_backup_pins_sqlite_destination_across_pre_open_staging_dir_swap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not Path("/proc/self/fd").is_dir():
            pytest.skip("/proc/self/fd is unavailable")

        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("INSERT INTO items (id, label) VALUES (1, 'pinned-row')")
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir(mode=0o700)
        moved_dir = tmp_path / "moved-work-dir"
        attacker_dir: Path | None = None
        recorded_mode: int | None = None
        real_connect = sqlite3.connect

        def _swap_before_dst_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            nonlocal attacker_dir, recorded_mode
            if "/proc/self/fd/" in str(database) and "/snapshot.db" in str(database):
                work_dirs = list(staging.glob("db-backup-*"))
                assert len(work_dirs) == 1
                orig_work_dir = work_dirs[0]
                orig_work_dir.rename(moved_dir)
                orig_work_dir.mkdir()
                os.chmod(orig_work_dir, 0o777)
                attacker_dir = orig_work_dir
                recorded_mode = (moved_dir / "snapshot.db").stat().st_mode & 0o777
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", _swap_before_dst_connect)

        artifact: db_backup.DatabaseBackupArtifact | None = None
        try:
            artifact = db_backup.create_compressed_db_backup(db_path, temp_root=staging)
            assert attacker_dir is not None
            assert recorded_mode == 0o600
            assert (attacker_dir / "snapshot.db").exists() is False
            assert list(attacker_dir.iterdir()) == []

            with artifact.open_archive_stream() as fh:
                compressed = fh.read()
            assert len(compressed) == artifact.compressed_bytes
            assert hashlib.sha256(compressed).hexdigest() == artifact.sha256

            restored_db = tmp_path / "restored.db"
            restored_db.write_bytes(gzip.decompress(compressed))
            with sqlite3.connect(str(restored_db)) as conn:
                rows = conn.execute("SELECT id, label FROM items").fetchall()
            assert rows == [(1, "pinned-row")]

            # Cleanup must clear payloads via pinned work_dir_fd while keeping
            # the reclaim lock marker (since rmdir cannot safely run on the
            # swapped entry) and without touching the attacker directory.
            (attacker_dir / "keep.txt").write_bytes(b"untouched")
            moved_lock = moved_dir / db_backup._STAGING_LOCK_FILENAME
            artifact.cleanup()
            assert moved_dir.is_dir()
            assert list(moved_dir.iterdir()) == [moved_lock]
            assert stat.S_IMODE(moved_lock.stat().st_mode) == 0o600
            assert attacker_dir.is_dir()
            assert (attacker_dir / "keep.txt").read_bytes() == b"untouched"

            # Second cleanup is idempotent and leaves attacker_dir untouched.
            artifact.cleanup()
            assert moved_dir.is_dir()
            assert list(moved_dir.iterdir()) == [moved_lock]
            assert attacker_dir.is_dir()
            assert (attacker_dir / "keep.txt").read_bytes() == b"untouched"
        finally:
            if artifact is not None:
                artifact.cleanup()
            shutil.rmtree(moved_dir, ignore_errors=True)
            if attacker_dir is not None:
                shutil.rmtree(attacker_dir, ignore_errors=True)

    def test_create_backup_error_cleans_payload_across_staging_dir_swap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not Path("/proc/self/fd").is_dir():
            pytest.skip("/proc/self/fd is unavailable")

        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("INSERT INTO items (id, label) VALUES (1, 'secret-row')")
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir(mode=0o700)
        moved_dir = tmp_path / "moved-work-dir"
        attacker_dir: Path | None = None
        cancel_event = threading.Event()
        real_connect = sqlite3.connect

        def _swap_and_cancel_on_dst_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            nonlocal attacker_dir
            if "/proc/self/fd/" in str(database) and "/snapshot.db" in str(database):
                work_dirs = list(staging.glob("db-backup-*"))
                assert len(work_dirs) == 1
                orig_work_dir = work_dirs[0]
                orig_work_dir.rename(moved_dir)
                orig_work_dir.mkdir()
                os.chmod(orig_work_dir, 0o777)
                (orig_work_dir / "keep.txt").write_bytes(b"untouched")
                attacker_dir = orig_work_dir
                cancel_event.set()
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(
            db_backup.sqlite3, "connect", _swap_and_cancel_on_dst_connect
        )

        try:
            with pytest.raises(db_backup.BackupCancelledError):
                db_backup.create_compressed_db_backup(
                    db_path, temp_root=staging, cancel_event=cancel_event
                )

            assert attacker_dir is not None
            assert moved_dir.is_dir()
            moved_lock = moved_dir / db_backup._STAGING_LOCK_FILENAME
            assert list(moved_dir.iterdir()) == [moved_lock]
            assert stat.S_IMODE(moved_lock.stat().st_mode) == 0o600
            assert attacker_dir.is_dir()
            assert (attacker_dir / "keep.txt").read_bytes() == b"untouched"
        finally:
            shutil.rmtree(moved_dir, ignore_errors=True)
            if attacker_dir is not None:
                shutil.rmtree(attacker_dir, ignore_errors=True)

    def test_choose_work_root_and_snapshot_target_fail_closed_on_group_writable_without_proc_fd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        required = 64 * 1024
        monkeypatch.setattr(
            os,
            "statvfs",
            lambda _path: SimpleNamespace(
                f_bavail=(required * 10) // 4096, f_frsize=4096, f_flag=0
            ),
        )

        real_is_dir = Path.is_dir
        real_stat = os.stat

        def _fake_is_dir(self: Path) -> bool:
            if self == Path("/proc/self/fd"):
                return False
            return real_is_dir(self)

        def _fake_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if isinstance(path, (str, os.PathLike)) and os.fspath(path).startswith(
                "/proc/self/fd"
            ):
                raise FileNotFoundError(
                    errno.ENOENT, "No such file or directory", os.fspath(path)
                )
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "is_dir", _fake_is_dir)
        monkeypatch.setattr(os, "stat", _fake_stat)

        group_primary = tmp_path / "group-primary"
        group_primary.mkdir()
        os.chmod(group_primary, 0o770)
        assert stat.S_IMODE(group_primary.stat().st_mode) == 0o770

        group_db_dir = tmp_path / "group-db-dir"
        group_db_dir.mkdir()
        os.chmod(group_db_dir, 0o770)
        assert stat.S_IMODE(group_db_dir.stat().st_mode) == 0o770

        with pytest.raises(db_backup.BackupStagingError):
            _choose_work_root(
                group_db_dir / "results.db",
                temp_root=group_primary,
                required_bytes=required,
            )

        private_dir = tmp_path / "private-owner-only"
        private_dir.mkdir()
        os.chmod(private_dir, 0o700)
        assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700

        assert (
            _choose_work_root(
                group_db_dir / "results.db",
                temp_root=private_dir,
                required_bytes=required,
            )
            == private_dir
        )
        assert (
            _choose_work_root(
                private_dir / "results.db",
                temp_root=group_primary,
                required_bytes=required,
            )
            == private_dir
        )

        work_dir = group_primary / "db-backup-group"
        work_dir.mkdir(mode=0o700)
        work_dir_fd = os.open(work_dir, db_backup.DIR_OPEN_FLAGS)
        try:
            work_st = os.fstat(work_dir_fd)
            work_dir_id = (work_st.st_dev, work_st.st_ino)
            with pytest.raises(
                db_backup.BackupStagingError, match="group-writable without sticky bit"
            ):
                db_backup._snapshot_connect_target(work_dir, work_dir_fd, work_dir_id)
        finally:
            os.close(work_dir_fd)

    def test_cancel_event_interrupts_pragma_quick_check_and_cleans_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("PRAGMA synchronous = OFF")
            conn.execute(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT, body TEXT)"
            )
            conn.execute("CREATE INDEX idx_items_label ON items (label)")
            conn.execute("CREATE INDEX idx_items_body ON items (body)")
            conn.execute(
                """
                WITH RECURSIVE cnt(x) AS (
                    SELECT 1
                    UNION ALL
                    SELECT x + 1 FROM cnt WHERE x < 100000
                )
                INSERT INTO items (label, body)
                SELECT printf('row-%06d', x), printf('body-%06d', x)
                FROM cnt
                """
            )
            conn.commit()

        staging = tmp_path / "staging"
        cancel_event = threading.Event()
        interrupt_called = threading.Event()
        recorded_handler_calls: list[tuple[bool, int]] = []
        progress_calls: list[int] = []
        interrupted_errors: list[sqlite3.OperationalError] = []
        real_connect = sqlite3.connect

        class _InterruptingQuickCheckConnection(sqlite3.Connection):
            def set_progress_handler(
                self, handler: Callable[[], int] | None, n: int
            ) -> None:
                recorded_handler_calls.append((handler is not None, n))
                if handler is not None:

                    def _count_progress() -> int:
                        progress_calls.append(1)
                        return handler()

                    super().set_progress_handler(_count_progress, n)
                else:
                    super().set_progress_handler(None, n)

            def interrupt(self) -> None:
                interrupt_called.set()
                super().interrupt()

            def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
                if sql == "PRAGMA quick_check":
                    # Trigger cancellation while OP_IntegrityCk is actively scanning
                    # so cancellation must go through sqlite3_interrupt().
                    timer = threading.Timer(0.001, cancel_event.set)
                    timer.start()
                    try:
                        return super().execute(sql, *args, **kwargs)
                    except sqlite3.OperationalError as exc:
                        interrupted_errors.append(exc)
                        raise
                    finally:
                        timer.cancel()
                        timer.join()
                return super().execute(sql, *args, **kwargs)

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            if "immutable=1" in str(database):
                kwargs["factory"] = _InterruptingQuickCheckConnection
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)

        with pytest.raises(db_backup.BackupCancelledError):
            db_backup.create_compressed_db_backup(
                db_path, temp_root=staging, cancel_event=cancel_event
            )

        assert cancel_event.is_set()
        assert interrupt_called.is_set()
        assert len(interrupted_errors) == 1
        assert (
            getattr(interrupted_errors[0], "sqlite_errorcode", None)
            == sqlite3.SQLITE_INTERRUPT
        )
        assert progress_calls == []
        assert recorded_handler_calls == [
            (True, db_backup._QUICK_CHECK_PROGRESS_STEPS),
            (False, 0),
        ]
        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_create_backup_post_connect_swap_on_wal_source_creates_zero_attacker_sidecars(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not Path("/proc/self/fd").is_dir():
            pytest.skip("/proc/self/fd is unavailable")

        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
            assert mode is not None and str(mode[0]).lower() == "wal"
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.executemany(
                "INSERT INTO items (id, label) VALUES (?, ?)",
                [(1, "wal-row-1"), (2, "wal-row-2")],
            )
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir(mode=0o700)
        moved_dir = tmp_path / "moved-work-dir"
        attacker_dir: Path | None = None
        dst_connected = False
        swapped = False
        real_connect = sqlite3.connect

        class _SwappingSrcConnection(sqlite3.Connection):
            def backup(
                self, target: sqlite3.Connection, *args: Any, **kwargs: Any
            ) -> None:
                nonlocal attacker_dir, swapped
                assert dst_connected
                work_dirs = list(staging.glob("db-backup-*"))
                assert len(work_dirs) == 1
                orig_work_dir = work_dirs[0]
                orig_work_dir.rename(moved_dir)
                orig_work_dir.mkdir()
                os.chmod(orig_work_dir, 0o777)
                attacker_dir = orig_work_dir
                swapped = True
                super().backup(target, *args, **kwargs)

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            nonlocal dst_connected
            db_str = str(database)
            if "/snapshot.db" in db_str:
                dst_connected = True
            elif db_path.name in db_str:
                kwargs["factory"] = _SwappingSrcConnection
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", fake_connect)

        artifact: db_backup.DatabaseBackupArtifact | None = None
        try:
            artifact = db_backup.create_compressed_db_backup(db_path, temp_root=staging)
            assert dst_connected
            assert swapped
            assert attacker_dir is not None
            assert list(attacker_dir.iterdir()) == []

            with artifact.open_archive_stream() as fh:
                compressed = fh.read()
            assert len(compressed) == artifact.compressed_bytes
            assert hashlib.sha256(compressed).hexdigest() == artifact.sha256

            restored_db = tmp_path / "restored.db"
            restored_db.write_bytes(gzip.decompress(compressed))
            with sqlite3.connect(str(restored_db)) as conn:
                rows = conn.execute(
                    "SELECT id, label FROM items ORDER BY id"
                ).fetchall()
            assert rows == [(1, "wal-row-1"), (2, "wal-row-2")]
        finally:
            if artifact is not None:
                artifact.cleanup()
            shutil.rmtree(moved_dir, ignore_errors=True)
            if attacker_dir is not None:
                shutil.rmtree(attacker_dir, ignore_errors=True)

    def test_source_db_replaced_between_preflight_and_connect_raises_staging_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source_dir = tmp_path / "source"
        source_dir.mkdir(mode=0o700)
        db_path = source_dir / "results.db"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE items (label TEXT)")
            conn.execute("INSERT INTO items (label) VALUES ('original')")
            conn.commit()

        replacement_db = source_dir / "replacement.db"
        with sqlite3.connect(str(replacement_db)) as conn:
            conn.execute("CREATE TABLE items (label TEXT)")
            conn.execute("INSERT INTO items (label) VALUES ('swapped')")
            conn.commit()

        orig_st = db_path.stat()
        repl_st = replacement_db.stat()
        assert (orig_st.st_dev, orig_st.st_ino) != (repl_st.st_dev, repl_st.st_ino)

        staging = tmp_path / "staging"
        staging.mkdir(mode=0o700)
        real_connect = sqlite3.connect
        swapped = False

        def _swap_before_src_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            nonlocal swapped
            if not swapped and db_path.name in str(database):
                replacement_db.replace(db_path)
                swapped = True
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", _swap_before_src_connect)

        with pytest.raises(db_backup.BackupStagingError):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert swapped is True
        assert _leaked_backup_dirs(staging, source_dir) == []

    @pytest.mark.parametrize(
        "scenario",
        [
            "rename_decoy_away",
            "unlink_decoy",
            "rename_decoy_away_with_concurrent_open",
            "unlink_decoy_with_concurrent_open",
            "rename_empty_decoy_away",
            "unrelated_file_open_during_punused_reuse",
            "empty_lock_file_open_during_punused_reuse",
        ],
    )
    def test_source_db_swap_and_swap_back_with_preexisting_connection_rejected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        scenario: str,
    ) -> None:
        if not Path("/proc/self/fd").is_dir():
            pytest.skip("/proc/self/fd unavailable on this platform")

        source_dir = tmp_path / "source"
        source_dir.mkdir(mode=0o700)
        db_path = source_dir / "results.db"
        decoy_db = source_dir / "decoy.db"
        empty_decoy_db = source_dir / "empty_decoy.db"
        stashed_db = source_dir / "stashed.db"
        unrelated_file = source_dir / "unrelated.tmp"
        unrelated_file.write_bytes(b"unrelated non-sqlite temp content\n")
        empty_lock_file = source_dir / "concurrent.lock"
        empty_lock_file.write_bytes(b"")
        empty_decoy_db.write_bytes(b"")
        for target, label in ((db_path, "original"), (decoy_db, "decoy")):
            with contextlib.closing(sqlite3.connect(str(target))) as conn:
                conn.execute("CREATE TABLE items (label TEXT)")
                conn.execute("INSERT INTO items (label) VALUES (?)", (label,))
                conn.commit()

        orig_st = db_path.stat()
        source_id = (orig_st.st_dev, orig_st.st_ino)
        decoy_st = decoy_db.stat()
        assert source_id != (decoy_st.st_dev, decoy_st.st_ino)
        is_punused_reuse = scenario in {
            "unrelated_file_open_during_punused_reuse",
            "empty_lock_file_open_during_punused_reuse",
        }

        staging = tmp_path / "staging"
        staging.mkdir(mode=0o700)
        real_connect = sqlite3.connect
        intercepted = False

        with contextlib.ExitStack() as open_handles:

            def _intercept_src_connect(
                database: str, *args: Any, **kwargs: Any
            ) -> sqlite3.Connection:
                nonlocal intercepted
                if not intercepted and db_path.name in str(database):
                    intercepted = True
                    if is_punused_reuse:
                        before = db_backup._snapshot_open_fd_inodes()
                        assert before is not None
                        conn = real_connect(database, *args, **kwargs)
                        after = db_backup._snapshot_open_fd_inodes()
                        assert after is not None
                        new_source_fds = [
                            fd
                            for fd, fd_id in after.items()
                            if fd_id == source_id and before.get(fd) != source_id
                        ]
                        assert new_source_fds == []
                        extra_file = (
                            empty_lock_file
                            if scenario == "empty_lock_file_open_during_punused_reuse"
                            else unrelated_file
                        )
                        open_handles.enter_context(extra_file.open("r+b"))
                        return conn
                    swap_target = (
                        empty_decoy_db
                        if scenario == "rename_empty_decoy_away"
                        else decoy_db
                    )
                    db_path.replace(stashed_db)
                    swap_target.replace(db_path)
                    conn = real_connect(database, *args, **kwargs)
                    if scenario.startswith(("rename_decoy_away", "rename_empty_decoy")):
                        db_path.replace(swap_target)
                    stashed_db.replace(db_path)
                    if scenario == "rename_empty_decoy_away":
                        assert conn.execute("PRAGMA page_count").fetchone() == (0,)
                    if scenario.endswith("_with_concurrent_open"):
                        before = db_backup._snapshot_open_fd_inodes()
                        assert before is not None
                        concurrent = open_handles.enter_context(
                            contextlib.closing(real_connect(str(db_path)))
                        )
                        assert concurrent.execute(
                            "SELECT label FROM items"
                        ).fetchall() == [("original",)]
                        after = db_backup._snapshot_open_fd_inodes()
                        assert after is not None
                        assert any(
                            fd_id == source_id and before.get(fd) != source_id
                            for fd, fd_id in after.items()
                        )
                    return conn
                return real_connect(database, *args, **kwargs)

            monkeypatch.setattr(db_backup.sqlite3, "connect", _intercept_src_connect)

            preexisting = open_handles.enter_context(
                contextlib.closing(real_connect(str(db_path)))
            )
            if is_punused_reuse:
                # Hold a SHARED lock and close a second connection so SQLite's POSIX
                # VFS parks its fd in pUnused for src to reuse without opening a new fd.
                preexisting.execute("BEGIN DEFERRED")
                assert preexisting.execute("SELECT label FROM items").fetchall() == [
                    ("original",)
                ]
                with contextlib.closing(real_connect(str(db_path))) as parked:
                    assert parked.execute("SELECT label FROM items").fetchall() == [
                        ("original",)
                    ]
                artifact = db_backup.create_compressed_db_backup(
                    db_path, temp_root=staging
                )
                artifact.cleanup()
                preexisting.execute("ROLLBACK")
            else:
                assert preexisting.execute("SELECT label FROM items").fetchall() == [
                    ("original",)
                ]
                with pytest.raises(db_backup.BackupStagingError):
                    db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert intercepted is True
        restored_st = db_path.stat()
        assert (restored_st.st_dev, restored_st.st_ino) == source_id
        assert _leaked_backup_dirs(staging, source_dir) == []

    @pytest.mark.parametrize(
        ("extra_name", "extra_bytes", "expect_error"),
        [
            pytest.param("concurrent.lock", b"", False, id="empty-unrelated-lock-file"),
            pytest.param(
                "decoy.db",
                b"SQLite format 3\x00" + b"\x00" * 84,
                True,
                id="sqlite-header-decoy",
            ),
        ],
    )
    def test_verify_open_sqlite_inode_handles_newly_opened_unrelated_fds(
        self,
        tmp_path: Path,
        extra_name: str,
        extra_bytes: bytes,
        expect_error: bool,
    ) -> None:
        if not Path("/proc/self/fd").is_dir():
            pytest.skip("/proc/self/fd unavailable on this platform")

        source_dir = tmp_path / "source"
        source_dir.mkdir(mode=0o700)
        ignore_dir = tmp_path / "staging"
        ignore_dir.mkdir(mode=0o700)
        db_path = source_dir / "results.db"
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute("CREATE TABLE items (label TEXT)")
            conn.execute("INSERT INTO items (label) VALUES ('ok')")
            conn.commit()
        db_st = db_path.stat()
        expected_id = (db_st.st_dev, db_st.st_ino)

        extra_path = source_dir / extra_name
        extra_path.write_bytes(extra_bytes)

        before_fds = db_backup._snapshot_open_fd_inodes()
        assert before_fds is not None

        with (
            contextlib.closing(sqlite3.connect(str(db_path))) as open_db,
            extra_path.open("r+b"),
        ):
            assert open_db.execute("SELECT label FROM items").fetchall() == [("ok",)]
            if expect_error:
                with pytest.raises(db_backup.BackupStagingError, match="replaced"):
                    db_backup._verify_open_sqlite_inode(
                        expected_id=expected_id,
                        expected_path=db_path,
                        error_message="Source database file was replaced before backup opened it",
                        before_fds=before_fds,
                        ignore_dir=ignore_dir,
                        verify_path_stat=True,
                    )
            else:
                db_backup._verify_open_sqlite_inode(
                    expected_id=expected_id,
                    expected_path=db_path,
                    error_message="Source database file was replaced before backup opened it",
                    before_fds=before_fds,
                    ignore_dir=ignore_dir,
                    verify_path_stat=True,
                )

    def test_create_backup_aborts_before_backup_when_dst_fails_inode_canary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE secrets (id INTEGER PRIMARY KEY, token TEXT)")
            conn.execute(
                "INSERT INTO secrets (id, token) VALUES (1, 'sensitive-value')"
            )
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir(mode=0o700)
        decoy_db = tmp_path / "decoy.db"
        decoy_app_id = 0x12345678
        with contextlib.closing(sqlite3.connect(str(decoy_db))) as conn:
            assert conn.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            conn.execute(f"PRAGMA application_id = {decoy_app_id}")
            conn.execute("CREATE TABLE decoy_data (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO decoy_data (id, val) VALUES (1, 'keep-me')")
            conn.commit()
        original_decoy_bytes = decoy_db.read_bytes()
        assert len(original_decoy_bytes) > 0

        redirected = False
        real_connect = sqlite3.connect

        def _redirect_dst_to_decoy(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            nonlocal redirected
            if "/snapshot.db" in str(database):
                redirected = True
                decoy_uri = f"{decoy_db.resolve().as_uri()}?mode=rwc"
                return real_connect(decoy_uri, *args, **kwargs)
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", _redirect_dst_to_decoy)

        with pytest.raises(
            db_backup.BackupStagingError, match="failed inode verification"
        ):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert redirected
        assert _leaked_backup_dirs(staging, db_path.parent) == []
        assert decoy_db.read_bytes() == original_decoy_bytes
        with contextlib.closing(sqlite3.connect(str(decoy_db))) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert conn.execute("PRAGMA application_id").fetchone() == (decoy_app_id,)
            tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            rows = conn.execute("SELECT id, val FROM decoy_data").fetchall()
        assert tables == [("decoy_data",)]
        assert rows == [(1, "keep-me")]

    def test_rename_staging_dir_before_quick_check_succeeds_without_sidecars(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not Path("/proc/self/fd").is_dir():
            pytest.skip("/proc/self/fd unavailable on this platform")

        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchall() == [("wal",)]
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("INSERT INTO items (label) VALUES ('rename-proof')")
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir()
        os.chmod(staging, 0o700)
        renamed_dir = staging / "renamed-before-qc"
        real_connect = db_backup.sqlite3.connect
        real_verify = db_backup._verify_open_snapshot_inode
        entries_before_qc: list[str] = []
        entries_after_qc: list[str] = []

        def _connect_with_rename(database: Any, *args: Any, **kwargs: Any):
            if kwargs.get("uri") and "immutable=1" in str(database):
                work_dirs = list(staging.glob("db-backup-*"))
                assert len(work_dirs) == 1
                os.rename(work_dirs[0], renamed_dir)
                entries_before_qc.extend(p.name for p in renamed_dir.iterdir())
            return real_connect(database, *args, **kwargs)

        def _verify_and_record(*args: Any, **kwargs: Any) -> None:
            entries_after_qc.extend(p.name for p in renamed_dir.iterdir())
            real_verify(*args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", _connect_with_rename)
        monkeypatch.setattr(
            db_backup, "_verify_open_snapshot_inode", _verify_and_record
        )

        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=staging)
        try:
            assert entries_before_qc
            assert entries_after_qc
            entries_final = [p.name for p in renamed_dir.iterdir()]
            for names in (entries_before_qc, entries_after_qc, entries_final):
                assert not any(
                    n.endswith(("-wal", "-shm", "-journal")) for n in names
                ), f"unexpected SQLite sidecars: {names}"

            with artifact.open_archive_stream() as fh:
                raw_db = gzip.decompress(fh.read())
            restored = tmp_path / "restored.db"
            restored.write_bytes(raw_db)
            with contextlib.closing(sqlite3.connect(str(restored))) as rconn:
                assert rconn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                assert rconn.execute("SELECT label FROM items").fetchall() == [
                    ("rename-proof",)
                ]
        finally:
            artifact.cleanup()

    def test_quick_check_decoy_db_swap_raises_staging_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if not Path("/proc/self/fd").is_dir():
            pytest.skip("/proc/self/fd unavailable on this platform")

        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("INSERT INTO items (label) VALUES ('real')")
            conn.commit()

        decoy_path = tmp_path / "decoy.db"
        shutil.copy2(db_path, decoy_path)
        assert decoy_path.stat().st_ino != db_path.stat().st_ino

        staging = tmp_path / "staging"
        staging.mkdir()
        real_connect = db_backup.sqlite3.connect
        intercepted = False

        def _connect_decoy(database: Any, *args: Any, **kwargs: Any):
            nonlocal intercepted
            if kwargs.get("uri") and "immutable=1" in str(database):
                intercepted = True
                decoy_uri = f"{decoy_path.resolve().as_uri()}?mode=ro&immutable=1"
                return real_connect(decoy_uri, uri=True)
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup.sqlite3, "connect", _connect_decoy)

        with pytest.raises(db_backup.BackupStagingError, match=r"(?i)inode"):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert intercepted is True
        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_source_exclusive_lock_during_setup_cancels_promptly(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchall() == [("wal",)]
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("INSERT INTO items (label) VALUES ('initial')")
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir()
        blocker = sqlite3.connect(str(db_path), isolation_level=None)
        cancel_event = threading.Event()
        started = threading.Event()
        caught: list[BaseException] = []

        def _worker() -> None:
            assert db_backup.try_acquire_backup_slot() is True
            try:
                started.set()
                db_backup.create_compressed_db_backup(
                    db_path, temp_root=staging, cancel_event=cancel_event
                )
            except BaseException as exc:  # noqa: BLE001
                caught.append(exc)
            finally:
                db_backup.release_backup_slot()

        try:
            blocker.execute("PRAGMA locking_mode=EXCLUSIVE")
            blocker.execute("BEGIN EXCLUSIVE")
            blocker.execute("INSERT INTO items (label) VALUES ('locked')")

            worker = threading.Thread(target=_worker, daemon=True)
            worker.start()
            assert started.wait(2.0)
            time.sleep(0.15)
            assert worker.is_alive(), "backup should still be blocked on source lock"

            cancel_started = time.monotonic()
            cancel_event.set()
            worker.join(timeout=2.0)
            elapsed = time.monotonic() - cancel_started

            assert not worker.is_alive(), "backup did not abort promptly on cancel"
            assert elapsed < 2.0
            assert len(caught) == 1
            assert isinstance(caught[0], db_backup.BackupCancelledError)
            assert _leaked_backup_dirs(staging, db_path.parent) == []
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()
        finally:
            cancel_event.set()
            with contextlib.suppress(sqlite3.Error):
                blocker.execute("ROLLBACK")
            blocker.close()

    @pytest.mark.parametrize(
        "progress_steps",
        [
            pytest.param(
                [
                    (0, 10, 0.0),
                    (0, 5, 0.0),
                    (0, 10, 0.0),
                    (0, 8, 0.03),
                    (0, 5, 0.03),
                ],
                id="status_ok_non_decreasing_restarts",
            ),
            pytest.param(
                [
                    (0, 10, 0.0),
                    (0, 10, 0.0),
                    (0, 10, 0.03),
                    (0, 4, 0.03),
                    (0, 10, 0.0),
                    (0, 4, 0.03),
                    (0, 4, 0.03),
                ],
                id="progress_resets_timer_before_stall",
            ),
            pytest.param(
                [
                    (sqlite3.SQLITE_BUSY, 10, 0.0),
                    (sqlite3.SQLITE_BUSY, 10, 0.03),
                    (sqlite3.SQLITE_BUSY, 10, 0.03),
                ],
                id="sqlite_busy_streak",
            ),
            pytest.param(
                [
                    (sqlite3.SQLITE_LOCKED, 10, 0.0),
                    (sqlite3.SQLITE_LOCKED, 10, 0.03),
                    (sqlite3.SQLITE_LOCKED, 10, 0.03),
                ],
                id="sqlite_locked_streak",
            ),
        ],
    )
    def test_rollback_journal_backup_restarts_time_out_with_locked_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        progress_steps: list[tuple[int, int, float]],
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            assert conn.execute("PRAGMA journal_mode = DELETE").fetchone() == (
                "delete",
            )
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("INSERT INTO items (label) VALUES ('rollback')")
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir(mode=0o700)
        clock = [100.0]
        calls = 0
        real_connect = sqlite3.connect

        class _RestartingSourceConnection(sqlite3.Connection):
            def backup(
                self, target: sqlite3.Connection, *args: Any, **kwargs: Any
            ) -> None:
                nonlocal calls
                progress = kwargs.get("progress")
                assert progress is not None
                for status, remaining, delta in progress_steps:
                    clock[0] += delta
                    calls += 1
                    progress(status, remaining, 10)

        def _connect_with_restarts(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            if kwargs.get("uri") and db_path.name in str(database):
                kwargs["factory"] = _RestartingSourceConnection
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(db_backup, "_SQLITE_CONNECT_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(db_backup.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(db_backup.sqlite3, "connect", _connect_with_restarts)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert calls == len(progress_steps)
        assert _leaked_backup_dirs(staging, db_path.parent) == []

    def test_group_writable_root_stages_and_reclaims_inside_private_container(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (1)")
            conn.commit()

        root = tmp_path / "group-root"
        root.mkdir()
        os.chmod(root, 0o770)
        assert stat.S_IMODE(root.stat().st_mode) == 0o770

        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=root)
        try:
            container = root / db_backup._staging_parent_name(os.geteuid())
            assert container.is_dir()
            assert stat.S_IMODE(container.stat().st_mode) == 0o700
            assert artifact.work_dir.parent == container
            assert artifact.work_dir.name.startswith("db-backup-")
            assert stat.S_IMODE(artifact.work_dir.stat().st_mode) == 0o700
            assert list(root.glob("db-backup-*")) == []

            abandoned = _make_abandoned_staging_dir(container, "db-backup-stale")
            (abandoned / "snapshot.db").write_bytes(b"stale")
            assert db_backup.reclaim_abandoned_backups(
                [root], older_than=time.time() + 3600
            ) == (1, 1)
            assert not abandoned.exists()
            assert artifact.work_dir.is_dir()
            assert container.is_dir()
            assert stat.S_IMODE(container.stat().st_mode) == 0o700
        finally:
            artifact.cleanup()
        assert not artifact.work_dir.exists()

    def test_reclaim_skips_direct_entries_on_group_writable_root_but_sweeps_private_container(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "group-root"
        root.mkdir()
        os.chmod(root, 0o770)
        assert stat.S_IMODE(root.stat().st_mode) == 0o770

        direct = _make_abandoned_staging_dir(root, "db-backup-direct")
        (direct / "snapshot.db").write_bytes(b"keep-direct")

        container = root / db_backup._staging_parent_name(os.geteuid())
        container.mkdir()
        os.chmod(container, 0o700)
        nested = _make_abandoned_staging_dir(container, "db-backup-in-container")
        (nested / "snapshot.db").write_bytes(b"stale-nested")

        reclaimed, seen = db_backup.reclaim_abandoned_backups(
            [root], older_than=time.time() + 3600
        )

        assert (reclaimed, seen) == (1, 1)
        assert direct.is_dir()
        assert (direct / "snapshot.db").read_bytes() == b"keep-direct"
        assert not nested.exists()
        assert container.is_dir()
        assert stat.S_IMODE(container.stat().st_mode) == 0o700

    @pytest.mark.parametrize(
        "reason", ["group_writable", "wrong_owner", "symlink", "regular_file"]
    )
    def test_unsafe_preexisting_staging_container_raises_without_deleting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
    ) -> None:
        root = tmp_path / "group-root"
        root.mkdir()
        os.chmod(root, 0o770)

        # Place db_path inside root so temp_root == db_path.parent (no safe fallback).
        db_path = root / "results.db"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        container = root / db_backup._staging_parent_name(os.geteuid())
        symlink_target: Path | None = None
        sentinel: Path | None = None
        expected_mode: int | None = None

        if reason == "symlink":
            symlink_target = tmp_path / "symlink-target"
            symlink_target.mkdir()
            os.chmod(symlink_target, 0o700)
            sentinel = symlink_target / "keep.txt"
            sentinel.write_bytes(b"untouched")
            container.symlink_to(symlink_target)
        elif reason == "regular_file":
            container.write_bytes(b"untouched-file")
            os.chmod(container, 0o600)
        else:
            container.mkdir()
            expected_mode = 0o770 if reason == "group_writable" else 0o700
            os.chmod(container, expected_mode)
            sentinel = container / "keep.txt"
            sentinel.write_bytes(b"untouched")

            if reason == "wrong_owner":
                container_st = os.lstat(container)
                real_fstat = os.fstat

                def _spoof_owner_fstat(fd: int) -> Any:
                    st = real_fstat(fd)
                    if (st.st_dev, st.st_ino) == (
                        container_st.st_dev,
                        container_st.st_ino,
                    ):
                        return SimpleNamespace(
                            st_mode=st.st_mode,
                            st_uid=os.geteuid() + 1,
                            st_dev=st.st_dev,
                            st_ino=st.st_ino,
                            st_nlink=st.st_nlink,
                        )
                    return st

                monkeypatch.setattr(os, "fstat", _spoof_owner_fstat)

        with pytest.raises(db_backup.BackupStagingError):
            db_backup.create_compressed_db_backup(db_path, temp_root=root)

        if reason == "symlink":
            assert container.is_symlink()
            assert os.readlink(container) == str(symlink_target)
            assert sentinel is not None and sentinel.read_bytes() == b"untouched"
        elif reason == "regular_file":
            assert container.is_file() and not container.is_symlink()
            assert container.read_bytes() == b"untouched-file"
        else:
            assert container.is_dir()
            assert stat.S_IMODE(container.stat().st_mode) == expected_mode
            assert sentinel is not None and sentinel.read_bytes() == b"untouched"

    @pytest.mark.parametrize("reason", ["symlink", "group_writable"])
    def test_squatted_temp_root_container_falls_back_to_db_parent_without_touching_container(
        self, tmp_path: Path, reason: str
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        os.chmod(db_path.parent, 0o700)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (42)")
            conn.commit()

        temp_root = tmp_path / "group-temp"
        temp_root.mkdir()
        os.chmod(temp_root, 0o770)

        container = temp_root / db_backup._staging_parent_name(os.geteuid())
        symlink_target: Path | None = None
        if reason == "symlink":
            symlink_target = tmp_path / "symlink-target"
            symlink_target.mkdir()
            os.chmod(symlink_target, 0o700)
            sentinel = symlink_target / "keep.txt"
            sentinel.write_bytes(b"untouched")
            container.symlink_to(symlink_target)
        else:
            container.mkdir()
            os.chmod(container, 0o770)
            sentinel = container / "keep.txt"
            sentinel.write_bytes(b"untouched")

        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=temp_root)
        try:
            assert artifact.work_dir.parent == db_path.parent
            assert artifact.archive_path.is_file()
            raw = gzip.decompress(artifact.archive_path.read_bytes())
            assert len(raw) == artifact.uncompressed_bytes
        finally:
            artifact.cleanup()

        assert not artifact.work_dir.exists()
        if reason == "symlink":
            assert container.is_symlink()
            assert os.readlink(container) == str(symlink_target)
        else:
            assert container.is_dir()
            assert stat.S_IMODE(container.stat().st_mode) == 0o770
        assert sentinel.read_bytes() == b"untouched"

    def test_substituted_group_writable_staging_container_refused_without_stripping_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source_dir = tmp_path / "source"
        source_dir.mkdir()
        os.chmod(source_dir, 0o700)
        db_path = source_dir / "results.db"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        temp_root = tmp_path / "group-temp"
        temp_root.mkdir()
        os.chmod(temp_root, 0o770)

        substituted_dir = tmp_path / "shared-service-dir"
        substituted_dir.mkdir()
        os.chmod(substituted_dir, 0o770)
        sentinel = substituted_dir / "keep.txt"
        sentinel.write_bytes(b"untouched")
        substituted_st = substituted_dir.stat()
        substituted_id = (substituted_st.st_dev, substituted_st.st_ino)

        container_name = db_backup._staging_parent_name(os.geteuid())
        container = temp_root / container_name
        moved_created = tmp_path / "moved-created-container"
        real_mkdir = os.mkdir
        substituted = False

        def _swap_after_mkdir(
            path: Any, mode: int = 0o777, *, dir_fd: int | None = None
        ) -> None:
            nonlocal substituted
            real_mkdir(path, mode, dir_fd=dir_fd)
            if not substituted and os.fspath(path) == container_name:
                container.rename(moved_created)
                substituted_dir.rename(container)
                substituted = True

        monkeypatch.setattr(os, "mkdir", _swap_after_mkdir)

        with pytest.raises(db_backup.BackupStagingError):
            db_backup.create_compressed_db_backup(db_path, temp_root=temp_root)

        assert substituted is True
        assert container.is_dir()
        cur_st = container.stat()
        assert (cur_st.st_dev, cur_st.st_ino) == substituted_id
        assert stat.S_IMODE(cur_st.st_mode) == 0o770
        assert (container / "keep.txt").read_bytes() == b"untouched"
        assert _leaked_backup_dirs(temp_root, source_dir) == []

    @pytest.mark.parametrize("fail_op", ["fchmod", "fstat"])
    def test_staging_container_fstat_or_fchmod_oserror_falls_back_to_db_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_op: str
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        os.chmod(db_path.parent, 0o700)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (7)")
            conn.commit()

        temp_root = tmp_path / "group-temp"
        temp_root.mkdir()
        os.chmod(temp_root, 0o770)
        container = temp_root / db_backup._staging_parent_name(os.geteuid())

        real_fstat = os.fstat
        real_fchmod = os.fchmod
        real_open_parent = db_backup._open_trusted_staging_parent
        injected = False
        primary_errors: list[BaseException] = []

        def _is_primary_container_fd(fd: int) -> bool:
            if not container.exists():
                return False
            st = real_fstat(fd)
            c_st = os.lstat(container)
            return (st.st_dev, st.st_ino) == (c_st.st_dev, c_st.st_ino)

        def _fail_fchmod(fd: int, mode: int) -> None:
            nonlocal injected
            if not injected and _is_primary_container_fd(fd):
                injected = True
                raise OSError(errno.EPERM, "fchmod failed")
            real_fchmod(fd, mode)

        def _fail_fstat(fd: int) -> os.stat_result:
            nonlocal injected
            if not injected and _is_primary_container_fd(fd):
                injected = True
                raise OSError(errno.EIO, "fstat failed")
            return real_fstat(fd)

        def _spy_open_parent(base_dir: Path, *, euid: int) -> tuple[int, Path]:
            try:
                return real_open_parent(base_dir, euid=euid)
            except BaseException as exc:
                if base_dir == temp_root:
                    primary_errors.append(exc)
                raise

        monkeypatch.setattr(db_backup, "_open_trusted_staging_parent", _spy_open_parent)
        if fail_op == "fchmod":
            monkeypatch.setattr(os, "fchmod", _fail_fchmod)
        else:
            monkeypatch.setattr(os, "fstat", _fail_fstat)

        artifact = db_backup.create_compressed_db_backup(db_path, temp_root=temp_root)
        try:
            assert injected is True
            assert len(primary_errors) == 1
            assert isinstance(primary_errors[0], db_backup.BackupStagingError)
            assert artifact.work_dir.parent == db_path.parent
            assert artifact.archive_path.is_file()
            raw = gzip.decompress(artifact.archive_path.read_bytes())
            assert len(raw) == artifact.uncompressed_bytes
        finally:
            artifact.cleanup()

        assert not artifact.work_dir.exists()

    def test_full_temp_root_and_squatted_db_parent_raises_staging_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        os.chmod(db_path.parent, 0o770)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (42)")
            conn.commit()

        temp_root = tmp_path / "full-temp"
        temp_root.mkdir()
        os.chmod(temp_root, 0o700)

        symlink_target = tmp_path / "symlink-target"
        symlink_target.mkdir()
        os.chmod(symlink_target, 0o700)
        container = db_path.parent / db_backup._staging_parent_name(os.geteuid())
        container.symlink_to(symlink_target)

        real_statvfs = os.statvfs
        free_by_dir = {
            temp_root.resolve(): 0,
            db_path.parent.resolve(): 1024 * 1024 * 1024,
        }

        def fake_statvfs(path: os.PathLike[str] | str) -> Any:
            resolved = Path(path).resolve()
            if resolved in free_by_dir:
                return SimpleNamespace(
                    f_bavail=free_by_dir[resolved] // 4096,
                    f_frsize=4096,
                    f_flag=0,
                )
            return real_statvfs(path)

        monkeypatch.setattr(os, "statvfs", fake_statvfs)

        with pytest.raises(db_backup.BackupStagingError) as exc_info:
            db_backup.create_compressed_db_backup(db_path, temp_root=temp_root)

        assert not isinstance(exc_info.value, db_backup.BackupStorageError)
        msg = str(exc_info.value)
        assert f"{temp_root}: insufficient free space" in msg
        assert (
            f"{db_path.parent}: Failed opening backup staging container {container}"
            in msg
        )
        assert container.is_symlink()
        assert os.readlink(container) == str(symlink_target)

    @pytest.mark.parametrize("st_nlink", [1, 0, 3])
    def test_create_backup_staging_dir_st_nlink_validation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, st_nlink: int
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t (x) VALUES (1)")
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir()
        os.chmod(staging, 0o700)
        staging_st = os.lstat(staging)
        staging_id = (staging_st.st_dev, staging_st.st_ino)

        real_fstat = os.fstat
        spoofed = False

        def _spoof_nlink_fstat(fd: int) -> Any:
            nonlocal spoofed
            st = real_fstat(fd)
            if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) != staging_id:
                spoofed = True
                return SimpleNamespace(
                    st_mode=st.st_mode,
                    st_uid=st.st_uid,
                    st_dev=st.st_dev,
                    st_ino=st.st_ino,
                    st_nlink=st_nlink,
                )
            return st

        monkeypatch.setattr(os, "fstat", _spoof_nlink_fstat)

        if st_nlink == 1:
            artifact = db_backup.create_compressed_db_backup(db_path, temp_root=staging)
            try:
                assert spoofed is True
                assert artifact.archive_path.is_file()
            finally:
                artifact.cleanup()
        else:
            with pytest.raises(
                db_backup.BackupStagingError, match=r"privacy/owner/link check"
            ):
                db_backup.create_compressed_db_backup(db_path, temp_root=staging)
            assert spoofed is True

    def test_restore_staging_lock_marker_uses_o_excl_on_existing_file(
        self, tmp_path: Path
    ) -> None:
        work_dir = tmp_path / "db-backup-existing-lock"
        work_dir.mkdir(mode=0o700)
        lock_path = work_dir / db_backup._STAGING_LOCK_FILENAME
        lock_path.write_bytes(b"existing-marker")
        os.chmod(lock_path, 0o644)
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o644

        dir_fd = os.open(work_dir, db_backup.DIR_OPEN_FLAGS)
        try:
            db_backup._restore_staging_lock_marker(dir_fd, work_dir)
        finally:
            os.close(dir_fd)

        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o644
        assert lock_path.read_bytes() == b"existing-marker"

    def test_substituted_nonempty_service_dir_raises_and_leaves_contents_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "source" / "results.db"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()

        staging = tmp_path / "staging"
        staging.mkdir()
        os.chmod(staging, 0o700)

        victim_dir = tmp_path / "service-owned-nonempty"
        victim_dir.mkdir()
        os.chmod(victim_dir, 0o700)
        sentinel = victim_dir / "sentinel.dat"
        sentinel.write_bytes(b"precious-data")
        os.chmod(sentinel, 0o640)

        real_open = os.open
        substituted = False

        def _open_victim_on_work_dir(
            path: Any, flags: int, *args: Any, **kwargs: Any
        ) -> int:
            nonlocal substituted
            if (
                not substituted
                and isinstance(path, str)
                and path.startswith("db-backup-")
                and kwargs.get("dir_fd") is not None
            ):
                substituted = True
                return real_open(victim_dir, flags)
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", _open_victim_on_work_dir)

        with pytest.raises(db_backup.BackupStagingError, match=r"not empty"):
            db_backup.create_compressed_db_backup(db_path, temp_root=staging)

        assert substituted is True
        assert victim_dir.is_dir()
        assert stat.S_IMODE(victim_dir.stat().st_mode) == 0o700
        assert list(victim_dir.iterdir()) == [sentinel]
        assert sentinel.read_bytes() == b"precious-data"
        assert stat.S_IMODE(sentinel.stat().st_mode) == 0o640

    def test_cleanup_transient_rmdir_ebusy_restores_lock_and_allows_reclaim(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        os.chmod(root, 0o700)
        work_dir = _make_abandoned_staging_dir(root, "db-backup-ebusy")
        (work_dir / "backup.db.gz").write_bytes(b"payload")

        real_rmdir = os.rmdir
        failed_once = False

        def _ebusy_rmdir(path: Any, *, dir_fd: int | None = None) -> None:
            nonlocal failed_once
            if not failed_once and os.fspath(path) == work_dir.name:
                failed_once = True
                raise OSError(errno.EBUSY, "busy")
            if dir_fd is None:
                real_rmdir(path)
            else:
                real_rmdir(path, dir_fd=dir_fd)

        monkeypatch.setattr(os, "rmdir", _ebusy_rmdir)
        result = db_backup._cleanup_staging_dir(work_dir, None)

        assert failed_once is True
        assert result.failed > 0
        assert work_dir.is_dir()
        assert not (work_dir / "backup.db.gz").exists()
        lock_path = work_dir / db_backup._STAGING_LOCK_FILENAME
        assert list(work_dir.iterdir()) == [lock_path]
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600

        # Restored lock marker must be unlocked so later reclaim can acquire it.
        lock_fd = os.open(lock_path, db_backup._LOCK_OPEN_FLAGS)
        try:
            db_backup._flock_ex_nb(lock_fd)
        finally:
            os.close(lock_fd)

        monkeypatch.setattr(os, "rmdir", real_rmdir)
        assert db_backup.reclaim_abandoned_backups(
            [root], older_than=time.time() + 60
        ) == (1, 1)
        assert not work_dir.exists()

    @pytest.mark.parametrize("race_point", ["lstat", "rmdir"])
    def test_cleanup_moved_dir_enoent_while_linked_preserves_lock_and_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race_point: str
    ) -> None:
        root = tmp_path / "staging"
        root.mkdir()
        os.chmod(root, 0o700)
        target = _make_abandoned_staging_dir(root, f"db-backup-moved-{race_point}")
        (target / "snapshot.db").write_bytes(b"stale-payload")
        moved = tmp_path / f"moved-elsewhere-{race_point}"

        results: list[db_backup.DeleteResult] = []
        real_cleanup = db_backup._cleanup_opened_staging_dir
        real_rmdir = os.rmdir
        moved_once = False

        def _capture_cleanup(*args: Any, **kwargs: Any) -> db_backup.DeleteResult:
            nonlocal moved_once
            if race_point == "lstat" and not moved_once:
                moved_once = True
                target.rename(moved)
            res = real_cleanup(*args, **kwargs)
            results.append(res)
            return res

        def _move_before_rmdir(path: Any, *, dir_fd: int | None = None) -> None:
            nonlocal moved_once
            if not moved_once and os.fspath(path) == target.name:
                moved_once = True
                target.rename(moved)
            if dir_fd is None:
                real_rmdir(path)
            else:
                real_rmdir(path, dir_fd=dir_fd)

        monkeypatch.setattr(db_backup, "_cleanup_opened_staging_dir", _capture_cleanup)
        if race_point == "rmdir":
            monkeypatch.setattr(os, "rmdir", _move_before_rmdir)

        reclaimed, seen = db_backup.reclaim_abandoned_backups(
            [root], older_than=time.time() + 60
        )

        assert moved_once is True
        assert (reclaimed, seen) == (0, 1)
        assert len(results) == 1
        assert results[0].failed > 0
        assert not target.exists()
        assert moved.is_dir()
        assert os.stat(moved).st_nlink > 0
        assert not (moved / "snapshot.db").exists()
        moved_lock = moved / db_backup._STAGING_LOCK_FILENAME
        assert list(moved.iterdir()) == [moved_lock]
        assert stat.S_IMODE(moved_lock.stat().st_mode) == 0o600

    def test_cleanup_opened_staging_dir_refuses_non_rename_safe_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shared_parent = tmp_path / "shared-parent"
        shared_parent.mkdir()
        os.chmod(shared_parent, 0o770)
        assert stat.S_IMODE(shared_parent.stat().st_mode) == 0o770

        work_dir = _make_abandoned_staging_dir(shared_parent, "db-backup-shared")
        (work_dir / "snapshot.db").write_bytes(b"payload")
        lock_path = work_dir / db_backup._STAGING_LOCK_FILENAME

        real_unlink = os.unlink
        real_rmdir = os.rmdir
        unlinked_names: list[str] = []
        rmdir_calls: list[str] = []

        def _spy_unlink(path: Any, *, dir_fd: int | None = None) -> None:
            unlinked_names.append(os.fspath(path))
            if dir_fd is None:
                real_unlink(path)
            else:
                real_unlink(path, dir_fd=dir_fd)

        def _spy_rmdir(path: Any, *, dir_fd: int | None = None) -> None:
            rmdir_calls.append(os.fspath(path))
            if dir_fd is None:
                real_rmdir(path)
            else:
                real_rmdir(path, dir_fd=dir_fd)

        monkeypatch.setattr(os, "unlink", _spy_unlink)
        monkeypatch.setattr(os, "rmdir", _spy_rmdir)

        parent_fd = os.open(shared_parent, db_backup.DIR_OPEN_FLAGS)
        dir_fd: int | None = None
        try:
            dir_fd = os.open(work_dir.name, db_backup.DIR_OPEN_FLAGS, dir_fd=parent_fd)
            work_st = os.fstat(dir_fd)
            result = db_backup._cleanup_opened_staging_dir(
                work_dir,
                None,
                dir_fd=dir_fd,
                parent_fd=parent_fd,
                entry_name=work_dir.name,
                expected_dir_id=(work_st.st_dev, work_st.st_ino),
            )
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
            os.close(parent_fd)

        assert result.failed == 1
        assert db_backup._STAGING_LOCK_FILENAME not in unlinked_names
        assert rmdir_calls == []
        assert work_dir.is_dir()
        assert not (work_dir / "snapshot.db").exists()
        assert lock_path.is_file()
        assert list(work_dir.iterdir()) == [lock_path]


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

    def test_openapi_declares_binary_gzip_response_schema(self) -> None:
        from rootcoz.main import app

        content = app.openapi()["paths"]["/api/admin/db-backup"]["get"]["responses"][
            "200"
        ]["content"]
        assert content["application/gzip"] == {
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
        assert resp.headers["content-type"] == "application/gzip"
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

    def test_admin_backup_streams_valid_gzip_without_double_encoding_and_audits(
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
        assert resp.headers["content-type"] == "application/gzip"
        assert resp.headers["cache-control"] == "no-store"
        assert "content-encoding" not in resp.headers
        assert _DISPOSITION_RE.match(resp.headers["content-disposition"])

        body = resp.content
        assert len(body) > 0
        assert body[:2] == b"\x1f\x8b"
        assert int(resp.headers["content-length"]) == len(body)
        expected_sha = hashlib.sha256(body).hexdigest()
        assert resp.headers["x-backup-sha256"] == expected_sha

        decompressed = gzip.decompress(body)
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

    @pytest.mark.parametrize(
        ("credential_kind", "expected_status"),
        [
            ("bootstrap_admin_key", 404),
            ("session_cookie", 403),
            ("stored_api_key", 403),
        ],
        ids=["bootstrap-admin-key", "session-cookie", "stored-api-key"],
    )
    def test_missing_db_backup_request_never_creates_db_files(
        self,
        api_client,
        tmp_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
        credential_kind: str,
        expected_status: int,
    ) -> None:
        headers: dict[str, str] = {}
        cookies: dict[str, str] = {}
        if credential_kind == "bootstrap_admin_key":
            headers = {"Authorization": f"Bearer {_ADMIN_KEY}"}
        elif credential_kind == "session_cookie":
            token = asyncio.run(
                storage.create_session("admin", is_admin=True, role="admin")
            )
            cookies = {"rootcoz_session": token}
            headers = dict(_SAME_ORIGIN_HEADERS)
        elif credential_kind == "stored_api_key":
            _, user_api_key = asyncio.run(
                storage.create_user("admin-backup", role="admin")
            )
            headers = {"Authorization": f"Bearer {user_api_key}"}

        missing_db = tmp_path / f"missing-{credential_kind}.db"
        for suffix in ("", "-wal", "-shm"):
            assert not Path(f"{missing_db}{suffix}").exists()
        monkeypatch.setattr(storage, "DB_PATH", missing_db)

        resp = api_client.get(
            "/api/admin/db-backup",
            headers=headers,
            cookies=cookies,
        )
        assert resp.status_code == expected_status
        assert resp.json().get("detail")
        for suffix in ("", "-wal", "-shm"):
            assert not Path(f"{missing_db}{suffix}").exists()
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()
        assert _leaked_backup_dirs(_isolate_backup_state, missing_db.parent) == []

    @pytest.mark.parametrize(
        "is_ai_session",
        [False, True],
        ids=["tool-session", "ai-session"],
    )
    def test_internal_tool_sessions_are_forbidden_and_audited(
        self,
        api_client,
        temp_db_path: Path,
        is_ai_session: bool,
    ) -> None:
        from rootcoz import main

        auth_header = asyncio.run(
            main._create_ai_auth_header(
                "admin", is_admin=True, is_ai_session=is_ai_session
            )
        )
        assert auth_header.startswith("Bearer ")
        session = asyncio.run(
            storage.get_session(auth_header.removeprefix("Bearer ").strip())
        )
        assert session is not None
        assert session["is_tool_session"] is True
        assert session["is_ai_session"] is is_ai_session

        resp = api_client.get(
            "/api/admin/db-backup",
            headers={"Authorization": auth_header},
        )
        assert resp.status_code == 403
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["actor"] == "admin"
        assert events[0]["outcome"] == "denied"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "tool_session_forbidden"

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            (
                "POST",
                "/api/admin/users/create",
                {"username": "rogue-admin", "role": "admin"},
            ),
            ("GET", "/api/admin/users", None),
            ("POST", "/api/auth/rotate-key", None),
            ("POST", "/api/auth/sso/device/approve", {"user_code": "ABCD-EFGH"}),
            (
                "POST",
                "/api/auth/sso/device/approve/lookup",
                {"user_code": "ABCD-EFGH"},
            ),
            (
                "POST",
                "/api/admin/server-providers",
                {"provider": "openai", "api_key": "dummy"},  # pragma: allowlist secret
            ),
            (
                "POST",
                "/api/admin/server-providers/openai/rotate-key",
                {"api_key": "dummy"},  # pragma: allowlist secret
            ),
            (
                "PUT",
                "/api/user/tokens",
                {"github_token": "dummy"},  # pragma: allowlist secret
            ),
            (
                "PUT",
                "/api/user/ai-credentials/openai",
                {"api_key": "dummy"},  # pragma: allowlist secret
            ),
        ],
        ids=[
            "create-user",
            "list-users",
            "rotate-key",
            "sso-device-approve",
            "sso-device-approve-lookup",
            "server-providers-upsert",
            "server-providers-rotate-key",
            "user-tokens-put",
            "user-ai-credentials-put",
        ],
    )
    def test_internal_tool_session_blocked_from_credential_and_user_routes(
        self,
        api_client,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        auth_header = self._mint_tool_session_header(
            "admin", is_admin=True, is_ai_session=False
        )

        resp = api_client.request(
            method,
            path,
            json=body,
            headers={"Authorization": auth_header},
        )
        assert resp.status_code == 403
        if path == "/api/admin/users/create":
            assert asyncio.run(storage.get_user_by_username("rogue-admin")) is None

        self._assert_tool_session_denied_audit(actor="admin", method=method, path=path)

    def _mint_tool_session_header(
        self, username: str, *, is_admin: bool, is_ai_session: bool
    ) -> str:
        from rootcoz import main

        auth_header = asyncio.run(
            main._create_ai_auth_header(
                username, is_admin=is_admin, is_ai_session=is_ai_session
            )
        )
        assert auth_header.startswith("Bearer ")
        return auth_header

    @staticmethod
    def _assert_tool_session_denied_audit(
        *, actor: str, method: str, path: str
    ) -> None:
        events = asyncio.run(
            storage.list_audit_events(action="auth.tool_session_denied")
        )["events"]
        assert len(events) == 1
        assert events[0]["action"] == "auth.tool_session_denied"
        assert events[0]["actor"] == actor
        assert events[0]["outcome"] == "denied"
        assert events[0]["target_id"] == path
        assert events[0]["details"]["reason"] == "tool_session_forbidden"
        assert events[0]["details"]["method"] == method

    @pytest.mark.parametrize(
        "is_ai_session",
        [False, True],
        ids=["tool-session", "ai-session"],
    )
    @pytest.mark.parametrize(
        ("method", "path", "params", "body"),
        [
            ("GET", "/api/admin/settings", {"reveal_key": "admin_key"}, None),
            ("GET", "/api/admin/settings", {"reveal_key": "__all__"}, None),
            (
                "GET",
                "/api/admin/settings/export",
                {"include_sensitive": "true"},
                None,
            ),
            (
                "PUT",
                "/api/admin/settings",
                None,
                {"settings": {"log_level": "DEBUG"}},
            ),
            ("PUT", "/api/admin/free-models", None, {"models": []}),
            (
                "POST",
                "/api/admin/support-chat/proposals/test-prop/apply",
                None,
                None,
            ),
        ],
        ids=[
            "reveal-admin-key",
            "reveal-all",
            "export-sensitive",
            "put-settings",
            "put-free-models",
            "apply-support-proposal",
        ],
    )
    def test_tool_and_ai_sessions_blocked_from_admin_settings_routes(
        self,
        api_client,
        is_ai_session: bool,
        method: str,
        path: str,
        params: dict[str, str] | None,
        body: dict[str, Any] | None,
    ) -> None:
        human_resp = api_client.get(
            "/api/admin/settings",
            params={"reveal_key": "admin_key"},
            headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
        )
        assert human_resp.status_code == 200
        assert _ADMIN_KEY in human_resp.text

        auth_header = self._mint_tool_session_header(
            "admin", is_admin=True, is_ai_session=is_ai_session
        )
        session = asyncio.run(
            storage.get_session(auth_header.removeprefix("Bearer ").strip())
        )
        assert session is not None
        assert session["is_tool_session"] is True
        assert session["is_ai_session"] is is_ai_session

        resp = api_client.request(
            method,
            path,
            params=params,
            json=body,
            headers={"Authorization": auth_header},
        )
        assert resp.status_code == 403
        assert _ADMIN_KEY not in resp.text
        if method == "PUT" and path == "/api/admin/settings":
            assert asyncio.run(storage.get_server_setting("log_level")) is None

        self._assert_tool_session_denied_audit(actor="admin", method=method, path=path)

    @pytest.mark.parametrize(
        "is_ai_session",
        [False, True],
        ids=["tool-session", "ai-session"],
    )
    @pytest.mark.parametrize(
        ("integration", "probe_attr", "role", "is_admin"),
        [
            ("github", "_test_github_connection", "reviewer", False),
            ("jira", "_test_jira_connection", "admin", True),
        ],
        ids=["github-reviewer", "jira-admin"],
    )
    def test_tool_and_ai_sessions_blocked_from_user_token_connection_tests(
        self,
        api_client,
        monkeypatch: pytest.MonkeyPatch,
        is_ai_session: bool,
        integration: str,
        probe_attr: str,
        role: str,
        is_admin: bool,
    ) -> None:
        from rootcoz import main

        username = f"token-{role}"
        asyncio.run(storage.create_user(username, role=role))
        asyncio.run(
            storage.save_user_tokens(
                username,
                github_token="ghp-test-token",  # pragma: allowlist secret
                jira_email=f"{username}@example.com",
                jira_token="jira-test-token",  # pragma: allowlist secret
            )
        )

        async def _fail_if_called(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            pytest.fail(f"{probe_attr} must not be invoked for tool/AI sessions")

        monkeypatch.setattr(main, probe_attr, _fail_if_called)

        auth_header = self._mint_tool_session_header(
            username, is_admin=is_admin, is_ai_session=is_ai_session
        )

        path = f"/api/user/tokens/test/{integration}"
        resp = api_client.post(path, headers={"Authorization": auth_header})
        assert resp.status_code == 403
        self._assert_tool_session_denied_audit(actor=username, method="POST", path=path)

    @pytest.mark.parametrize(
        "is_ai_session",
        [False, True],
        ids=["tool-session", "ai-session"],
    )
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/user/identities"),
            ("DELETE", "/api/user/identities/google"),
        ],
        ids=["list-identities", "unlink-google"],
    )
    def test_tool_and_ai_sessions_blocked_from_self_service_identities(
        self,
        api_client,
        is_ai_session: bool,
        method: str,
        path: str,
    ) -> None:
        from rootcoz.auth.approval import default_eligibility_check

        asyncio.run(storage.create_user("alice", role="reviewer"))
        assert asyncio.run(storage.user_has_api_key("alice")) is True
        asyncio.run(
            storage.add_user_identity(
                "alice",
                "google",
                "sub-alice-1",
                email="alice@example.com",
                eligibility_check=default_eligibility_check,
            )
        )

        auth_header = self._mint_tool_session_header(
            "alice", is_admin=False, is_ai_session=is_ai_session
        )

        resp = api_client.request(method, path, headers={"Authorization": auth_header})
        assert resp.status_code == 403
        assert [
            (row["provider"], row["subject"])
            for row in asyncio.run(storage.list_user_identities("alice"))
        ] == [("google", "sub-alice-1")]
        self._assert_tool_session_denied_audit(actor="alice", method=method, path=path)

    @pytest.mark.parametrize(
        ("is_ai_session", "is_tool_session", "allowed"),
        [
            pytest.param(False, True, False, id="chat-tool-session"),
            pytest.param(True, True, False, id="analysis-ai-session"),
            pytest.param(False, False, True, id="human-browser-session"),
        ],
    )
    async def test_sso_link_flow_rejects_tool_and_ai_sessions_in_cookie(
        self,
        temp_db_path: Path,
        is_ai_session: bool,
        is_tool_session: bool,
        allowed: bool,
    ) -> None:
        from rootcoz import main
        from rootcoz.auth.sso import ClaimSet
        from rootcoz.auth.sso import state as sso_state
        from rootcoz.auth.sso.google import GoogleProvider

        sso_env = {
            "SSO_GOOGLE_CLIENT_ID": "test-client-id",
            "SSO_GOOGLE_CLIENT_SECRET": "test-client-secret",  # pragma: allowlist secret
            "PUBLIC_BASE_URL": "https://rootcoz.example",
        }
        claims = ClaimSet(
            subject="sub-alice-admin",
            username_hint="alice-admin",
            email="alice-admin@example.com",
            claims={
                "sub": "sub-alice-admin",
                "email": "alice-admin@example.com",
                "email_verified": True,
            },
            asserts_email_verified=True,
        )

        for client in make_app_client(temp_db_path, sso_env):
            await storage.create_user("alice-admin", role="admin")
            if is_tool_session:
                auth_header = await main._create_ai_auth_header(
                    "alice-admin", is_admin=True, is_ai_session=is_ai_session
                )
                assert auth_header.startswith("Bearer ")
                token = auth_header.removeprefix("Bearer ").strip()
            else:
                token = await storage.create_session(
                    "alice-admin", is_admin=True, role="admin"
                )
            session = await storage.get_session(token)
            assert session is not None
            assert session["is_tool_session"] is is_tool_session
            assert session["is_ai_session"] is is_ai_session
            client.cookies.set("rootcoz_session", token)

            with patch.object(
                GoogleProvider,
                "authorization_url",
                return_value="https://accounts.google.com/o/oauth2/v2/auth?state=xyz",
                autospec=True,
            ) as mock_auth_url:
                start_resp = client.post(
                    "/api/auth/sso/google/login?mode=link&next=/settings",
                    headers=_SAME_ORIGIN_HEADERS,
                    follow_redirects=False,
                )

            if allowed:
                assert start_resp.status_code == 303
                assert start_resp.headers["location"].startswith(
                    "https://accounts.google.com/"
                )
                mock_auth_url.assert_called_once()
            else:
                assert start_resp.status_code == 303
                assert (
                    start_resp.headers["location"]
                    == "/login?sso_error=link_requires_session"
                )
                mock_auth_url.assert_not_called()
                start_refusals = (
                    await storage.list_audit_events(action="auth.sso_login_failed")
                )["events"]
                assert len(start_refusals) == 1
                assert start_refusals[0]["outcome"] == "denied"
                assert start_refusals[0]["target_id"] == "google"
                assert start_refusals[0]["details"]["reason"] == "link_requires_session"

            if allowed:
                attempt = sso_state.open_attempt(
                    start_resp.cookies.get(sso_state.STATE_COOKIE), provider="google"
                )
            else:
                attempt, sealed, _ = sso_state.new_attempt(
                    provider="google",
                    next_path="/settings",
                    ttl_seconds=600,
                    mode=sso_state.MODE_LINK,
                    link_to="alice-admin",
                )
                client.cookies.set(sso_state.STATE_COOKIE, sealed)
            with patch.object(
                GoogleProvider, "exchange", return_value=claims, autospec=True
            ):
                cb_resp = client.get(
                    f"/api/auth/sso/google/callback?code=abc&state={attempt.state}",
                    follow_redirects=False,
                )

            if allowed:
                assert cb_resp.status_code == 303
                assert cb_resp.headers["location"] == "/settings?sso_linked=google"
                assert [
                    i["provider"]
                    for i in await storage.list_user_identities("alice-admin")
                ] == ["google"]
            else:
                assert cb_resp.status_code == 303
                assert (
                    cb_resp.headers["location"]
                    == "/login?sso_error=link_requires_session"
                )
                assert await storage.list_user_identities("alice-admin") == []
                refusals = (
                    await storage.list_audit_events(action="auth.sso_login_failed")
                )["events"]
                assert len(refusals) == 2
                assert all(
                    e["outcome"] == "denied"
                    and e["target_id"] == "google"
                    and e["details"]["reason"] == "link_requires_session"
                    for e in refusals
                )

    def test_regular_admin_session_token_succeeds(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
    ) -> None:
        token = asyncio.run(
            storage.create_session("admin", is_admin=True, role="admin")
        )
        session = asyncio.run(storage.get_session(token))
        assert session is not None
        assert session["is_tool_session"] is False

        resp = api_client.get(
            "/api/admin/db-backup",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/gzip"
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

    @pytest.mark.parametrize(
        "include_sso_columns",
        [
            pytest.param(True, id="with-sso-columns"),
            pytest.param(False, id="pre-sso-columns-schema"),
        ],
    )
    async def test_init_db_migrates_legacy_sessions_missing_is_tool_session_idempotently(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        include_sso_columns: bool,
    ) -> None:
        legacy_db = tmp_path / f"legacy-sessions-{include_sso_columns}.db"
        preserved_specs: list[tuple[str, dict[str, Any]]] = [
            (
                "legacy-long-lived-cli-token",
                {
                    "token": storage._hash_session_token("legacy-long-lived-cli-token"),
                    "username": "admin",
                    "is_admin": 1,
                    "is_ai_session": 0,
                    "role": "admin",
                    "expires_offset": "+720 hours",
                    "auth_provider": None,
                    "sso_tokens_enc": None,
                },
            ),
        ]
        if include_sso_columns:
            preserved_specs.extend(
                [
                    (
                        "legacy-redhat-sso-token",
                        {
                            "token": storage._hash_session_token(
                                "legacy-redhat-sso-token"
                            ),
                            "username": "redhat-user",
                            "is_admin": 0,
                            "is_ai_session": 0,
                            "role": "reviewer",
                            # Even a short 2h TTL SSO session is never an AI tool session.
                            "expires_offset": "+2 hours",
                            "auth_provider": "redhat",
                            "sso_tokens_enc": "encrypted-blob",
                        },
                    ),
                    (
                        "legacy-google-sso-token",
                        {
                            "token": storage._hash_session_token(
                                "legacy-google-sso-token"
                            ),
                            "username": "google-user",
                            "is_admin": 0,
                            "is_ai_session": 0,
                            "role": "reviewer",
                            "expires_offset": "+24 hours",
                            "auth_provider": "google",
                            "sso_tokens_enc": None,
                        },
                    ),
                ]
            )
        revoked_specs: list[tuple[str, dict[str, Any]]] = [
            (
                "legacy-ai-token",
                {
                    "token": storage._hash_session_token("legacy-ai-token"),
                    "username": "alice",
                    "is_admin": 0,
                    "is_ai_session": 1,
                    "role": "reviewer",
                    "expires_offset": "+720 hours",
                    "auth_provider": None,
                    "sso_tokens_enc": None,
                },
            ),
            (
                "legacy-chat-tool-token",
                {
                    "token": storage._hash_session_token("legacy-chat-tool-token"),
                    "username": "alice-admin",
                    "is_admin": 0,
                    "is_ai_session": 0,
                    "role": "reviewer",
                    "expires_offset": "+8 hours",
                    "auth_provider": None,
                    "sso_tokens_enc": None,
                },
            ),
            (
                "legacy-expired-token",
                {
                    "token": storage._hash_session_token("legacy-expired-token"),
                    "username": "expired-user",
                    "is_admin": 0,
                    "is_ai_session": 0,
                    "role": "reviewer",
                    # 720h span so deletion specifically exercises expires_at <= now.
                    "created_offset": "-721 hours",
                    "expires_offset": "-1 hour",
                    "auth_provider": None,
                    "sso_tokens_enc": None,
                },
            ),
            (
                "legacy-null-created-at-token",
                {
                    "token": storage._hash_session_token(
                        "legacy-null-created-at-token"
                    ),
                    "username": "malformed-user",
                    "is_admin": 0,
                    "is_ai_session": 0,
                    "role": "reviewer",
                    "created_offset": None,
                    "expires_offset": "+720 hours",
                    "auth_provider": None,
                    "sso_tokens_enc": None,
                },
            ),
            (
                "legacy-malformed-timestamp-token",
                {
                    "token": storage._hash_session_token(
                        "legacy-malformed-timestamp-token"
                    ),
                    "username": "malformed-ts-user",
                    "is_admin": 0,
                    "is_ai_session": 0,
                    "role": "reviewer",
                    "created_at": "not-a-timestamp",
                    "expires_offset": "+720 hours",
                    "auth_provider": None,
                    "sso_tokens_enc": None,
                },
            ),
        ]
        seeded_sessions = [spec for _, spec in [*preserved_specs, *revoked_specs]]
        seeded_chat_messages = [
            (
                "job-1",
                "assistant",
                "job reply",
                "bob",
                "claude",
                "legacy-job-sid",
                "completed",
            ),
            (
                "job-1",
                "assistant",
                "queued job reply",
                "bob",
                "claude",
                "legacy-job-sid",
                "pending",
            ),
            (
                "__admin_chat__",
                "assistant",
                "admin reply",
                "admin",
                "claude",
                "legacy-admin-chat-sid",
                "completed",
            ),
            (
                "__support_chat__",
                "assistant",
                "support reply",
                "alice-admin",
                "gemini",
                "legacy-support-chat-sid",
                "completed",
            ),
        ]
        # Intentionally omit legacy-support-chat-sid to verify untracked chat
        # session IDs are also inserted as 'revoked'.
        seeded_sources = [
            ("legacy-job-sid", "bob", "claude", "user"),
            ("legacy-admin-chat-sid", "admin", "claude", "server"),
        ]
        _seed_legacy_pre_tool_session_db(
            legacy_db,
            users=[("alice-admin", "admin")],
            sessions=seeded_sessions,
            chat_messages=seeded_chat_messages,
            ai_session_sources=seeded_sources,
            include_sso_columns=include_sso_columns,
        )

        monkeypatch.setattr(storage, "DB_PATH", legacy_db)
        await storage.init_db()

        for revoked_token, _ in revoked_specs:
            assert await storage.get_session(revoked_token) is None

        for preserved_token, spec in preserved_specs:
            session = await storage.get_session(preserved_token)
            assert session is not None
            assert session["username"] == spec["username"]
            assert bool(session["is_admin"]) is bool(spec["is_admin"])
            assert session["auth_provider"] == spec["auth_provider"]
            assert session["is_tool_session"] is False
            assert session["is_ai_session"] is False

        with sqlite3.connect(str(legacy_db)) as conn:
            remaining_tokens = {
                row[0] for row in conn.execute("SELECT token FROM sessions").fetchall()
            }
            assert remaining_tokens == {spec["token"] for _, spec in preserved_specs}
            if include_sso_columns:
                redhat_blob = conn.execute(
                    "SELECT sso_tokens_enc FROM sessions WHERE token = ?",
                    (storage._hash_session_token("legacy-redhat-sso-token"),),
                ).fetchone()
                assert redhat_blob == ("encrypted-blob",)
            chat_rows = conn.execute(
                "SELECT job_id, session_id, session_revoked FROM chat_messages ORDER BY id"
            ).fetchall()
            assert chat_rows == [
                ("job-1", "legacy-job-sid", 1),
                ("job-1", "legacy-job-sid", 1),
                ("__admin_chat__", "legacy-admin-chat-sid", 1),
                ("__support_chat__", "legacy-support-chat-sid", 1),
            ]
            source_rows = dict(
                conn.execute(
                    "SELECT session_id, credential_source FROM ai_session_sources"
                ).fetchall()
            )
            assert source_rows == {
                "legacy-job-sid": "revoked",
                "legacy-admin-chat-sid": "revoked",
                "legacy-support-chat-sid": "revoked",
            }

        migrated_chats = [
            ("job-1", "bob", "legacy-job-sid"),
            ("__admin_chat__", "admin", "legacy-admin-chat-sid"),
            ("__support_chat__", "alice-admin", "legacy-support-chat-sid"),
        ]
        chat_context = await storage.get_chat_context_for_sessions(
            [sid for _, _, sid in migrated_chats]
        )
        assert set(chat_context) == {sid for _, _, sid in migrated_chats}
        for job_id, username, sid in migrated_chats:
            assert chat_context[sid]["job_id"] == job_id
            assert chat_context[sid]["username"] == username
            assert chat_context[sid]["last_activity"]
            assert await storage.get_latest_chat_session(job_id, username) is None
            messages = await storage.get_chat_messages(job_id, username=username)
            assert messages
            assert all(msg["session_id"] == "" for msg in messages)

        pending_messages = await storage.get_pending_chat_messages(
            "job-1", username="bob"
        )
        assert len(pending_messages) == 1
        assert pending_messages[0]["session_id"] == ""

        post_migration_admin_token = await storage.create_session(
            "admin", is_admin=True, role="admin"
        )
        post_migration_user_token = await storage.create_session(
            "bob", is_admin=False, role="reviewer"
        )
        with sqlite3.connect(str(legacy_db)) as conn:
            conn.execute(
                "INSERT INTO chat_messages"
                " (job_id, role, content, username, ai_provider, session_id, session_revoked)"
                " VALUES ('job-2', 'assistant', 'fresh', 'bob', 'claude', 'post-mig-sid', 0)"
            )
            conn.execute(
                "INSERT INTO ai_session_sources"
                " (session_id, username, provider, credential_source)"
                " VALUES ('post-mig-sid', 'bob', 'claude', 'server')"
            )
            conn.commit()

        await storage.init_db()

        for preserved_token, spec in preserved_specs:
            session = await storage.get_session(preserved_token)
            assert session is not None
            assert session["username"] == spec["username"]
            assert session["auth_provider"] == spec["auth_provider"]
            assert session["is_tool_session"] is False

        post_migration_admin = await storage.get_session(post_migration_admin_token)
        assert post_migration_admin is not None
        assert bool(post_migration_admin["is_admin"]) is True
        assert post_migration_admin["is_tool_session"] is False
        assert post_migration_admin["is_ai_session"] is False

        post_migration_user = await storage.get_session(post_migration_user_token)
        assert post_migration_user is not None
        assert bool(post_migration_user["is_admin"]) is False
        assert post_migration_user["is_tool_session"] is False
        assert post_migration_user["is_ai_session"] is False

        with sqlite3.connect(str(legacy_db)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone() == (
                len(preserved_specs) + 2,
            )
            fresh_chat = conn.execute(
                "SELECT session_id, session_revoked FROM chat_messages WHERE job_id = 'job-2'"
            ).fetchone()
            assert fresh_chat == ("post-mig-sid", 0)
            fresh_source = conn.execute(
                "SELECT credential_source FROM ai_session_sources"
                " WHERE session_id = 'post-mig-sid'"
            ).fetchone()
            assert fresh_source == ("server",)

        fresh_latest = await storage.get_latest_chat_session("job-2", "bob")
        assert fresh_latest is not None
        assert fresh_latest["session_id"] == "post-mig-sid"
        fresh_messages = await storage.get_chat_messages("job-2", username="bob")
        assert len(fresh_messages) == 1
        assert fresh_messages[0]["session_id"] == "post-mig-sid"

    def test_concurrent_backup_with_missing_db_returns_409_without_creating_file(
        self,
        api_client,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        missing_db = tmp_path / "missing-concurrent.db"
        assert not missing_db.exists()
        monkeypatch.setattr(storage, "DB_PATH", missing_db)

        assert db_backup.try_acquire_backup_slot() is True
        try:
            with capture_main_logs(caplog, level=logging.INFO):
                resp = api_client.get(
                    "/api/admin/db-backup",
                    headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
                )
        finally:
            db_backup.release_backup_slot()

        assert resp.status_code == 409
        assert not missing_db.exists()
        assert any(
            record.levelno == logging.INFO and "[AUDIT]" in record.getMessage()
            for record in caplog.records
        )

    @pytest.mark.parametrize(
        ("stat_error", "expect_failure"),
        [
            (None, True),
            (PermissionError(errno.EACCES, "permission denied"), True),
            (OSError(errno.EIO, "i/o error"), True),
            (FileNotFoundError(errno.ENOENT, "no such file"), False),
        ],
        ids=["existing-db", "stat-eacces", "stat-eio", "missing-db-enoent"],
    )
    def test_record_audit_create_db_false_reports_write_failure_unless_db_missing(
        self,
        temp_db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        stat_error: OSError | None,
        expect_failure: bool,
    ) -> None:
        from rootcoz import main

        monkeypatch.setattr(storage, "DB_PATH", temp_db_path)
        monkeypatch.setattr(monitoring, "_audit_write_failures", 0)

        async def _fail_insert(*_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
            raise sqlite3.OperationalError("attempt to write a readonly database")

        monkeypatch.setattr(storage, "insert_audit_event", _fail_insert)

        if stat_error is not None:
            real_stat = os.stat

            def _fail_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                if os.fspath(path) == os.fspath(temp_db_path):
                    raise stat_error
                return real_stat(path, *args, **kwargs)

            monkeypatch.setattr(os, "stat", _fail_stat)

        with capture_main_logs(caplog, level=logging.ERROR):
            result = asyncio.run(
                main.record_audit(
                    action="admin.db_backup",
                    actor="admin",
                    message="Admin 'admin' requested database backup",
                    create_db=False,
                )
            )

        assert result is None
        assert monitoring.audit_health_check()["write_failures"] == (
            1 if expect_failure else 0
        )
        error_records = [
            r
            for r in caplog.records
            if r.levelno == logging.ERROR
            and r.exc_info is not None
            and isinstance(r.exc_info[1], sqlite3.OperationalError)
        ]
        assert len(error_records) == (1 if expect_failure else 0)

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
                lambda: db_backup.BackupStagingError(
                    "staging owner mismatch at /mnt/secret-staging/db-backup-1"
                ),
                500,
                "staging_failed",
                "/mnt/secret-staging",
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
        caplog: pytest.LogCaptureFixture,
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

        with capture_main_logs(caplog, level=logging.WARNING):
            resp = api_client.get(
                "/api/admin/db-backup",
                cookies=cookies,
                headers=_SAME_ORIGIN_HEADERS,
            )
        assert resp.status_code == expected_status
        detail = resp.json()["detail"]
        if forbidden_substring is not None:
            assert forbidden_substring not in detail
        if expected_reason == "staging_failed":
            assert detail == "Database backup staging failed."
            assert "disk space" not in detail.lower()
            assert any(
                record.levelno == logging.ERROR
                and "staging_failed" in record.getMessage()
                and "/mnt/secret-staging/db-backup-1" in record.getMessage()
                for record in caplog.records
            )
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

    def test_unsafe_staging_root_returns_500_staging_failed_not_507(
        self,
        tmp_path: Path,
        _isolate_backup_state: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        world_db_dir = tmp_path / "world-writable-db-dir"
        world_db_dir.mkdir()
        db_path = world_db_dir / "results.db"
        _isolate_backup_state.mkdir(parents=True, exist_ok=True)
        os.chmod(_isolate_backup_state, 0o777)
        os.chmod(world_db_dir, 0o777)
        assert stat.S_IMODE(_isolate_backup_state.stat().st_mode) == 0o777
        assert stat.S_IMODE(world_db_dir.stat().st_mode) == 0o777

        with contextlib.contextmanager(make_app_client)(db_path) as client:
            cookies = admin_login(client)
            with capture_main_logs(caplog, level=logging.ERROR):
                resp = client.get(
                    "/api/admin/db-backup",
                    cookies=cookies,
                    headers=_SAME_ORIGIN_HEADERS,
                )

            assert resp.status_code == 500
            detail = resp.json()["detail"]
            assert detail == "Database backup staging failed."
            assert "disk space" not in detail.lower()
            assert str(_isolate_backup_state) not in detail
            assert str(world_db_dir) not in detail
            assert "world-writable" not in resp.text.lower()
            assert str(_isolate_backup_state) not in resp.text
            assert str(world_db_dir) not in resp.text
            assert any(
                record.levelno == logging.ERROR
                and "staging_failed" in record.getMessage()
                and "No safe writable staging directory" in record.getMessage()
                and "world-writable without sticky bit" in record.getMessage()
                for record in caplog.records
            )
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()
            assert _leaked_backup_dirs(_isolate_backup_state, world_db_dir) == []

            events = _db_backup_audit_events()
            assert len(events) == 1
            assert events[0]["outcome"] == "failure"
            assert events[0]["target_id"] == db_path.name
            assert events[0]["details"]["reason"] == "staging_failed"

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
        src_uri = f"{temp_db_path.resolve().as_uri()}?mode=rw"

        def fake_connect(
            database: str, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            # Target only db_backup's source open (uri + isolation_level=None),
            # not storage._connect_db(create=False) used to persist the audit row.
            if (
                kwargs.get("uri")
                and database == src_uri
                and "isolation_level" in kwargs
                and kwargs["isolation_level"] is None
            ):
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
        # Populate enough incompressible data so the gzip archive spans > 1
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

    @pytest.mark.parametrize("root_path", ["", "/sub", "/sub/"])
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

            req_task = asyncio.create_task(app_main.app(scope, receive, send))
            assert await asyncio.to_thread(worker_entered.wait, 5.0)
            assert not app_main._backup_threads_idle()

            disconnect_event.set()
            await req_task
            await app_main._wait_for_backup_threads()
            assert app_main._backup_threads_idle()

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

    @pytest.mark.parametrize(
        ("stat_mode", "expect_insert_called", "expect_write_failures"),
        [
            (None, True, 0),
            (PermissionError(errno.EACCES, "permission denied"), True, 1),
            (OSError(errno.EIO, "i/o error"), True, 1),
            ("unlink", False, 0),
        ],
        ids=["existing-db", "stat-eacces", "stat-eio", "missing-db-enoent"],
    )
    def test_pre_stream_abort_audit_checks_db_missing_off_loop_and_preserves_io_errors(
        self,
        api_client,
        temp_db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        stat_mode: OSError | Literal["unlink"] | None,
        expect_insert_called: bool,
        expect_write_failures: int,
    ) -> None:
        from rootcoz import main as app_main

        monkeypatch.setattr(monitoring, "_audit_write_failures", 0)
        worker_entered = threading.Event()
        abort_started = threading.Event()

        def _waiting_backup(
            db_path: Path,
            *,
            temp_root: Path | None = None,
            cancel_event: threading.Event | None = None,
        ) -> db_backup.DatabaseBackupArtifact:
            worker_entered.set()
            assert cancel_event is not None
            assert cancel_event.wait(timeout=5.0)
            raise db_backup.BackupCancelledError("cancelled")

        real_start_tracked = app_main._start_tracked_backup_thread
        active_tracked_tids: set[int] = set()
        tracked_lock = threading.Lock()

        def _spy_start_tracked(
            fn: Callable[[], Any], *, cancel_event: threading.Event | None = None
        ) -> asyncio.Future[Any]:
            def _wrapped() -> Any:
                tid = threading.get_ident()
                with tracked_lock:
                    active_tracked_tids.add(tid)
                try:
                    return fn()
                finally:
                    with tracked_lock:
                        active_tracked_tids.discard(tid)

            return real_start_tracked(_wrapped, cancel_event=cancel_event)

        real_is_missing = db_backup.is_source_db_missing
        missing_check_calls: list[tuple[int, bool, bool]] = []

        def _spy_is_missing(path: Path, *, reraise_io_errors: bool) -> bool:
            if abort_started.is_set() and path == temp_db_path:
                tid = threading.get_ident()
                with tracked_lock:
                    in_tracked = tid in active_tracked_tids
                missing_check_calls.append((tid, reraise_io_errors, in_tracked))
            return real_is_missing(path, reraise_io_errors=reraise_io_errors)

        real_insert = storage.insert_audit_event
        insert_called = False

        async def _spy_insert(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
            nonlocal insert_called
            if abort_started.is_set():
                insert_called = True
                if isinstance(stat_mode, OSError):
                    raise sqlite3.OperationalError("unable to open database file")
            return await real_insert(*args, **kwargs)

        if isinstance(stat_mode, OSError):
            real_stat = os.stat

            def _fail_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                if abort_started.is_set() and os.fspath(path) == os.fspath(
                    temp_db_path
                ):
                    raise stat_mode
                return real_stat(path, *args, **kwargs)

            monkeypatch.setattr(os, "stat", _fail_stat)

        monkeypatch.setattr(db_backup, "create_compressed_db_backup", _waiting_backup)
        monkeypatch.setattr(
            app_main, "_start_tracked_backup_thread", _spy_start_tracked
        )
        monkeypatch.setattr(db_backup, "is_source_db_missing", _spy_is_missing)
        monkeypatch.setattr(storage, "insert_audit_event", _spy_insert)

        sent_statuses: list[int] = []
        loop_tid: int | None = None

        async def _drive() -> None:
            nonlocal loop_tid
            loop_tid = threading.get_ident()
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

            req_task = asyncio.create_task(app_main.app(scope, receive, send))
            assert await asyncio.to_thread(worker_entered.wait, 5.0)

            if stat_mode == "unlink":
                for suffix in ("", "-wal", "-shm"):
                    with contextlib.suppress(FileNotFoundError):
                        Path(f"{temp_db_path}{suffix}").unlink()
            abort_started.set()
            disconnect_event.set()
            await req_task
            await app_main._wait_for_backup_threads()

        with capture_main_logs(caplog, level=logging.INFO):
            asyncio.run(_drive())

        assert sent_statuses == [499]
        assert loop_tid is not None
        assert len(missing_check_calls) >= 1
        assert all(tid != loop_tid for tid, _, _ in missing_check_calls)
        assert any(
            in_tracked and reraise is False
            for _, reraise, in_tracked in missing_check_calls
        )
        assert insert_called is expect_insert_called
        assert (
            monitoring.audit_health_check()["write_failures"] == expect_write_failures
        )

        if stat_mode is None:
            events = _db_backup_audit_events()
            assert len(events) == 1
            assert events[0]["outcome"] == "failure"
            assert events[0]["details"]["reason"] == "client_disconnected"
        elif stat_mode == "unlink":
            assert not temp_db_path.exists()
            assert any(
                record.levelno == logging.INFO and "[AUDIT]" in record.getMessage()
                for record in caplog.records
            )

    def test_pre_header_disconnect_watcher_exception_aborts_worker_and_returns_499(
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

        async def _drive_watcher_exception() -> None:
            fail_receive_event = asyncio.Event()
            sent_request = False

            async def failing_receive() -> dict[str, Any]:
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                await fail_receive_event.wait()
                raise RuntimeError("transport receive failed")

            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ]
            )

            async def send(message: dict[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    sent_statuses.append(message["status"])

            req_task = asyncio.create_task(app_main.app(scope, failing_receive, send))
            assert await asyncio.to_thread(worker_entered.wait, 5.0)
            assert not app_main._backup_threads_idle()

            fail_receive_event.set()
            await req_task
            await app_main._wait_for_backup_threads()
            assert app_main._backup_threads_idle()

        asyncio.run(_drive_watcher_exception())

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

            req_task = asyncio.create_task(
                app_main.app(scope, _make_asgi_receive(), send)
            )
            assert await asyncio.to_thread(worker_entered.wait, 5.0)
            assert not app_main._backup_threads_idle()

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
            await app_main._wait_for_backup_threads()
            assert app_main._backup_threads_idle()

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

    @pytest.mark.parametrize("root_path", ["/sub", "/sub/"])
    def test_root_path_prefix_bypasses_gzip_and_audits_success(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        root_path: str,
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
                root_path=root_path,
            )
            assert scope["path"] == f"{root_path}/api/admin/db-backup"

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
        assert response_headers[b"content-type"] == b"application/gzip"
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

    @pytest.mark.parametrize(
        ("root_path", "path", "expected"),
        [
            ("/sub/", "/sub//api/admin/db-backup", "/api/admin/db-backup"),
            ("/sub/", "/sub/api/admin/db-backup", "/sub/api/admin/db-backup"),
            ("/sub", "/sub2/api/admin/db-backup", "/sub2/api/admin/db-backup"),
            ("/sub", "/sub", "/"),
            ("/sub/", "/sub/", "/"),
            ("", "/api/admin/db-backup", "/api/admin/db-backup"),
        ],
    )
    def test_request_app_path(self, root_path: str, path: str, expected: str) -> None:
        from rootcoz.main import _request_app_path

        assert _request_app_path({"root_path": root_path, "path": path}) == expected

    def test_asgi_2_3_outer_disconnect_during_blocked_last_chunk_after_inner_cleanup(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from rootcoz import main as app_main

        inner_response_done = asyncio.Event()
        real_cleanup_call = app_main._CleanupStreamingResponse.__call__

        async def _observing_cleanup_call(
            self: Any, scope: Any, receive: Any, send: Any
        ) -> None:
            try:
                await real_cleanup_call(self, scope, receive, send)
            finally:
                inner_response_done.set()

        monkeypatch.setattr(
            app_main._CleanupStreamingResponse, "__call__", _observing_cleanup_call
        )

        content_length: int | None = None
        body_chunks_seen = 0
        disconnected = False

        async def _drive_disconnect() -> None:
            nonlocal content_length, body_chunks_seen, disconnected
            disconnect_event = asyncio.Event()
            disconnect_delivered = asyncio.Event()
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ],
                spec_version="2.3",
            )
            base_receive = _make_asgi_receive(disconnect_event)

            async def receive() -> dict[str, Any]:
                message = await base_receive()
                if message.get("type") == "http.disconnect":
                    disconnect_delivered.set()
                return message

            async def send(message: dict[str, Any]) -> None:
                nonlocal content_length, body_chunks_seen, disconnected
                if disconnected:
                    return
                if message["type"] == "http.response.start":
                    headers = {k.lower(): v for k, v in message.get("headers", [])}
                    content_length = int(headers[b"content-length"])
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        body_chunks_seen += 1
                        assert message.get("more_body") is True
                        assert len(body) == content_length
                        await asyncio.wait_for(inner_response_done.wait(), timeout=5.0)
                        disconnected = True
                        disconnect_event.set()
                        await asyncio.wait_for(disconnect_delivered.wait(), timeout=5.0)
                        await asyncio.sleep(0)
                        return

            await app_main.app(scope, receive, send)

            assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive_disconnect())

        assert inner_response_done.is_set()
        assert disconnected is True
        assert body_chunks_seen == 1
        assert content_length is not None and content_length > 0
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert events[0]["details"]["compressed_bytes"] == content_length
        assert events[0]["details"]["bytes_sent"] == 0
        assert (
            events[0]["details"]["bytes_sent"]
            < events[0]["details"]["compressed_bytes"]
        )

    def test_uvicorn_http_1_1_downloads_keep_alive_and_close_audit_success(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
    ) -> None:
        from rootcoz.main import app

        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=0,
                log_level="error",
                lifespan="off",
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        downloaded_sizes: list[int] = []
        try:
            deadline = time.monotonic() + 5.0
            while (
                not server.started and thread.is_alive() and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert server.started, "uvicorn server failed to start"
            port = server.servers[0].sockets[0].getsockname()[1]

            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", timeout=10.0
            ) as client:
                for expected_count, extra_headers in enumerate(
                    ({}, {"Connection": "close"}), start=1
                ):
                    resp = client.get(
                        "/api/admin/db-backup",
                        headers={
                            "Authorization": f"Bearer {_ADMIN_KEY}",
                            **extra_headers,
                        },
                    )
                    assert resp.status_code == 200
                    body = resp.content
                    assert len(body) > 0
                    assert len(body) == int(resp.headers["content-length"])
                    assert (
                        hashlib.sha256(body).hexdigest()
                        == resp.headers["x-backup-sha256"]
                    )
                    downloaded_sizes.append(len(body))
                    # Wait for server-side post-EOF cleanup + audit to release the
                    # single-flight backup slot before issuing the next keep-alive request.
                    audit_deadline = time.monotonic() + 5.0
                    while (
                        len(_db_backup_audit_events()) < expected_count
                        and time.monotonic() < audit_deadline
                    ):
                        time.sleep(0.01)
        finally:
            server.should_exit = True
            thread.join(timeout=5.0)
            assert not thread.is_alive()

        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
        assert db_backup.try_acquire_backup_slot() is True
        db_backup.release_backup_slot()

        events = _db_backup_audit_events()
        assert len(events) == 2
        assert [
            e for e in events if e["details"].get("reason") == "stream_interrupted"
        ] == []
        for event in events:
            assert event["action"] == "admin.db_backup"
            assert event["outcome"] == "success"
            assert event["target_id"] == temp_db_path.name
            assert (
                event["details"]["bytes_sent"] == event["details"]["compressed_bytes"]
            )
            assert event["details"]["compressed_bytes"] in downloaded_sizes

    def test_asgi_2_3_multi_chunk_disconnect_while_outer_send_blocked_and_inner_active(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from rootcoz import main as app_main

        staged_size = 512 * 1024
        staged_artifacts = _patch_fake_backup_creation(monkeypatch, staged_size)

        inner_response_done = asyncio.Event()
        real_cleanup_call = app_main._CleanupStreamingResponse.__call__

        async def _observing_cleanup_call(
            self: Any, scope: Any, receive: Any, send: Any
        ) -> None:
            try:
                await real_cleanup_call(self, scope, receive, send)
            finally:
                inner_response_done.set()

        monkeypatch.setattr(
            app_main._CleanupStreamingResponse, "__call__", _observing_cleanup_call
        )

        body_chunks_seen = 0
        inner_active_during_blocked_send = False

        async def _drive_disconnect() -> None:
            nonlocal body_chunks_seen, inner_active_during_blocked_send
            disconnect_event = asyncio.Event()
            chunk1_blocked = asyncio.Event()
            unblock_send = asyncio.Event()
            disconnected = False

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
                    chunk1_blocked.set()
                    await unblock_send.wait()
                    disconnected = True
                    return

            async def _trigger_disconnect() -> None:
                nonlocal inner_active_during_blocked_send
                await asyncio.wait_for(chunk1_blocked.wait(), timeout=5.0)
                inner_active_during_blocked_send = not inner_response_done.is_set()
                disconnect_event.set()
                await asyncio.sleep(0)
                unblock_send.set()

            trigger_task = asyncio.create_task(_trigger_disconnect())
            try:
                await asyncio.wait_for(app_main.app(scope, receive, send), timeout=5.0)
                await trigger_task
            finally:
                if not trigger_task.done():
                    trigger_task.cancel()

            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive_disconnect())

        assert body_chunks_seen == 1
        assert inner_active_during_blocked_send is True
        assert inner_response_done.is_set()
        assert len(staged_artifacts) == 1
        assert not staged_artifacts[0].work_dir.exists()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert events[0]["details"]["compressed_bytes"] == staged_size
        assert (
            events[0]["details"]["bytes_sent"]
            < events[0]["details"]["compressed_bytes"]
        )

    def test_tracked_asgi_transport_observes_pre_eof_disconnect_before_final_frame(
        self,
    ) -> None:
        from rootcoz.main import _TrackedASGITransport

        async def _run() -> None:
            disconnect_event = asyncio.Event()
            receive = _make_asgi_receive(disconnect_event)
            sent: list[dict[str, Any]] = []

            async def downstream_send(message: dict[str, Any]) -> None:
                sent.append(message)

            async with _TrackedASGITransport(receive, downstream_send) as tracker:
                await tracker.send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-length", b"10")],
                    }
                )
                # Let _read_loop drain the initial http.request and park on disconnect_event.
                await asyncio.sleep(0)
                assert tracker._disconnect_seen is False

                # Fire disconnect right before the final frame (reader has not run yet).
                disconnect_event.set()
                assert tracker._disconnect_seen is False

                await tracker.send(
                    {
                        "type": "http.response.body",
                        "body": b"0123456789",
                        "more_body": False,
                    }
                )

                assert tracker.disconnected_before_eof is True
                assert tracker.delivery_complete is False
                assert tracker.sent_final_frame is False
                assert tracker.bytes_sent == 0

            assert len(sent) == 2

        asyncio.run(_run())

    def test_tracked_asgi_transport_sticky_terminal_exc_fails_closed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from rootcoz.main import _TrackedASGITransport

        calls = 0

        async def failing_receive() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise RuntimeError("boom")

        async def downstream_send(message: dict[str, Any]) -> None:
            pass

        async def _run() -> None:
            async with _TrackedASGITransport(
                failing_receive, downstream_send
            ) as tracker:
                for _ in range(2):
                    with pytest.raises(RuntimeError, match="^boom$"):
                        await asyncio.wait_for(tracker.receive(), timeout=2.0)

                assert tracker.disconnected_before_eof is True
                assert tracker.delivery_complete is False

        with capture_main_logs(caplog):
            asyncio.run(_run())

        assert calls == 1
        assert "Database backup transport receive failed" in caplog.text

    def test_tracked_asgi_transport_zero_content_length_requires_final_frame(
        self,
    ) -> None:
        from rootcoz.main import _TrackedASGITransport

        async def _run() -> None:
            disconnect_event = asyncio.Event()
            receive = _make_asgi_receive(disconnect_event)
            sent: list[dict[str, Any]] = []

            async def downstream_send(message: dict[str, Any]) -> None:
                sent.append(message)

            async with _TrackedASGITransport(receive, downstream_send) as tracker:
                await tracker.send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-length", b"0")],
                    }
                )
                assert tracker.expected_content_length is None
                assert tracker.delivery_complete is False

                await tracker.send(
                    {
                        "type": "http.response.body",
                        "body": b"",
                        "more_body": False,
                    }
                )
                assert tracker.delivery_complete is True
                assert tracker.disconnected_before_eof is False

            assert len(sent) == 2

        asyncio.run(_run())

    def test_chunked_get_request_body_does_not_stall_mid_stream_disconnect(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from rootcoz import main as app_main

        staged_artifacts = _patch_fake_backup_creation(monkeypatch, 200 * 1024)

        request_frames = [
            {"type": "http.request", "body": b"chunk-1", "more_body": True},
            {"type": "http.request", "body": b"chunk-2", "more_body": True},
            {"type": "http.request", "body": b"chunk-3", "more_body": True},
            {"type": "http.request", "body": b"chunk-4", "more_body": False},
        ]
        request_frames_yielded = 0
        disconnect_yielded = False

        async def _drive_chunked_disconnect() -> None:
            nonlocal request_frames_yielded, disconnect_yielded
            disconnect_event = asyncio.Event()
            frame_iter = iter(request_frames)
            disconnected = False

            async def receive() -> dict[str, Any]:
                nonlocal request_frames_yielded, disconnect_yielded
                frame = next(frame_iter, None)
                if frame is not None:
                    request_frames_yielded += 1
                    return frame
                await disconnect_event.wait()
                disconnect_yielded = True
                return {"type": "http.disconnect"}

            async def send(message: dict[str, Any]) -> None:
                nonlocal disconnected
                if disconnected:
                    return
                if message["type"] == "http.response.body":
                    assert message.get("more_body") is True
                    disconnected = True
                    disconnect_event.set()
                    return

            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                    (b"transfer-encoding", b"chunked"),
                ],
                spec_version="2.3",
            )
            await asyncio.wait_for(app_main.app(scope, receive, send), timeout=5.0)

            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive_chunked_disconnect())

        assert request_frames_yielded == 4
        assert disconnect_yielded is True
        assert len(staged_artifacts) == 1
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

    def test_pre_auth_403_does_not_call_receive(
        self,
        api_client,
    ) -> None:
        from rootcoz.main import app

        receive_calls = 0
        status_code: int | None = None

        async def _drive_unauth() -> None:
            nonlocal receive_calls, status_code
            scope = _make_db_backup_asgi_scope([(b"host", b"testserver")])

            async def counting_receive() -> dict[str, Any]:
                nonlocal receive_calls
                receive_calls += 1
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message: dict[str, Any]) -> None:
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = message["status"]

            await app(scope, counting_receive, send)

        asyncio.run(_drive_unauth())

        assert status_code == 403
        assert receive_calls == 0

    @pytest.mark.parametrize(
        ("scope", "expected"),
        [
            ({"asgi": {"version": "3.0", "spec_version": "2.4"}}, True),
            ({"asgi": {"version": "3.0", "spec_version": "2.4.0"}}, True),
            ({"asgi": {"version": "3.0", "spec_version": "2.5"}}, True),
            ({"asgi": {"version": "3.0", "spec_version": "3.0"}}, True),
            ({"asgi": {"version": "3.0", "spec_version": "3.0.1"}}, True),
            ({"asgi": {"version": "3.0", "spec_version": "2.3"}}, False),
            ({"asgi": {"version": "3.0", "spec_version": "2.3.9"}}, False),
            ({"asgi": {"version": "3.0", "spec_version": "2.0"}}, False),
            ({"asgi": {"version": "3.0", "spec_version": "2"}}, False),
            ({}, False),
            ({"asgi": {"version": "3.0"}}, False),
            ({"asgi": {"version": "3.0", "spec_version": "abc"}}, False),
            ({"asgi": {"version": "3.0", "spec_version": "-1.4"}}, False),
        ],
    )
    def test_asgi_supports_send_disconnect(
        self, scope: dict[str, Any], expected: bool
    ) -> None:
        from rootcoz.main import _asgi_supports_send_disconnect

        assert _asgi_supports_send_disconnect(scope) is expected

    def test_asgi_2_4_disconnect_after_last_payload_write_clean_trailer_audits_success(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
    ) -> None:
        from rootcoz.main import app

        content_length: int | None = None
        delivered_bytes = 0
        fired_disconnect = False
        saw_empty_trailer = False

        async def _drive() -> None:
            nonlocal content_length, delivered_bytes, fired_disconnect
            nonlocal saw_empty_trailer
            disconnect_event = asyncio.Event()
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ],
                spec_version="2.4",
            )
            receive = _make_asgi_receive(disconnect_event)

            async def send(message: dict[str, Any]) -> None:
                nonlocal content_length, delivered_bytes, fired_disconnect
                nonlocal saw_empty_trailer
                if message["type"] == "http.response.start":
                    headers = {k.lower(): v for k, v in message.get("headers", [])}
                    content_length = int(headers[b"content-length"])
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    more_body = bool(message.get("more_body", False))
                    if body:
                        delivered_bytes += len(body)
                        if (
                            content_length is not None
                            and delivered_bytes == content_length
                        ):
                            assert more_body is True
                            fired_disconnect = True
                            disconnect_event.set()
                            # Force _read_loop() to observe http.disconnect while
                            # _TrackedASGITransport.send() is still in flight.
                            await asyncio.sleep(0)
                    elif not more_body:
                        saw_empty_trailer = True
                        # Yield so the disconnect reader observes http.disconnect before return.
                        await asyncio.sleep(0)

            await app(scope, receive, send)

            assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive())

        assert content_length is not None and content_length > 0
        assert delivered_bytes == content_length
        assert fired_disconnect is True
        assert saw_empty_trailer is True
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "success"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["compressed_bytes"] == content_length
        assert (
            events[0]["details"]["bytes_sent"]
            == events[0]["details"]["compressed_bytes"]
        )

    @pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
    def test_receive_exception_during_final_body_send_audits_stream_interrupted(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        spec_version: str,
    ) -> None:
        from rootcoz.main import app

        content_length: int | None = None
        delivered_bytes = 0
        fired_receive_error = False

        async def _drive() -> None:
            nonlocal content_length, delivered_bytes, fired_receive_error
            trigger_receive_error = asyncio.Event()
            receive_error_raised = asyncio.Event()
            sent_request = False
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ],
                spec_version=spec_version,
            )

            async def receive() -> dict[str, Any]:
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                await trigger_receive_error.wait()
                receive_error_raised.set()
                raise RuntimeError("transport read failed")

            async def send(message: dict[str, Any]) -> None:
                nonlocal content_length, delivered_bytes, fired_receive_error
                if message["type"] == "http.response.start":
                    headers = {k.lower(): v for k, v in message.get("headers", [])}
                    content_length = int(headers[b"content-length"])
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        delivered_bytes += len(body)
                        if (
                            content_length is not None
                            and delivered_bytes == content_length
                        ):
                            fired_receive_error = True
                            trigger_receive_error.set()
                            await asyncio.wait_for(
                                receive_error_raised.wait(), timeout=5.0
                            )
                            # Force _read_loop() to catch the receive exception while
                            # _TrackedASGITransport.send() is still in flight.
                            await asyncio.sleep(0)

            try:
                await app(scope, receive, send)
            except RuntimeError as exc:
                assert str(exc) == "transport read failed"

            assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive())

        assert content_length is not None and content_length > 0
        assert delivered_bytes == content_length
        assert fired_receive_error is True
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert events[0]["details"]["bytes_sent"] == 0
        assert events[0]["details"]["compressed_bytes"] == content_length

    @pytest.mark.parametrize(
        "trailer_exc",
        [
            pytest.param(
                ConnectionResetError("peer closed on empty trailer"),
                id="connection-reset",
            ),
            pytest.param(ClientDisconnect(), id="client-disconnect"),
        ],
    )
    def test_asgi_2_4_disconnect_on_empty_trailer_after_full_payload_audits_success(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        trailer_exc: Exception,
    ) -> None:
        from rootcoz.main import app

        content_length: int | None = None
        delivered_bytes = 0
        fired_disconnect = False
        raised_on_trailer = False

        async def _drive() -> None:
            nonlocal content_length, delivered_bytes, fired_disconnect
            nonlocal raised_on_trailer
            disconnect_event = asyncio.Event()
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ],
                spec_version="2.4",
            )
            receive = _make_asgi_receive(disconnect_event)

            async def send(message: dict[str, Any]) -> None:
                nonlocal content_length, delivered_bytes, fired_disconnect
                nonlocal raised_on_trailer
                if message["type"] == "http.response.start":
                    headers = {k.lower(): v for k, v in message.get("headers", [])}
                    content_length = int(headers[b"content-length"])
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    more_body = bool(message.get("more_body", False))
                    if body:
                        assert more_body is True
                        delivered_bytes += len(body)
                        if (
                            content_length is not None
                            and delivered_bytes == content_length
                        ):
                            fired_disconnect = True
                            disconnect_event.set()
                            # Force _read_loop() to observe http.disconnect while
                            # _TrackedASGITransport.send() is still in flight.
                            await asyncio.sleep(0)
                    elif not more_body:
                        assert content_length is not None
                        assert delivered_bytes == content_length
                        raised_on_trailer = True
                        raise trailer_exc

            with pytest.raises(type(trailer_exc)):
                await app(scope, receive, send)

            assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive())

        assert content_length is not None and content_length > 0
        assert delivered_bytes == content_length
        assert fired_disconnect is True
        assert raised_on_trailer is True
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "success"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["compressed_bytes"] == content_length
        assert (
            events[0]["details"]["bytes_sent"]
            == events[0]["details"]["compressed_bytes"]
        )

    def test_asgi_2_4_send_error_during_payload_write_audits_stream_interrupted(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from rootcoz.main import app

        staged_size = 200 * 1024
        staged_artifacts = _patch_fake_backup_creation(monkeypatch, staged_size)

        delivered_bytes = 0
        body_chunks_seen = 0
        raised_on_payload = False

        async def _drive() -> None:
            nonlocal delivered_bytes, body_chunks_seen, raised_on_payload
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ],
                spec_version="2.4",
            )

            async def send(message: dict[str, Any]) -> None:
                nonlocal delivered_bytes, body_chunks_seen, raised_on_payload
                if message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        body_chunks_seen += 1
                        assert message.get("more_body") is True
                        if body_chunks_seen == 2:
                            raised_on_payload = True
                            raise ConnectionResetError(
                                "peer closed during payload chunk"
                            )
                        delivered_bytes += len(body)

            with pytest.raises((ClientDisconnect, ConnectionResetError)):
                await app(scope, _make_asgi_receive(), send)

            assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive())

        assert raised_on_payload is True
        assert body_chunks_seen == 2
        assert len(staged_artifacts) == 1
        assert not staged_artifacts[0].work_dir.exists()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert events[0]["details"]["compressed_bytes"] == staged_size
        assert events[0]["details"]["bytes_sent"] == delivered_bytes
        assert (
            events[0]["details"]["bytes_sent"]
            < events[0]["details"]["compressed_bytes"]
        )

    def test_streaming_reads_pinned_fd_when_staging_dir_is_swapped_after_creation(
        self,
        api_client,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        real_create = db_backup.create_compressed_db_backup
        moved_dir = tmp_path / "moved-backup-dir"
        swapped_dir: Path | None = None
        tampered_path: Path | None = None
        tampered_bytes = b""

        def _swap_after_create(
            db_path: Path,
            *,
            temp_root: Path | None = None,
            cancel_event: threading.Event | None = None,
        ) -> db_backup.DatabaseBackupArtifact:
            nonlocal swapped_dir, tampered_path, tampered_bytes
            artifact = real_create(
                db_path, temp_root=temp_root, cancel_event=cancel_event
            )
            swapped_dir = artifact.work_dir
            tampered_path = artifact.archive_path
            tampered_bytes = b"X" * artifact.compressed_bytes

            artifact.work_dir.rename(moved_dir)
            swapped_dir.mkdir(mode=0o700)
            tampered_path.write_bytes(tampered_bytes)
            return artifact

        monkeypatch.setattr(
            db_backup, "create_compressed_db_backup", _swap_after_create
        )

        try:
            resp = api_client.get(
                "/api/admin/db-backup",
                headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
            )
            assert resp.status_code == 200
            assert swapped_dir is not None and tampered_path is not None
            assert len(resp.content) == len(tampered_bytes)
            assert resp.content != tampered_bytes
            assert (
                hashlib.sha256(resp.content).hexdigest()
                == resp.headers["x-backup-sha256"]
            )

            restored = tmp_path / "restored-from-pinned-fd.db"
            restored.write_bytes(gzip.decompress(resp.content))
            with sqlite3.connect(str(restored)) as conn:
                assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]

            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

            # Tampered replacement directory must neither be served nor deleted.
            assert swapped_dir.is_dir()
            assert tampered_path.read_bytes() == tampered_bytes
        finally:
            shutil.rmtree(moved_dir, ignore_errors=True)
            if swapped_dir is not None:
                shutil.rmtree(swapped_dir, ignore_errors=True)

    def test_untrusted_origin_refusals_are_throttled_while_normal_audits_are_not(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(monitoring, "_audit_suppressed_auth_events", 0)
        monkeypatch.setattr(monitoring, "_audit_auth_suppression_windows", {})
        monkeypatch.setenv("AUDIT_AUTH_FAILURE_MAX_PER_MINUTE", "2")
        clear_db_settings_cache()
        assert get_settings().audit_auth_failure_max_per_minute == 2

        # 3 normal Bearer downloads exceed limit=2 and must all be audited as
        # success without consuming the outcome="denied" throttle budget.
        api_client.cookies.clear()
        for _ in range(3):
            resp = api_client.get(
                "/api/admin/db-backup",
                headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
            )
            assert resp.status_code == 200
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        admin_events = [e for e in _db_backup_audit_events() if e["actor"] == "admin"]
        assert len(admin_events) == 3
        assert all(e["outcome"] == "success" for e in admin_events)

        admin_cookies = dict(admin_login(api_client))
        api_client.cookies.clear()

        for _ in range(5):
            resp = api_client.get("/api/admin/db-backup", cookies=admin_cookies)
            assert resp.status_code == 403

        admin_events = [e for e in _db_backup_audit_events() if e["actor"] == "admin"]
        admin_denied = [e for e in admin_events if e["outcome"] == "denied"]
        assert len(admin_denied) == 2
        assert all(e["details"]["reason"] == "cross_origin" for e in admin_denied)
        assert len([e for e in admin_events if e["outcome"] == "success"]) == 3

        # Legitimate Bearer admin backup is never throttled even right after flood.
        api_client.cookies.clear()
        ok_resp = api_client.get(
            "/api/admin/db-backup",
            headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
        )
        assert ok_resp.status_code == 200
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        admin_events_after = [
            e for e in _db_backup_audit_events() if e["actor"] == "admin"
        ]
        assert len([e for e in admin_events_after if e["outcome"] == "success"]) == 4
        assert len([e for e in admin_events_after if e["outcome"] == "denied"]) == 2

        # Non-admin viewer cookie and Bearer GET 403s share the per-actor denied
        # throttle so a viewer cannot bypass throttling via Bearer.
        _, viewer_key = asyncio.run(
            storage.create_user("viewer-throttle", role="viewer")
        )
        viewer_cookies = dict(
            admin_login(api_client, username="viewer-throttle", api_key=viewer_key)
        )
        api_client.cookies.clear()

        for _ in range(5):
            resp = api_client.get("/api/admin/db-backup", cookies=viewer_cookies)
            assert resp.status_code == 403

        api_client.cookies.clear()
        for _ in range(2):
            resp = api_client.get(
                "/api/admin/db-backup",
                headers={"Authorization": f"Bearer {viewer_key}"},
            )
            assert resp.status_code == 403

        viewer_events = [
            e for e in _db_backup_audit_events() if e["actor"] == "viewer-throttle"
        ]
        assert len(viewer_events) == 2
        assert all(
            e["outcome"] == "denied" and e["details"]["reason"] == "admin_required"
            for e in viewer_events
        )

        # Non-GET requests to /api/admin/db-backup are rejected without writing
        # admin.db_backup audit rows.
        _, post_viewer_key = asyncio.run(
            storage.create_user("viewer-post-denied", role="viewer")
        )
        api_client.cookies.clear()
        post_resp = api_client.post(
            "/api/admin/db-backup",
            headers={"Authorization": f"Bearer {post_viewer_key}"},
        )
        assert post_resp.status_code == 403
        assert [
            e for e in _db_backup_audit_events() if e["actor"] == "viewer-post-denied"
        ] == []

    def test_backup_in_progress_409_does_not_consume_denied_throttle_budget(
        self,
        api_client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(monitoring, "_audit_suppressed_auth_events", 0)
        monkeypatch.setattr(monitoring, "_audit_auth_suppression_windows", {})
        monkeypatch.setenv("AUDIT_AUTH_FAILURE_MAX_PER_MINUTE", "2")
        clear_db_settings_cache()
        assert get_settings().audit_auth_failure_max_per_minute == 2

        api_client.cookies.clear()
        assert db_backup.try_acquire_backup_slot() is True
        try:
            for _ in range(3):
                resp = api_client.get(
                    "/api/admin/db-backup",
                    headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
                )
                assert resp.status_code == 409
        finally:
            db_backup.release_backup_slot()

        in_progress_events = [
            e for e in _db_backup_audit_events() if e["actor"] == "admin"
        ]
        assert len(in_progress_events) == 3
        assert all(
            e["outcome"] == "denied" and e["details"]["reason"] == "backup_in_progress"
            for e in in_progress_events
        )

        admin_cookies = dict(admin_login(api_client))
        api_client.cookies.clear()
        for _ in range(5):
            resp = api_client.get("/api/admin/db-backup", cookies=admin_cookies)
            assert resp.status_code == 403

        admin_events = [e for e in _db_backup_audit_events() if e["actor"] == "admin"]
        cross_origin_denied = [
            e
            for e in admin_events
            if e["outcome"] == "denied" and e["details"]["reason"] == "cross_origin"
        ]
        in_progress_denied = [
            e
            for e in admin_events
            if e["outcome"] == "denied"
            and e["details"]["reason"] == "backup_in_progress"
        ]
        assert len(in_progress_denied) == 3
        assert len(cross_origin_denied) == 2
        assert len(admin_events) == 5

    def test_bootstrap_admin_denied_audit_is_rescued_when_global_budget_full(
        self,
        api_client,
        temp_db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(monitoring, "_audit_suppressed_auth_events", 0)
        monkeypatch.setattr(monitoring, "_audit_auth_suppression_windows", {})
        monkeypatch.setenv("AUDIT_AUTH_FAILURE_MAX_PER_MINUTE", "1")
        clear_db_settings_cache()
        assert get_settings().audit_auth_failure_max_per_minute == 1

        # Bootstrap admin has no row in the users table.
        with sqlite3.connect(str(temp_db_path)) as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM users WHERE lower(username) = 'admin'"
                ).fetchone()
                is None
            )

        global_budget = 1 * storage.AUDIT_GLOBAL_THROTTLE_MULTIPLIER
        for i in range(global_budget):
            _, viewer_key = asyncio.run(
                storage.create_user(f"viewer-budget-{i}", role="viewer")
            )
            resp = api_client.get(
                "/api/admin/db-backup",
                headers={"Authorization": f"Bearer {viewer_key}"},
            )
            assert resp.status_code == 403

        assert len(_db_backup_audit_events()) == global_budget

        admin_cookies = dict(admin_login(api_client))
        api_client.cookies.clear()
        cross_origin_resp = api_client.get(
            "/api/admin/db-backup", cookies=admin_cookies
        )
        assert cross_origin_resp.status_code == 403

        admin_events = [e for e in _db_backup_audit_events() if e["actor"] == "admin"]
        assert len(admin_events) == 1
        assert admin_events[0]["outcome"] == "denied"
        assert admin_events[0]["details"]["reason"] == "cross_origin"

        with sqlite3.connect(str(temp_db_path)) as conn:
            row = conn.execute(
                "SELECT throttle_rescue FROM audit_events WHERE id = ?",
                (admin_events[0]["id"],),
            ).fetchone()
            assert row == (1,)

    def test_asgi_2_4_disconnect_during_intermediate_payload_write_audits_stream_interrupted(
        self,
        api_client,
        temp_db_path: Path,
        _isolate_backup_state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from rootcoz.main import app

        staged_size = 256 * 1024
        staged_artifacts = _patch_fake_backup_creation(monkeypatch, staged_size)

        content_length: int | None = None
        body_chunks_seen = 0
        delivered_bytes = 0
        fired_disconnect = False

        async def _drive() -> None:
            nonlocal content_length, body_chunks_seen, delivered_bytes
            nonlocal fired_disconnect
            disconnect_event = asyncio.Event()
            scope = _make_db_backup_asgi_scope(
                [
                    (b"authorization", f"Bearer {_ADMIN_KEY}".encode()),
                    (b"host", b"testserver"),
                ],
                spec_version="2.4",
            )
            receive = _make_asgi_receive(disconnect_event)

            async def send(message: dict[str, Any]) -> None:
                nonlocal content_length, body_chunks_seen, delivered_bytes
                nonlocal fired_disconnect
                if message["type"] == "http.response.start":
                    headers = {k.lower(): v for k, v in message.get("headers", [])}
                    content_length = int(headers[b"content-length"])
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        body_chunks_seen += 1
                        assert message.get("more_body") is True
                        if body_chunks_seen == 1:
                            delivered_bytes += len(body)
                            assert content_length is not None
                            assert delivered_bytes < content_length
                            fired_disconnect = True
                            disconnect_event.set()
                            # Force _read_loop() to observe http.disconnect while
                            # _TrackedASGITransport.send() is still in flight.
                            await asyncio.sleep(0)
                            return
                        raise ConnectionResetError(
                            "peer closed during intermediate payload write"
                        )

            try:
                await app(scope, receive, send)
            except ClientDisconnect, ConnectionResetError:
                pass

            assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []
            assert db_backup.try_acquire_backup_slot() is True
            db_backup.release_backup_slot()

        asyncio.run(_drive())

        assert content_length == staged_size
        assert fired_disconnect is True
        assert body_chunks_seen >= 1
        assert 0 < delivered_bytes < staged_size
        assert len(staged_artifacts) == 1
        assert not staged_artifacts[0].work_dir.exists()
        assert _leaked_backup_dirs(_isolate_backup_state, temp_db_path.parent) == []

        events = _db_backup_audit_events()
        assert [e for e in events if e["outcome"] == "success"] == []
        assert len(events) == 1
        assert events[0]["action"] == "admin.db_backup"
        assert events[0]["outcome"] == "failure"
        assert events[0]["target_id"] == temp_db_path.name
        assert events[0]["details"]["reason"] == "stream_interrupted"
        assert events[0]["details"]["compressed_bytes"] == staged_size
        assert (
            events[0]["details"]["bytes_sent"]
            < events[0]["details"]["compressed_bytes"]
        )


@contextlib.asynccontextmanager
async def _running_app(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, *, shutdown_budget: float
) -> AsyncGenerator[list[int]]:
    """Run the lifespan without its slow startup work; yields the codes of forced exits."""
    from rootcoz import main

    exited: list[int] = []

    async def _nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(main, "SHUTDOWN_DRAIN_SECONDS", shutdown_budget)
    monkeypatch.setattr(main.os, "_exit", exited.append)
    with (
        patch.dict(os.environ, build_test_env(DB_PATH=str(db_path)), clear=True),
        patch.object(storage, "DB_PATH", db_path),
        patch.object(main, "_compress_stored_results", _nothing),
        patch.object(main, "_reclaim_abandoned_workspaces", _nothing),
        patch.object(main, "_safe_preload_sidecar_models", _nothing),
    ):
        clear_db_settings_cache()
        async with main.lifespan(main.app):
            yield exited


class TestBackupLifespanShutdown:
    @pytest.mark.asyncio
    async def test_lifespan_shutdown_forces_exit_when_backup_thread_stalls(
        self, temp_db_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from rootcoz import main

        started = threading.Event()
        release = threading.Event()
        cancel_event = threading.Event()

        def _stalled_backup() -> None:
            started.set()
            release.wait(30)

        tracked_fut: asyncio.Future[None] | None = None
        try:
            async with _running_app(
                temp_db_path, monkeypatch, shutdown_budget=0.05
            ) as exited:
                tracked_fut = main._start_tracked_backup_thread(
                    _stalled_backup, cancel_event=cancel_event
                )
                await asyncio.wait_for(asyncio.to_thread(started.wait, 5), 5)
        finally:
            release.set()
            if tracked_fut is not None:
                await asyncio.wait_for(tracked_fut, 5)
            for task in list(main._background_tasks):
                task.cancel()
            if main._background_tasks:
                await asyncio.gather(*main._background_tasks, return_exceptions=True)
            main._background_tasks.clear()
            main._job_tasks.clear()
            clear_db_settings_cache()

        assert cancel_event.is_set()
        assert exited == [0]
        assert main._backup_threads_idle() is True

    @pytest.mark.asyncio
    async def test_lifespan_shutdown_waits_cleanly_when_backup_thread_honors_cancel(
        self, temp_db_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from rootcoz import main

        started = threading.Event()
        cancel_event = threading.Event()

        def _cooperative_backup() -> None:
            started.set()
            cancel_event.wait(30)

        tracked_fut: asyncio.Future[None] | None = None
        try:
            async with _running_app(
                temp_db_path, monkeypatch, shutdown_budget=5.0
            ) as exited:
                tracked_fut = main._start_tracked_backup_thread(
                    _cooperative_backup, cancel_event=cancel_event
                )
                await asyncio.wait_for(asyncio.to_thread(started.wait, 5), 5)
        finally:
            cancel_event.set()
            if tracked_fut is not None:
                await asyncio.wait_for(tracked_fut, 5)
            clear_db_settings_cache()

        assert cancel_event.is_set()
        assert main._backup_threads_idle() is True
        assert exited == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("shutdown_budget", "finishes_after", "forced_exits"),
        [
            pytest.param(10.0, 0.5, [], id="finishes-within-budget"),
            pytest.param(0.05, None, [0], id="wedged"),
        ],
    )
    async def test_lifespan_shutdown_gives_destination_io_its_budget(
        self,
        temp_db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        shutdown_budget: float,
        finishes_after: float | None,
        forced_exits: list[int],
    ) -> None:
        """A backup being written may finish; a wedged one ends with the budget (#914)."""
        from rootcoz import main

        started, release = threading.Event(), threading.Event()
        stored: list[bool] = []

        def _store() -> None:
            started.set()
            stored.append(release.wait(30))

        try:
            async with _running_app(
                temp_db_path, monkeypatch, shutdown_budget=shutdown_budget
            ) as exited:
                main._spawn_background(
                    backups.run_destination_io(_store, timeout=30, is_write=True)
                )
                await asyncio.wait_for(asyncio.to_thread(started.wait, 5), 5)
                if finishes_after is not None:
                    threading.Timer(finishes_after, release.set).start()
            finished_before_shutdown_ended = bool(stored)
        finally:
            release.set()
            await asyncio.wait_for(backups.wait_for_destination_io(), 5)
            clear_db_settings_cache()

        assert exited == forced_exits
        assert finished_before_shutdown_ended is (finishes_after is not None)

    @pytest.mark.asyncio
    async def test_reclaim_abandoned_workspaces_tracks_backup_reclaim_thread(
        self, temp_db_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from rootcoz import main

        entered = threading.Event()
        release = threading.Event()
        observed_active_in_worker: list[bool] = []
        tracked_calls: list[Any] = []
        real_start_tracked = main._start_tracked_backup_thread

        def _spy_start_tracked(*args: Any, **kwargs: Any) -> Any:
            tracked_calls.append((args, kwargs))
            return real_start_tracked(*args, **kwargs)

        def _blocking_reclaim(
            roots: Any, *, older_than: float | None = None
        ) -> tuple[int, int]:
            with main._active_backup_threads_lock:
                observed_active_in_worker.append(bool(main._active_backup_threads))
            entered.set()
            assert release.wait(timeout=5.0)
            return (0, 0)

        async def _zero_pair(*_args: Any, **_kwargs: Any) -> tuple[int, int]:
            return (0, 0)

        async def _zero_chats(*_args: Any, **_kwargs: Any) -> tuple[int, int, set[str]]:
            return (0, 0, set())

        monkeypatch.setattr(main, "_start_tracked_backup_thread", _spy_start_tracked)
        monkeypatch.setattr(db_backup, "reclaim_abandoned_backups", _blocking_reclaim)
        monkeypatch.setattr(main, "_reclaim_workspace_trees", _zero_pair)
        monkeypatch.setattr(main, "_reclaim_chat_workspaces", _zero_chats)
        monkeypatch.setattr(main, "_reclaim_artifact_extracts", _zero_pair)
        monkeypatch.setattr(main, "_reclaim_issue_attachments", _zero_pair)
        monkeypatch.setattr(main, "_purge_legacy_http_tools_dumps", lambda _base: 0)

        with patch.object(storage, "DB_PATH", temp_db_path):
            reclaim_task = asyncio.create_task(main._reclaim_abandoned_workspaces())
            try:
                assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 5.0), 5.0)
                assert main._backup_threads_idle() is False
                with main._active_backup_threads_lock:
                    assert len(main._active_backup_threads) >= 1
            finally:
                release.set()
            reclaimed = await asyncio.wait_for(reclaim_task, 5.0)

        assert reclaimed == 0
        assert len(tracked_calls) == 1
        assert observed_active_in_worker == [True]
        assert main._backup_threads_idle() is True

    @pytest.mark.asyncio
    async def test_upgrade_startup_does_not_block_on_stalled_sidecar_session_delete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pi_sidecar_client

        from rootcoz import main
        from rootcoz.engine import chat_runtime

        legacy_db = tmp_path / "legacy-upgrade.db"
        _seed_legacy_pre_tool_session_db(
            legacy_db,
            sessions=[
                (
                    storage._hash_session_token("legacy-admin-token"),
                    "admin",
                    1,
                    0,
                    "admin",
                )
            ],
            chat_messages=[
                (
                    "job-1",
                    "assistant",
                    "job reply",
                    "bob",
                    "claude",
                    "legacy-job-sid",
                    "completed",
                )
            ],
            ai_session_sources=[("legacy-job-sid", "bob", "claude", "user")],
        )

        stall_event = asyncio.Event()
        delete_cancelled = asyncio.Event()
        cleanup_finished = asyncio.Event()
        delete_calls: list[str] = []
        exited: list[int] = []

        async def _stalled_delete_session(sid: str) -> None:
            delete_calls.append(sid)
            try:
                await stall_event.wait()
            except asyncio.CancelledError:
                delete_cancelled.set()
                raise

        real_cleanup = main._cleanup_revoked_ai_sessions

        async def _tracked_cleanup() -> None:
            try:
                await real_cleanup()
            finally:
                cleanup_finished.set()

        async def _nothing(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(
            pi_sidecar_client,
            "get_sidecar_client",
            lambda: SimpleNamespace(delete_session=_stalled_delete_session),
        )
        monkeypatch.setattr(
            chat_runtime, "_REVOKED_SESSION_DELETE_TIMEOUT_SECONDS", 1.0
        )
        monkeypatch.setattr(main, "_cleanup_revoked_ai_sessions", _tracked_cleanup)
        monkeypatch.setattr(main, "SHUTDOWN_DRAIN_SECONDS", 5.0)
        monkeypatch.setattr(main.os, "_exit", exited.append)

        env = build_test_env(DB_PATH=str(legacy_db))
        cm = main.lifespan(main.app)
        entered = False
        try:
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(storage, "DB_PATH", legacy_db),
                patch.object(main, "_compress_stored_results", _nothing),
                patch.object(main, "_reclaim_abandoned_workspaces", _nothing),
                patch.object(main, "_safe_preload_sidecar_models", _nothing),
                patch.object(main, "_apply_transcript_recording_setting", _nothing),
            ):
                clear_db_settings_cache()
                await asyncio.wait_for(cm.__aenter__(), timeout=15.0)
                entered = True

                # Lifespan yielded before the stalled sidecar DELETE timed out.
                assert not cleanup_finished.is_set()
                assert not delete_cancelled.is_set()

                # Old auth session and historical chat session are immediately revoked.
                assert await storage.get_session("legacy-admin-token") is None
                with sqlite3.connect(str(legacy_db)) as conn:
                    assert conn.execute(
                        "SELECT session_revoked FROM chat_messages WHERE session_id = ?",
                        ("legacy-job-sid",),
                    ).fetchone() == (1,)

                # Bounded per-DELETE timeout ends the background attempt and keeps tombstone retryable.
                await asyncio.wait_for(cleanup_finished.wait(), timeout=10.0)
                assert delete_calls == ["legacy-job-sid"]
                assert delete_cancelled.is_set()
                with sqlite3.connect(str(legacy_db)) as conn:
                    tombstone = conn.execute(
                        "SELECT credential_source, claim_token, claim_expires_at"
                        " FROM ai_session_sources WHERE session_id = ?",
                        ("legacy-job-sid",),
                    ).fetchone()
                assert tombstone == ("deleting", None, None)
                assert await storage.list_revoked_ai_sessions() == ["legacy-job-sid"]

                await asyncio.wait_for(cm.__aexit__(None, None, None), timeout=10.0)
                entered = False
        finally:
            if entered:
                await asyncio.wait_for(cm.__aexit__(None, None, None), timeout=10.0)
            stall_event.set()
            for task in list(main._background_tasks):
                task.cancel()
            if main._background_tasks:
                await asyncio.gather(*main._background_tasks, return_exceptions=True)
            main._background_tasks.clear()
            main._job_tasks.clear()
            clear_db_settings_cache()

        assert exited == []
        assert not main._background_tasks

    @pytest.mark.asyncio
    async def test_cleanup_revoked_ai_sessions_drains_past_failing_first_batch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pi_sidecar_client

        from rootcoz import main
        from rootcoz.engine import chat_runtime

        main._chat_runtime._revoked_cleanup_cursor = None
        db_path = tmp_path / "revoked-batch-drain.db"
        monkeypatch.setattr(storage, "DB_PATH", db_path)
        await storage.init_db()

        batch_size = chat_runtime._REVOKED_SESSION_CLEANUP_BATCH_SIZE
        assert batch_size == 50
        failing_sids = [f"sid-{i:03d}" for i in range(batch_size)]
        succeeding_sids = [f"sid-{i:03d}" for i in range(batch_size, batch_size + 5)]
        claimed_sid = "sid-000-claimed"
        future_expiry = int(time.time()) + 3600

        async with storage._connect_db() as db:
            await db.executemany(
                "INSERT INTO ai_session_sources"
                " (session_id, username, provider, credential_source)"
                " VALUES (?, ?, ?, ?)",
                [
                    (sid, "alice", "claude", "revoked")
                    for sid in (*failing_sids, *succeeding_sids)
                ],
            )
            await db.execute(
                "INSERT INTO ai_session_sources"
                " (session_id, username, provider, credential_source,"
                "  claim_token, claim_expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    claimed_sid,
                    "alice",
                    "claude",
                    "deleting",
                    "active-claim",
                    future_expiry,
                ),
            )
            await db.commit()

        delete_calls: list[str] = []
        failing_set = set(failing_sids)

        async def _fake_delete_session(sid: str) -> None:
            delete_calls.append(sid)
            if sid in failing_set:
                raise RuntimeError("sidecar busy")

        monkeypatch.setattr(
            pi_sidecar_client,
            "get_sidecar_client",
            lambda: SimpleNamespace(delete_session=_fake_delete_session),
        )

        await main._cleanup_revoked_ai_sessions()

        assert claimed_sid not in delete_calls
        assert delete_calls == [*failing_sids, *succeeding_sids]
        with sqlite3.connect(str(db_path)) as conn:
            deleted_rows = dict(
                conn.execute(
                    "SELECT session_id, credential_source FROM ai_session_sources"
                    f" WHERE session_id IN ({','.join('?' for _ in succeeding_sids)})",
                    succeeding_sids,
                ).fetchall()
            )
            claimed_row = conn.execute(
                "SELECT credential_source, claim_token, claim_expires_at"
                " FROM ai_session_sources WHERE session_id = ?",
                (claimed_sid,),
            ).fetchone()
        assert deleted_rows == dict.fromkeys(succeeding_sids, "deleted")
        assert claimed_row == ("deleting", "active-claim", future_expiry)
        assert (
            await storage.list_revoked_ai_sessions(claimable_only=True) == failing_sids
        )

        # Second sweep: a newly revoked tombstone beyond the repeatedly failing first batch still drains.
        extra_sid = "sid-055"
        async with storage._connect_db() as db:
            await db.execute(
                "INSERT INTO ai_session_sources"
                " (session_id, username, provider, credential_source)"
                " VALUES (?, ?, ?, ?)",
                (extra_sid, "alice", "claude", "revoked"),
            )
            await db.commit()

        delete_calls.clear()
        await main._cleanup_revoked_ai_sessions()

        assert claimed_sid not in delete_calls
        assert delete_calls == [*failing_sids, extra_sid]
        with sqlite3.connect(str(db_path)) as conn:
            extra_row = conn.execute(
                "SELECT credential_source FROM ai_session_sources WHERE session_id = ?",
                (extra_sid,),
            ).fetchone()
        assert extra_row == ("deleted",)
        assert (
            await storage.list_revoked_ai_sessions(claimable_only=True) == failing_sids
        )

    @pytest.mark.asyncio
    async def test_cleanup_revoked_ai_sessions_resumes_and_wraps_on_deadline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pi_sidecar_client

        from rootcoz import main
        from rootcoz.engine import chat_runtime

        main._chat_runtime._revoked_cleanup_cursor = None
        try:
            db_path = tmp_path / "revoked-deadline-wrap.db"
            monkeypatch.setattr(storage, "DB_PATH", db_path)
            await storage.init_db()

            failing_sids = [f"sid-{i:03d}" for i in range(5)]
            async with storage._connect_db() as db:
                await db.executemany(
                    "INSERT INTO ai_session_sources"
                    " (session_id, username, provider, credential_source)"
                    " VALUES (?, ?, ?, ?)",
                    [(sid, "alice", "claude", "revoked") for sid in failing_sids],
                )
                await db.commit()

            monkeypatch.setattr(chat_runtime, "_REVOKED_SESSION_CLEANUP_BATCH_SIZE", 3)
            monkeypatch.setattr(
                chat_runtime, "_REVOKED_SESSION_CLEANUP_MAX_SECONDS", 10.0
            )
            clock = [0.0]
            monkeypatch.setattr(chat_runtime._time, "monotonic", lambda: clock[0])

            sweep1_calls: list[str] = []

            async def _sweep1_delete(sid: str) -> None:
                sweep1_calls.append(sid)
                clock[0] += 6.0
                raise RuntimeError("busy")

            monkeypatch.setattr(
                pi_sidecar_client,
                "get_sidecar_client",
                lambda: SimpleNamespace(delete_session=_sweep1_delete),
            )

            await main._cleanup_revoked_ai_sessions()

            assert sweep1_calls == ["sid-000", "sid-001"]
            assert main._chat_runtime._revoked_cleanup_cursor == "sid-001"

            sweep2_calls: list[str] = []

            async def _sweep2_delete(sid: str) -> None:
                sweep2_calls.append(sid)
                raise RuntimeError("busy")

            monkeypatch.setattr(
                pi_sidecar_client,
                "get_sidecar_client",
                lambda: SimpleNamespace(delete_session=_sweep2_delete),
            )

            await main._cleanup_revoked_ai_sessions()

            assert sweep2_calls == [
                "sid-002",
                "sid-003",
                "sid-004",
                "sid-000",
                "sid-001",
            ]
            assert main._chat_runtime._revoked_cleanup_cursor is None
        finally:
            main._chat_runtime._revoked_cleanup_cursor = None
