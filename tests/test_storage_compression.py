"""Tests for the compressed ``result_json`` column (#409)."""

import asyncio
import contextlib
import json
import logging
import sqlite3
import threading
import time
from compression import zstd
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from rootcoz import storage
from tests.conftest import capture_main_logs

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"  # little-endian frame magic (RFC 8878)
_STOPPED = "is no longer the database it started on"
_EMPTY_STATS = {"rows": 0, "bytes_before": 0, "bytes_after": 0}
_TEST_COUNT_INDEXES = {
    "idx_results_test_counts",
    "idx_results_denorm_pending_v3",
    "idx_results_text_payload",
}


@pytest.fixture
def _storage(temp_db_path: Path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield temp_db_path


@pytest.fixture
def storage_logs(caplog: pytest.LogCaptureFixture) -> Any:
    with capture_main_logs(caplog, logging.DEBUG, logger=storage.logger) as captured:
        yield captured


@pytest.fixture
def _omission_sink():
    calls: list[tuple[str, dict[str, Any]]] = []

    async def record(job_id: str, omitted: dict[str, Any]) -> None:
        calls.append((job_id, dict(omitted)))

    previous = storage._enriched_xml_omission_sink
    storage.set_enriched_xml_omission_sink(record)
    try:
        yield calls
    finally:
        storage.set_enriched_xml_omission_sink(previous)


def _payload(
    failure_count: int = 414,
    *,
    job_name: str = "big-job",
    summary: str = "many failures",
    distinct_analyses: int = 2,
    analysis_size: int = 300,
) -> dict[str, Any]:
    analyses = [
        {
            "classification": "CODE ISSUE",
            "pattern": "NEW",
            "analysis": f"analysis {i} " + "detail " * analysis_size,
        }
        for i in range(distinct_analyses)
    ]
    return {
        "job_name": job_name,
        "build_number": 42,
        "build_id": "4242",
        "display_name": "Human Name",
        "summary": summary,
        "request_params": {"submitted_by": "yuval", "build_id": "4242"},
        "passed_count": 10,
        "failed_count": failure_count,
        "failures": [
            {
                "id": f"failure-{i}",
                "test_name": f"test_{i}",
                "error": f"AssertionError: boom {i} " + "x" * 120,
                "error_signature": f"sig-{i}",
                "analysis": analyses[i % distinct_analyses],
            }
            for i in range(failure_count)
        ],
        "child_job_analyses": [
            {
                "id": "child-1",
                "job_name": "child-job",
                "build_number": 7,
                "failures": [
                    {
                        "id": "child-failure-1",
                        "test_name": "test_child",
                        "error": "child crash",
                        "analysis": analyses[0],
                    }
                ],
                "failed_children": [],
            }
        ],
        "token_usage": {"total": {"input": 1, "output": 2}},
    }


async def _stored(job_id: str):
    async with storage._connect_db() as db:
        return await (
            await db.execute(
                "SELECT typeof(result_json) AS kind, length(result_json) AS size,"
                " result_json, job_name, build_number, build_id, submitted_by,"
                " summary, display_name, failure_ids, failure_count, passed_count, denorm_version"
                " FROM results WHERE job_id = ?",
                (job_id,),
            )
        ).fetchone()


async def _insert_legacy(job_id: str, payload: dict[str, Any]) -> str:
    text = json.dumps(payload)
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO results (job_id, status, result_json) VALUES (?, 'completed', ?)",
            (job_id, text),
        )
        await db.commit()
    return text


async def _insert_damaged(job_id: str) -> None:
    frame = zstd.compress(json.dumps(_payload(failure_count=20)).encode())
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO results (job_id, status, result_json) VALUES (?, 'running', ?)",
            (job_id, frame[: len(frame) // 2]),
        )
        await db.commit()


async def _insert_newer_encoding(job_id: str, blob: bytes) -> None:
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO results (job_id, status, result_json, job_name, build_number,"
            " submitted_by, summary, display_name, failure_ids, denorm_version)"
            " VALUES (?, 'running', ?, 'newer-job', 7, 'dana', 'newer summary', 'Newer Name', 'failure-x', ?)",
            (job_id, blob, storage._RESULTS_DENORM_VERSION),
        )
        await db.commit()


def _foreign_database(path: Path) -> bytes:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE other (id INTEGER)")
        conn.commit()
    finally:
        conn.close()
    return path.read_bytes()


def _result_kinds(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [
            row[0] for row in conn.execute("SELECT typeof(result_json) FROM results")
        ]
    finally:
        conn.close()


async def _checkpoint(path: Path) -> None:
    async with storage._connect_db(path) as db:
        await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


async def _detached_database(source: Path, path: Path, rows: int) -> bytes:
    await _checkpoint(source)
    path.write_bytes(source.read_bytes())
    async with storage._connect_db(path) as db:
        existing = (
            await (await db.execute("SELECT COUNT(*) FROM results")).fetchone()
        )[0]
    with patch.object(storage, "DB_PATH", path):
        for i in range(rows - existing):
            await _insert_legacy(
                f"job-copy-{path.stem}-{i}", _payload(failure_count=20)
            )
        await storage.backfill_results_denorm()
    await _checkpoint(path)
    return path.read_bytes()


async def _present_test_count_indexes() -> set[str]:
    async with storage._connect_db() as db:
        rows = await (
            await db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND name IN ('idx_results_test_counts', 'idx_results_denorm_pending_v3', 'idx_results_text_payload')"
            )
        ).fetchall()
        return {row[0] for row in rows}


def _xml(total: int) -> str:
    body = "<testsuite>" + "x" * (total - 23) + "</testsuite>"
    assert len(body) == total
    return body


def _decoded(row: Any) -> tuple[dict[str, Any], str]:
    raw = (
        zstd.decompress(row["result_json"])
        if row["kind"] == "blob"
        else row["result_json"]
    )
    text = raw.decode() if isinstance(raw, bytes) else raw
    return json.loads(text), text


# --- writer, compression codec & unreadable/newer encoding safety -----------


async def test_roundtrip_single_frame_size_gate_and_legacy_upgrade(
    _storage, monkeypatch
) -> None:
    """Full 414-failure payload roundtrips identically, encodes once, obeys size gate, and upgrades legacy TEXT."""
    calls = 0
    real_compress = zstd.compress

    def counting_compress(data: bytes, level: int = 0) -> bytes:
        nonlocal calls
        calls += 1
        return real_compress(data, level)

    monkeypatch.setattr(storage.zstd, "compress", counting_compress)
    payload = _payload()
    await storage.save_result("job-rt", "http://ci", "completed", payload)
    assert calls == 1

    row = await _stored("job-rt")
    assert row["kind"] == "blob" and row["result_json"].count(_ZSTD_MAGIC) == 1
    assert json.loads(zstd.decompress(row["result_json"])) == payload
    assert storage.parse_result_json(row["result_json"], job_id="job-rt") == payload

    stored = await storage.get_result("job-rt")
    assert stored["result"]["summary"] == payload["summary"]
    assert stored["result"]["request_params"] == payload["request_params"]
    assert stored["result"]["child_job_analyses"] == payload["child_job_analyses"]
    assert len(stored["result"]["failures"]) == 414
    assert len({f["analysis"]["analysis"] for f in stored["result"]["failures"]}) == 2
    assert (
        stored["result"]["failures"][0]["analysis"]["analysis"]
        == payload["failures"][0]["analysis"]["analysis"]
    )

    # Re-save stays single-framed.
    await storage.save_result("job-rt", "http://ci", "completed", payload)
    assert (await _stored("job-rt"))["result_json"].count(_ZSTD_MAGIC) == 1

    # Size gate: small payloads & larger-than-input frames stay TEXT.
    await storage.save_result(
        "job-small", "", "completed", {"job_name": "tiny", "summary": "ok"}
    )
    assert (await _stored("job-small"))["kind"] == "text"

    raw = json.dumps(_payload(failure_count=1))
    assert len(storage._encode_result_text(raw)) <= len(raw)
    monkeypatch.setattr(
        storage.zstd, "compress", lambda data, level=0: b"\x00" * (len(data) + 64)
    )
    assert storage._encode_result_text(raw) == raw
    await storage.save_result("job-no-gain", "", "completed", {"raw": raw})
    no_gain = await _stored("job-no-gain")
    assert no_gain["kind"] == "text" and no_gain["size"] == len(
        json.dumps({"raw": raw})
    )

    # Legacy TEXT row reads and patches cleanly.
    monkeypatch.setattr(storage.zstd, "compress", real_compress)
    legacy = _payload(failure_count=3)
    await _insert_legacy("job-legacy", legacy)
    assert (await _stored("job-legacy"))["kind"] == "text"
    await storage.patch_result_json(
        "job-legacy", lambda data: data.update({"summary": "patched"})
    )
    patched = storage.parse_result_json((await _stored("job-legacy"))["result_json"])
    assert patched["summary"] == "patched" and patched["failures"] == legacy["failures"]
    assert (await storage.get_result("job-legacy"))["result"]["summary"] == "patched"


async def test_writers_and_backfill_do_not_block_event_loop(
    _storage, monkeypatch
) -> None:
    """Writers and compression backfill offload zstd encoding so the event loop keeps ticking."""
    real_compress = zstd.compress
    ticks, ticks_per_encode = 0, []

    def slow_compress(data: bytes, level: int = 0) -> bytes:
        before = ticks
        time.sleep(0.05)
        ticks_per_encode.append(ticks - before)
        return real_compress(data, level)

    stop = False

    async def ticker() -> None:
        nonlocal ticks
        while not stop:
            ticks += 1
            await asyncio.sleep(0)

    monkeypatch.setattr(storage.zstd, "compress", slow_compress)
    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    payload = _payload(failure_count=20)
    await storage.save_result("job-loop", "http://ci", "completed", payload)
    await storage.update_status("job-loop", "completed", payload)
    stop = True
    await task
    assert len(ticks_per_encode) == 2 and min(ticks_per_encode) > 5
    assert (await _stored("job-loop"))["kind"] == "blob"

    # Backfill runs off-loop across batches.
    monkeypatch.setattr(storage.zstd, "compress", real_compress)
    for i in range(40):
        await _insert_legacy(f"job-bf-{i}", _payload(failure_count=40))
    await storage.backfill_results_denorm()

    ticks, stop = 0, False
    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    stats = await storage.backfill_result_json_compression(batch_size=5)
    stop = True
    await task
    assert stats["rows"] == 40 and ticks > stats["rows"] // 5


async def test_unreadable_and_damaged_frames_degrade_and_writes_replace_damaged(
    _storage, storage_logs
) -> None:
    """Damaged/unreadable frames degrade cleanly on reads; writers replace damaged frames with warnings."""
    frame = zstd.compress(json.dumps(_payload(failure_count=20)).encode())
    bad_values = (
        frame[: len(frame) // 2],
        zstd.compress(b"\xff\xfe\x00\x00not utf-8"),
        b"not a frame",
    )
    for bad in bad_values:
        assert storage.parse_result_json_lenient(bad, job_id="job-bad") is None
    with pytest.raises(storage.DamagedResultEncoding, match="truncated or corrupt"):
        storage.parse_result_json(bad_values[0], job_id="job-bad")
    with pytest.raises(storage.UnsupportedResultEncoding, match="not UTF-8 text"):
        storage.parse_result_json(b"\xff\xfe\x00not text", job_id="job-bad")
    for not_a_frame in (bad_values[1], bad_values[2]):
        assert storage.parse_result_json(not_a_frame, job_id="job-bad") is None

    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO results (job_id, status, result_json) VALUES ('job-bad', 'completed', ?)",
            (b"not a frame",),
        )
        await db.commit()
    assert (await storage.get_result("job-bad"))["result"] is None
    await storage.patch_result_json("job-bad", lambda data: data.update({"x": 1}))
    assert (await _stored("job-bad"))["result_json"] == b"not a frame"

    # Damaged zstd frames are replaced by save, update_status, and patch with per-job warnings.
    for job_id in ("damaged-save", "damaged-status", "damaged-patch"):
        await _insert_damaged(job_id)
    payload = _payload(failure_count=20)
    await storage.save_result("damaged-save", "http://ci", "completed", payload)
    assert (
        storage.parse_result_json((await _stored("damaged-save"))["result_json"])
        == payload
    )
    await storage.update_status("damaged-status", "completed", payload)
    assert (await storage.get_result("damaged-status"))["result"]["summary"] == payload[
        "summary"
    ]
    await storage.patch_result_json(
        "damaged-patch", lambda data: data.update({"summary": "patched"})
    )
    assert (await storage.get_result("damaged-patch"))["result"]["summary"] == "patched"
    for job_id in ("damaged-save", "damaged-status", "damaged-patch"):
        assert any(
            r.levelname == "WARNING" and job_id in r.getMessage()
            for r in storage_logs.records
        )


async def test_older_build_never_overwrites_a_newer_builds_payload(
    _storage, storage_logs
) -> None:
    """Every writer refuses UnsupportedResultEncoding at ERROR level, leaving row bytes & columns untouched."""
    blob = b"\xff\xfe\x00a payload from a newer build"
    job_ids = ("newer-save", "newer-status", "newer-patch")
    for job_id in job_ids:
        await _insert_newer_encoding(job_id, blob)

    payload = _payload(failure_count=20)
    with pytest.raises(
        storage.UnsupportedResultEncoding, match="newer result_json encoding"
    ):
        await storage.save_result("newer-save", "http://ci", "completed", payload)
    with pytest.raises(
        storage.UnsupportedResultEncoding, match="newer result_json encoding"
    ):
        await storage.update_status("newer-status", "completed", payload)
    with pytest.raises(
        storage.UnsupportedResultEncoding, match="newer result_json encoding"
    ):
        await storage.patch_result_json(
            "newer-patch", lambda data: data.update({"summary": "patched"})
        )

    for job_id in job_ids:
        row = await _stored(job_id)
        assert row["result_json"] == blob
        assert (
            row["job_name"],
            row["summary"],
            row["submitted_by"],
            row["failure_ids"],
            row["denorm_version"],
        ) == (
            "newer-job",
            "newer summary",
            "dana",
            "failure-x",
            storage._RESULTS_DENORM_VERSION,
        )
        levels = [
            r.levelname
            for r in storage_logs.records
            if job_id in r.getMessage() and r.levelno >= logging.WARNING
        ]
        assert levels == ["ERROR"]

    assert (await storage.get_result("newer-status"))["status"] == "running"
    await storage.fail_job_without_result_write(
        "newer-status", "write refused: newer result_json encoding"
    )
    assert (await _stored("newer-status"))["result_json"] == blob
    assert (await storage.get_result("newer-status"))["status"] == "failed"

    # Once replaced with decodable JSON, writes succeed again.
    async with storage._connect_db() as db:
        await db.execute(
            "UPDATE results SET result_json = ? WHERE job_id = 'newer-save'",
            (json.dumps(payload),),
        )
        await db.commit()
    await storage.save_result("newer-save", "http://ci", "completed", payload)
    assert (
        storage.parse_result_json((await _stored("newer-save"))["result_json"])
        == payload
    )


# --- backfill, single-connection sweeps & DB swap/foreign-file safety -------


async def test_backfill_byte_identical_shrinks_column_and_opens_once(
    _storage, storage_logs
) -> None:
    """Backfill preserves exact bytes, shrinks column >=5x, is idempotent, and opens one connection per sweep."""
    texts = [
        await _insert_legacy(f"job-c-{i}", _payload(failure_count=40))
        for i in range(10)
    ]
    real_connect, opens = storage.aiosqlite.connect, 0

    async def counting_connect(*args: Any, **kwargs: Any) -> Any:
        nonlocal opens
        opens += 1
        return await real_connect(*args, **kwargs)

    with patch.object(storage.aiosqlite, "connect", new=counting_connect):
        assert await storage.backfill_results_denorm() == 10
        assert opens == 1
    async with storage._connect_db() as db:
        before = (
            await (
                await db.execute(
                    "SELECT SUM(length(CAST(result_json AS BLOB))) FROM results"
                )
            ).fetchone()
        )[0]
    opens = 0
    with patch.object(storage.aiosqlite, "connect", new=counting_connect):
        stats = await storage.backfill_result_json_compression(batch_size=3)
    assert opens == 1 and stats["rows"] == 10

    async with storage._connect_db() as db:
        after = (
            await (
                await db.execute(
                    "SELECT SUM(length(CAST(result_json AS BLOB))) FROM results"
                )
            ).fetchone()
        )[0]
    assert (
        after == stats["bytes_after"] < stats["bytes_before"] == before
        and after <= before / 5
    )
    row0 = await _stored("job-c-0")
    assert (
        row0["kind"] == "blob"
        and zstd.decompress(row0["result_json"]) == texts[0].encode()
    )
    assert "result_json compression: starting" in storage_logs.text
    assert _STOPPED not in storage_logs.text
    assert (await storage.backfill_result_json_compression())["rows"] == 0


async def test_compression_does_not_overwrite_a_concurrent_patch(
    _storage, storage_logs
) -> None:
    """Compression UPDATE is a CAS on the text it read, never overwriting a concurrent patch."""
    await _insert_legacy("job-race", _payload(failure_count=40))
    await storage.backfill_results_denorm()
    newer = {"job_name": "newer", "request_params": {}, "failures": []}
    compress = storage._compress_result_rows

    def race(rows: list, **kwargs: Any) -> list:
        with sqlite3.connect(_storage) as conn:
            conn.execute(
                "UPDATE results SET result_json = ? WHERE job_id = 'job-race'",
                (json.dumps(newer),),
            )
        return compress(rows, **kwargs)

    with patch.object(storage, "_compress_result_rows", race):
        stats = await storage.backfill_result_json_compression()

    assert stats["rows"] == 0 and _STOPPED not in storage_logs.text
    row = await _stored("job-race")
    assert row["kind"] == "text" and json.loads(row["result_json"]) == newer


@pytest.mark.parametrize(
    ("when", "seed_count", "expected_rows", "check_wal"),
    [
        pytest.param("before_open", 1, 0, False, id="swap-while-opening"),
        pytest.param("after_open", 1, 0, False, id="swap-after-open"),
        pytest.param("first_batch", 2, 0, True, id="swap-first-batch-no-wal-leak"),
        pytest.param(
            "third_batch", 3, 2, False, id="swap-third-batch-reports-kept-not-done"
        ),
    ],
)
async def test_sweep_refuses_swapped_database(
    tmp_path: Path,
    storage_logs,
    when: str,
    seed_count: int,
    expected_rows: int,
    check_wal: bool,
) -> None:
    """A DB swapped before, during, or mid-pass never receives writes or leaked WAL frames."""
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    db_path = live_dir / "results.db"
    replacement = tmp_path / "replacement.db"
    with patch.object(storage, "DB_PATH", db_path):
        await storage.init_db()
        for i in range(seed_count):
            await _insert_legacy(f"job-swap-{i}", _payload(failure_count=20))
        await storage.backfill_results_denorm()
        replacement_bytes = await _detached_database(db_path, replacement, rows=4)

        calls = 0
        if when in ("before_open", "after_open"):
            real_connect = storage.aiosqlite.connect

            async def racing_connect(*args: Any, **kwargs: Any) -> Any:
                nonlocal calls
                calls += 1
                if when == "before_open" and calls == 1:
                    replacement.replace(db_path)
                db = await real_connect(*args, **kwargs)
                if when == "after_open" and calls == 1:
                    replacement.replace(db_path)
                return db

            with patch.object(storage.aiosqlite, "connect", new=racing_connect):
                stats = await storage.backfill_result_json_compression()
            assert calls == 1
        else:
            compress = storage._compress_result_rows
            trigger = 1 if when == "first_batch" else 3

            def swap_on_batch(rows: list, **kwargs: Any) -> list:
                nonlocal calls
                calls += 1
                if calls == trigger:
                    replacement.replace(db_path)
                return compress(rows, **kwargs)

            with patch.object(storage, "_compress_result_rows", swap_on_batch):
                stats = await storage.backfill_result_json_compression(batch_size=1)
            assert calls == trigger

    assert stats["rows"] == expected_rows
    assert db_path.read_bytes() == replacement_bytes
    assert _result_kinds(db_path) == ["text"] * 4
    assert len([r for r in storage_logs.records if _STOPPED in r.getMessage()]) == 1
    if when == "third_batch":
        assert "result_json compression: done" not in storage_logs.text
        assert (
            "result_json compression: stopped after 2 row(s) compressed"
            in storage_logs.text
        )
    if check_wal:
        wal = live_dir / f"{db_path.name}-wal"
        assert not wal.exists() or wal.stat().st_size == 0


@pytest.mark.parametrize("damage", ["unlink", "replace"])
async def test_database_damaged_between_batches_and_report_pinned_to_fd(
    _storage, storage_logs, tmp_path: Path, damage: str
) -> None:
    """Unlink or foreign replacement mid-pass never touches the foreign file or recreates unlinked DB."""
    db_path = _storage
    await _insert_legacy("job-stop-1", _payload(failure_count=20))
    await _insert_legacy("job-stop-2", _payload(failure_count=20))
    await storage.backfill_results_denorm()

    # Storage report stays pinned to the open FD even when a larger file replaces the path.
    if damage == "replace":
        bigger = tmp_path / "bigger.db"
        conn = sqlite3.connect(bigger)
        try:
            conn.execute("CREATE TABLE filler (b BLOB)")
            conn.executemany(
                "INSERT INTO filler VALUES (?)",
                [(b"x" * 1024,)] * max(400, (db_path.stat().st_size // 1024) + 200),
            )
            conn.commit()
        finally:
            conn.close()
        target = tmp_path / "report.db"
        target.write_bytes(db_path.read_bytes())
        async with storage._open_sweep_db(target, "report") as sweep:
            assert sweep is not None
            before = await storage._db_storage_report(sweep.db)
            assert str(bigger.stat().st_size) not in before
            bigger.replace(target)
            assert await storage._db_storage_report(sweep.db) == before

    foreign = tmp_path / "foreign.db"
    foreign_bytes = _foreign_database(foreign)
    compress, calls = storage._compress_result_rows, 0

    def damage_on_second(rows: list, **kwargs: Any) -> list:
        nonlocal calls
        calls += 1
        if calls == 2:
            if damage == "unlink":
                db_path.unlink()
            else:
                foreign.replace(db_path)
        return compress(rows, **kwargs)

    with patch.object(storage, "_compress_result_rows", damage_on_second):
        stats = await storage.backfill_result_json_compression(batch_size=1)

    assert calls == 2
    if damage == "unlink":
        assert stats["rows"] == 2 and not db_path.exists()
        assert "stopped after 2 row(s) compressed" in storage_logs.text
        assert f"no file report: {db_path} is gone" in storage_logs.text
    else:
        assert stats["rows"] == 1 and db_path.read_bytes() == foreign_bytes
        assert len([r for r in storage_logs.records if _STOPPED in r.getMessage()]) == 1


async def test_sweep_checkpoint_cancellation_busy_and_lock_error(
    _storage, storage_logs
) -> None:
    """Cancelled checkpoint closes connection; busy checkpoint logs; OperationalError propagates."""
    closed: list[bool] = []
    real_close = storage.aiosqlite.Connection.close
    real_execute = storage.aiosqlite.Connection.execute

    async def close(self: Any) -> None:
        closed.append(True)
        await real_close(self)

    async def cancel_exec(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        if "wal_checkpoint" in sql:
            raise asyncio.CancelledError
        return await real_execute(self, sql, *args, **kwargs)

    with (
        patch.object(storage.aiosqlite.Connection, "close", close),
        patch.object(storage.aiosqlite.Connection, "execute", cancel_exec),
        pytest.raises(asyncio.CancelledError),
    ):
        async with storage._open_sweep_db(_storage, "cancelled"):
            pass
    assert closed == [True]

    class _BusyCheckpoint:
        async def fetchall(self) -> list[tuple[int, int, int]]:
            return [(1, 4152, -1)]

    async def busy_exec(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        return (
            _BusyCheckpoint()
            if "wal_checkpoint" in sql
            else await real_execute(self, sql, *args, **kwargs)
        )

    with patch.object(storage.aiosqlite.Connection, "execute", busy_exec):
        async with storage._open_sweep_db(_storage, "busy") as sweep:
            assert sweep is not None
    assert "kept 4152 of 4152 journal frame(s) (checkpoint busy=1)" in storage_logs.text

    with (
        patch.object(
            storage,
            "_has_results_table",
            side_effect=sqlite3.OperationalError("database is locked"),
        ),
        pytest.raises(sqlite3.OperationalError, match="database is locked"),
    ):
        await storage.backfill_result_json_compression()


async def test_sweep_ignores_missing_corrupt_and_foreign_databases(
    tmp_path: Path,
) -> None:
    """Sweeps never create missing DBs, alter corrupt/empty files, or touch foreign SQLite schemas."""
    gone = tmp_path / "gone.db"
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is not a sqlite database" * 8)
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")

    for name, setup_sql in (
        (
            "foreign-results.db",
            [
                "CREATE TABLE results (job_id TEXT, result_json TEXT)",
                "INSERT INTO results VALUES ('j', '{}')",
            ],
        ),
        (
            "rollback.db",
            ["CREATE TABLE other (id INTEGER)", "INSERT INTO other VALUES (1)"],
        ),
        (
            "wal.db",
            [
                "PRAGMA journal_mode=WAL",
                "CREATE TABLE other (id INTEGER)",
                "INSERT INTO other VALUES (1)",
            ],
        ),
    ):
        conn = sqlite3.connect(tmp_path / name)
        for stmt in setup_sql:
            conn.execute(stmt)
        conn.commit()
        conn.close()

    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for path in (
        gone,
        corrupt,
        empty,
        tmp_path / "foreign-results.db",
        tmp_path / "rollback.db",
        tmp_path / "wal.db",
    ):
        with patch.object(storage, "DB_PATH", path):
            assert await storage.backfill_results_denorm() == 0
            assert await storage.backfill_result_json_compression() == _EMPTY_STATS

    assert not gone.exists()
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


# --- denormalized columns & indexes -----------------------------------------


async def test_denorm_repairs_legacy_old_writer_and_v2_blob_preserving_frame(
    _storage, storage_logs
) -> None:
    """Denorm backfill handles late legacy rows, old-build rewrites (denorm & compress), and v2 BLOB->v3."""
    # 1. Ordering guard + late legacy row repaired then compressed.
    payload = _payload(failure_count=20)
    await _insert_legacy("job-late", payload)
    assert (await storage.backfill_result_json_compression())["rows"] == 0
    assert (await _stored("job-late"))["kind"] == "text"
    async with storage._connect_db() as db:
        assert await storage._migration_applied(db, storage._RESULTS_DENORM_KEY)
    assert await storage.backfill_results_denorm() == 1
    row = await _stored("job-late")
    assert (
        row["submitted_by"],
        row["summary"],
        row["display_name"],
        row["denorm_version"],
    ) == (
        "yuval",
        "many failures",
        "Human Name",
        storage._RESULTS_DENORM_VERSION,
    )
    assert "failure-0" in row["failure_ids"] and "child-failure-1" in row["failure_ids"]
    assert (await storage.backfill_result_json_compression())["rows"] == 1
    assert (await _stored("job-late"))["kind"] == "blob"

    # 2. Old-build TEXT rewrite repaired by both denorm sweep and compression sweep.
    for job_id, run_compress in (("job-old-denorm", False), ("job-old-compress", True)):
        await _insert_legacy(job_id, _payload(failure_count=20))
        assert await storage.backfill_results_denorm() == 1
        newer = _payload(failure_count=20, summary="newer summary", job_name="renamed")
        newer["request_params"]["submitted_by"] = "dana"
        newer["failures"].append(
            {"id": f"fail-{job_id}", "test_name": "t", "error": "e"}
        )
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE results SET result_json = ? WHERE job_id = ?",
                (json.dumps(newer), job_id),
            )
            await db.commit()
        if run_compress:
            assert (await storage.backfill_result_json_compression())["rows"] >= 1
        else:
            assert await storage.backfill_results_denorm() == 1
            assert await storage.backfill_results_denorm() == 0
        repaired = await _stored(job_id)
        assert (repaired["summary"], repaired["submitted_by"]) == (
            "newer summary",
            "dana",
        )
        assert f"fail-{job_id}" in repaired["failure_ids"]
        if run_compress:
            assert (
                repaired["kind"] == "blob"
                and storage.parse_result_json(repaired["result_json"]) == newer
            )

    # 3. Compressed v2 BLOB derives v3 failure_count/passed_count without modifying frame bytes.
    v2_payload = {
        "job_name": "v2-blob-job",
        "build_number": 77,
        "build_id": "b-77",
        "passed_count": 5,
        "failures": [],
        "child_job_analyses": [
            {
                "id": "child-1",
                "failures": [
                    {"id": "child-fail-1", "test_name": "t", "error": "x" * 2000}
                ],
                "failed_children": [],
            }
        ],
    }
    raw_frame = zstd.compress(json.dumps(v2_payload).encode())
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO results (job_id, status, result_json, job_name, build_number, build_id,"
            " failure_ids, failure_count, passed_count, denorm_version)"
            " VALUES ('job-v2-blob', 'completed', ?, 'v2-blob-job', 77, 'b-77', 'child-1 child-fail-1', 0, 0, 2)",
            (raw_frame,),
        )
        await db.commit()
    assert await storage.backfill_results_denorm() == 1
    v3 = await _stored("job-v2-blob")
    assert v3["kind"] == "blob" and v3["result_json"] == raw_frame
    assert (v3["failure_count"], v3["passed_count"], v3["denorm_version"]) == (
        1,
        5,
        storage._RESULTS_DENORM_VERSION,
    )
    assert await storage.backfill_results_denorm() == 0


@pytest.mark.parametrize("initial_kind", ["legacy_text", "v2_blob"])
async def test_denorm_sweep_cas_race_preserves_concurrent_patch(
    _storage, initial_kind: str
) -> None:
    """A concurrent patch during denorm derivation wins the CAS on both TEXT and v2 BLOB rows."""
    job_id = f"job-race-{initial_kind}"
    if initial_kind == "legacy_text":
        await _insert_legacy(
            job_id,
            {
                "job_name": "race",
                "summary": "one",
                "failures": [{"id": "f-0", "test_name": "t0"}],
            },
        )
        expected_pending_ver = 0
    else:
        raw_frame = zstd.compress(
            json.dumps(
                {
                    "job_name": "race",
                    "passed_count": 2,
                    "failures": [{"id": "f-0", "test_name": "t0", "error": "y" * 2000}],
                }
            ).encode()
        )
        async with storage._connect_db() as db:
            await db.execute(
                "INSERT INTO results (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                " VALUES (?, 'completed', ?, 0, 0, 2)",
                (job_id, raw_frame),
            )
            await db.commit()
        expected_pending_ver = 2

    derive, deriving, release = (
        storage._denorm_row_params,
        threading.Event(),
        threading.Event(),
    )

    def delayed(rows: list) -> list:
        deriving.set()
        assert release.wait(10)
        return derive(rows)

    with patch.object(storage, "_denorm_row_params", delayed):
        sweep = asyncio.create_task(storage.backfill_results_denorm())
        assert await asyncio.to_thread(deriving.wait, 10)
        await storage.patch_result_json(
            job_id,
            lambda d: (
                d["failures"].append(
                    {"id": "f-raced", "test_name": "tr", "error": "boom"}
                ),
                d.__setitem__("passed_count", 9),
            ),
        )
        release.set()
        assert await sweep == 0

    row = await _stored(job_id)
    assert (
        row["denorm_version"] == expected_pending_ver
        and "f-raced" in row["failure_ids"]
    )

    assert await storage.backfill_results_denorm() == 1
    done = await _stored(job_id)
    assert (
        done["denorm_version"] == storage._RESULTS_DENORM_VERSION
        and "f-raced" in done["failure_ids"]
    )
    assert done["failure_count"] == 2 and done["passed_count"] == 9
    assert (await storage.find_failure_by_uuid("f-raced"))["job_id"] == job_id


async def test_denorm_sweep_survives_an_undecodable_row(_storage, storage_logs) -> None:
    """A damaged BLOB is skipped and counted without blocking healthy v2 BLOB or legacy TEXT rows."""
    await _insert_damaged("job-damaged-denorm")
    v2_frame = zstd.compress(
        json.dumps({**_payload(failure_count=2), "passed_count": 4}).encode()
    )
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO results (job_id, status, result_json, denorm_version) VALUES ('job-good-v2-blob', 'completed', ?, 2)",
            (v2_frame,),
        )
        await db.commit()
    await _insert_legacy("job-good-legacy-text", _payload(failure_count=1))

    assert await storage.backfill_results_denorm() == 2
    assert "Startup skipped job_id=job-damaged-denorm" in storage_logs.text
    assert storage.undecodable_result_count() == 1
    assert (await _stored("job-damaged-denorm"))["denorm_version"] == 0
    blob_row = await _stored("job-good-v2-blob")
    assert (
        blob_row["denorm_version"],
        blob_row["kind"],
        blob_row["failure_count"],
        blob_row["passed_count"],
    ) == (
        storage._RESULTS_DENORM_VERSION,
        "blob",
        3,
        4,
    )
    text_row = await _stored("job-good-legacy-text")
    assert (text_row["denorm_version"], text_row["failure_count"]) == (
        storage._RESULTS_DENORM_VERSION,
        2,
    )


async def test_denorm_partial_payload_omissions_vs_explicit_clears(_storage) -> None:
    """Omitted keys preserve existing denorm columns; explicitly cleared keys clear them."""
    await storage.save_result(
        job_id="job-partial",
        status="running",
        result={
            "job_name": "partial-job",
            "build_number": 42,
            "build_id": "999",
            "display_name": "Human Name",
            "summary": "all analysed",
            "request_params": {"submitted_by": "yuval"},
            "failures": [{"id": "fail-kept-1", "test_name": "t1", "error": "e1"}],
        },
    )
    await storage.update_status(
        "job-partial", "failed", result={"job_name": "partial-job", "error": "boom"}
    )
    assert await storage.backfill_results_denorm() == 1
    row = await _stored("job-partial")
    assert (
        row["build_id"],
        row["build_number"],
        row["submitted_by"],
        row["display_name"],
        row["failure_ids"],
        row["summary"],
    ) == (
        "999",
        42,
        "yuval",
        "Human Name",
        "fail-kept-1",
        "all analysed",
    )

    # Explicit fill-in replaces preserved values; explicit empty string clears them.
    cleared = _payload(failure_count=1, summary="fresh")
    cleared["build_id"] = "1000"
    cleared["request_params"]["submitted_by"] = ""
    cleared["display_name"] = ""
    async with storage._connect_db() as db:
        await db.execute(
            "UPDATE results SET result_json = ? WHERE job_id = 'job-partial'",
            (json.dumps(cleared),),
        )
        await db.commit()
    assert await storage.backfill_results_denorm() == 1
    after = await _stored("job-partial")
    assert (
        after["build_id"],
        after["submitted_by"],
        after["display_name"],
        after["summary"],
    ) == ("1000", "", "", "fresh")
    assert await storage.list_dashboard_submitters() == []
    assert await storage.backfill_results_denorm() == 0


async def test_init_db_leaves_legacy_alone_and_denorm_resumes_after_kill(
    _storage,
) -> None:
    """init_db is schema-only; interrupted denorm sweep keeps committed pages and resumes."""
    texts = [
        await _insert_legacy(f"job-res-{i}", _payload(failure_count=40))
        for i in range(3)
    ]
    await storage.init_db()
    row0 = await _stored("job-res-0")
    assert (row0["kind"], row0["result_json"], row0["denorm_version"]) == (
        "text",
        texts[0],
        0,
    )

    derive, pages = storage._denorm_row_params, 0

    def kill_after_first(rows: list) -> list:
        nonlocal pages
        pages += 1
        if pages > 1:
            raise RuntimeError("pod killed mid-sweep")
        return derive(rows)

    with (
        patch.object(storage, "_denorm_row_params", kill_after_first),
        pytest.raises(RuntimeError, match="pod killed"),
    ):
        await storage.backfill_results_denorm(batch_size=1)

    assert (await _stored("job-res-0"))[
        "denorm_version"
    ] == storage._RESULTS_DENORM_VERSION
    assert (await _stored("job-res-1"))["denorm_version"] == 0
    assert (await storage.backfill_result_json_compression())["rows"] == 1

    async with storage._connect_db() as db:
        await db.execute(
            "UPDATE results SET summary = 'sentinel' WHERE job_id = 'job-res-0'"
        )
        await db.commit()
    assert await storage.backfill_results_denorm(batch_size=1) == 2
    assert (await _stored("job-res-0"))["summary"] == "sentinel"
    for i in (1, 2):
        r = await _stored(f"job-res-{i}")
        assert (
            r["denorm_version"] == storage._RESULTS_DENORM_VERSION
            and r["submitted_by"] == "yuval"
        )


async def test_test_count_indexes_lifecycle_error_resilience_and_noop(
    tmp_path: Path,
) -> None:
    """Indexes are eager on empty DB, deferred on upgrade, created despite page error, and noop without BEGIN."""
    db_path = tmp_path / "indexes.db"
    with patch.object(storage, "DB_PATH", db_path):
        await storage.init_db()
        assert await _present_test_count_indexes() == _TEST_COUNT_INDEXES

        await _insert_legacy("job-up", _payload(failure_count=2))
        async with storage._connect_db() as db:
            for idx in _TEST_COUNT_INDEXES:
                await db.execute(f"DROP INDEX {idx}")
            await db.commit()

        await storage.init_db()
        assert await _present_test_count_indexes() == set()
        assert await storage.backfill_results_denorm() == 1
        assert await _present_test_count_indexes() == _TEST_COUNT_INDEXES

        # Already-v3 BLOB with dropped indexes: deferred on init_db, rebuilt by backfill.
        assert (await storage.backfill_result_json_compression())["rows"] == 1
        async with storage._connect_db() as db:
            for idx in _TEST_COUNT_INDEXES:
                await db.execute(f"DROP INDEX {idx}")
            await db.commit()
        await storage.init_db()
        assert await _present_test_count_indexes() == set()
        assert await storage.backfill_results_denorm() == 0
        assert await _present_test_count_indexes() == _TEST_COUNT_INDEXES

        # Page derivation error still builds indexes without masking the primary error.
        await _insert_legacy("job-err-pending", _payload(failure_count=1))
        async with storage._connect_db() as db:
            for idx in _TEST_COUNT_INDEXES:
                await db.execute(f"DROP INDEX {idx}")
            await db.commit()

        async def _boom(*_a, **_kw) -> int:
            raise RuntimeError("transient page failure")

        with (
            patch.object(storage, "_derive_denorm_pages", side_effect=_boom),
            pytest.raises(RuntimeError, match="transient"),
        ):
            await storage.backfill_results_denorm()
        assert await _present_test_count_indexes() == _TEST_COUNT_INDEXES

        async def _secondary_boom(*_a, **_kw) -> None:
            raise OSError("secondary index failure")

        with (
            patch.object(storage, "_derive_denorm_pages", side_effect=_boom),
            patch.object(
                storage, "_ensure_test_count_indexes", side_effect=_secondary_boom
            ),
            pytest.raises(RuntimeError, match="transient"),
        ):
            await storage.backfill_results_denorm()

        # _ensure_test_count_indexes avoids BEGIN IMMEDIATE and is a read-only noop when present.
        async with storage._connect_db() as db:
            for idx in _TEST_COUNT_INDEXES:
                await db.execute(f"DROP INDEX {idx}")
            await db.commit()
            stmts: list[str] = []
            await db.set_trace_callback(stmts.append)
            await storage._ensure_test_count_indexes(db)
            assert not any("BEGIN" in s.upper() for s in stmts)
            assert len([s for s in stmts if "CREATE INDEX" in s.upper()]) == 3
            stmts.clear()
            await storage._ensure_test_count_indexes(db)
            assert len(stmts) == 1 and "sqlite_master" in stmts[0]
            await db.set_trace_callback(None)


async def test_submitted_by_index_is_a_plain_column_index(_storage) -> None:
    """Expression index is replaced once by a plain column index used by EXPLAIN QUERY PLAN."""
    async with storage._connect_db() as db:
        await db.execute("DROP INDEX IF EXISTS idx_results_submitted_by")
        await db.execute(
            "CREATE INDEX idx_results_submitted_by ON results (json_extract(result_json, '$.request_params.submitted_by'))"
        )
        await db.execute(
            "DELETE FROM _migrations_applied WHERE key = ?",
            (storage._SUBMITTED_BY_INDEX_KEY,),
        )
        await db.commit()

    await storage.init_db()
    async with storage._connect_db() as db:
        columns = [
            r["name"]
            for r in await (
                await db.execute("PRAGMA index_info(idx_results_submitted_by)")
            ).fetchall()
        ]
        plan = " ".join(
            r["detail"]
            for r in await (
                await db.execute(f"EXPLAIN QUERY PLAN {storage._SUBMITTER_LIST_SQL}")
            ).fetchall()
        )
        schema_before = (await (await db.execute("PRAGMA schema_version")).fetchone())[
            0
        ]
    assert columns == ["submitted_by"] and "idx_results_submitted_by" in plan

    await storage.init_db()
    async with storage._connect_db() as db:
        assert (await (await db.execute("PRAGMA schema_version")).fetchone())[
            0
        ] == schema_before


# --- SQL query sites on compressed and unswept legacy rows ------------------


async def test_sql_sites_read_compressed_rows(_storage) -> None:
    """Submitter picker/filter, timeout filter, audit target resolution, and failure UUID lookup work on BLOB rows."""
    await storage.save_result("job-ok", "", "completed", _payload(failure_count=5))
    await storage.save_result(
        "job-to",
        "",
        "failed",
        _payload(failure_count=5, summary="analysis timed out after 600s"),
    )
    assert (await _stored("job-ok"))["kind"] == "blob" and (await _stored("job-to"))[
        "kind"
    ] == "blob"

    assert await storage.list_dashboard_submitters() == ["yuval"]
    assert {
        j["job_id"]
        for j in (
            await storage.list_results_for_dashboard_filtered(submitters={"yuval"})
        )["jobs"]
    } == {"job-ok", "job-to"}
    assert (await storage.list_results_for_dashboard_filtered(submitters={"someone"}))[
        "jobs"
    ] == []
    assert await storage.get_job_submitters(["job-ok"]) == {"job-ok": "yuval"}
    assert [
        j["job_id"]
        for j in (
            await storage.list_results_for_dashboard_filtered(status=["timeout"])
        )["jobs"]
    ] == ["job-to"]

    async with storage._connect_db() as db:
        resolved = await storage._audit_target_jobs(
            db, ["job-ok", "Human Name", "big-job", "origin-only"]
        )
    assert resolved["job-ok"] == ("job-ok", "Human Name")
    assert resolved["Human Name"][1] == "Human Name" and "origin-only" not in resolved

    top = await storage.find_failure_by_uuid("failure-3")
    assert top is not None and top["failure"]["test_name"] == "test_3"
    child = await storage.find_failure_by_uuid("child-failure-1")
    assert child is not None and (
        child["child_job_name"],
        child["child_build_number"],
    ) == ("child-job", 7)
    assert await storage.find_failure_by_uuid("not-a-uuid") is None


async def test_sql_sites_read_unswept_legacy_rows(_storage) -> None:
    """Audit labels, failure UUID lookup, and job submitters fall back to legacy TEXT before denorm sweep runs."""
    await _insert_legacy("job-leg", _payload(failure_count=3))
    row = await _stored("job-leg")
    assert (
        row["kind"],
        row["submitted_by"],
        row["failure_ids"],
        row["denorm_version"],
    ) == ("text", "", "", 0)

    async with storage._connect_db() as db:
        resolved = await storage._audit_target_jobs(
            db, ["job-leg", "Human Name", "big-job"]
        )
    assert (
        resolved["job-leg"]
        == resolved["Human Name"]
        == resolved["big-job"]
        == ("job-leg", "Human Name")
    )

    assert (await storage.find_failure_by_uuid("failure-1"))["job_id"] == "job-leg"
    assert (await storage.find_failure_by_uuid("child-failure-1"))[
        "child_job_name"
    ] == "child-job"
    assert await storage.get_job_submitters(["job-leg", "job-missing"]) == {
        "job-leg": "yuval"
    }

    assert await storage.backfill_results_denorm() == 1
    assert (await storage.find_failure_by_uuid("failure-1"))["job_id"] == "job-leg"
    assert await storage.get_job_submitters(["job-leg"]) == {"job-leg": "yuval"}


# --- write lock, per-job ordering, status-only & multi-worker CAS (#433) ----


@pytest.mark.parametrize("parked_writer", ["save_result", "update_status"])
async def test_a_slow_encode_does_not_hold_the_write_lock(
    _storage, monkeypatch, parked_writer: str
) -> None:
    """Other jobs' writes complete while one job's payload encode is parked."""
    payload = _payload(failure_count=20)
    for job_id in ("job-lock-status-a", "job-lock-status-b"):
        await storage.save_result(job_id, "", "running", payload)

    def write(job_id: str):
        if job_id.startswith("job-lock-save"):
            return storage.save_result(job_id, "", "completed", payload)
        return storage.update_status(job_id, "completed", payload)

    job_ids = (
        "job-lock-save-a",
        "job-lock-save-b",
        "job-lock-status-a",
        "job-lock-status-b",
    )
    parked = (
        "job-lock-save-a" if parked_writer == "save_result" else "job-lock-status-a"
    )
    rivals = [j for j in job_ids if j != parked]
    encoding, release, real_compress = (
        threading.Event(),
        threading.Event(),
        zstd.compress,
    )

    def parked_first(data: bytes, level: int = 0) -> bytes:
        if not encoding.is_set():
            encoding.set()
            assert release.wait(60)
        return real_compress(data, level)

    monkeypatch.setattr(storage.zstd, "compress", parked_first)
    encoder = asyncio.create_task(write(parked))
    rival_tasks: list[asyncio.Task[None]] = []
    try:
        assert await asyncio.to_thread(encoding.wait, 60)
        rival_tasks = [asyncio.create_task(write(j)) for j in rivals]
        await asyncio.gather(*rival_tasks)
        assert not encoder.done()
    finally:
        await asyncio.gather(*rival_tasks, return_exceptions=True)
        release.set()
        await encoder

    for job_id in ("job-lock-save-a", "job-lock-save-b"):
        assert (await _stored(job_id))["kind"] == "blob"
    for job_id in ("job-lock-status-a", "job-lock-status-b"):
        stored = await storage.get_result(job_id)
        assert (
            stored["status"] == "completed"
            and stored["result"]["summary"] == payload["summary"]
        )


@pytest.mark.parametrize("rival", ["patch", "status_only"])
async def test_same_job_writers_serialize_without_losing_edits_or_status(
    _storage, monkeypatch, rival: str
) -> None:
    """A patch or status-only write waits for an in-flight payload encode on the same job."""
    job_id = f"job-serial-{rival}"
    await storage.save_result(job_id, "", "running", _payload(failure_count=20))
    encoding, encodes = threading.Event(), []

    if rival == "patch":
        real_compress = zstd.compress

        def slow_first(data: bytes, level: int = 0) -> bytes:
            encodes.append(len(encodes))
            if len(encodes) == 1:
                encoding.set()
                time.sleep(0.15)
            return real_compress(data, level)

        monkeypatch.setattr(storage.zstd, "compress", slow_first)
        first = asyncio.create_task(
            storage.save_result(
                job_id, "", "completed", _payload(failure_count=20, summary="finishing")
            )
        )
        await asyncio.to_thread(encoding.wait)
        second = asyncio.create_task(
            storage.patch_result_json(
                job_id,
                lambda d: d["request_params"].__setitem__(
                    "reanalyzed_to_job_ids", ["job-child"]
                ),
            )
        )
        assert not second.done()
        await first
        await second
        stored = storage.parse_result_json(
            (await _stored(job_id))["result_json"], job_id=job_id
        )
        assert stored["summary"] == "finishing" and stored["request_params"][
            "reanalyzed_to_job_ids"
        ] == ["job-child"]
        assert len(encodes) == 2
    else:
        real_dump = storage._dump_result_json

        def slow_dump(result: dict[str, Any], *, job_id: str) -> Any:
            encodes.append(len(encodes))
            if len(encodes) == 1:
                encoding.set()
                time.sleep(0.15)
            return real_dump(result, job_id=job_id)

        monkeypatch.setattr(storage, "_dump_result_json", slow_dump)
        first = asyncio.create_task(
            storage.update_status(
                job_id, "failed", _payload(failure_count=20, summary="boom")
            )
        )
        await asyncio.to_thread(encoding.wait)
        second = asyncio.create_task(storage.update_status(job_id, "completed"))
        assert not second.done()
        assert await first is True and await second is True
        stored = await storage.get_result(job_id)
        assert (
            stored["status"] == "completed"
            and stored["result"]["summary"] == "boom"
            and len(encodes) == 1
        )


async def test_status_only_update_guard_and_zero_encode(_storage, monkeypatch) -> None:
    """Moved expect_status refuses transition; status-only updates never decode, encode, or hop threads."""
    await storage.save_result("job-st", "", "running", _payload(failure_count=20))
    before = (await _stored("job-st"))["result_json"]

    def boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("status-only update touched result_json")

    monkeypatch.setattr(storage, "_dump_result_json", boom)
    monkeypatch.setattr(storage, "parse_result_json", boom)
    hops: list[Any] = []
    real_to_thread = asyncio.to_thread

    async def counting_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        hops.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", counting_to_thread)
    assert await storage.update_status("job-st", "completed") is True
    assert hops == [] and (await _stored("job-st"))["result_json"] == before
    assert (
        await storage.update_status("job-st", "aborted", expect_status="running")
        is False
    )
    async with storage._connect_db() as db:
        assert (
            await (
                await db.execute("SELECT status FROM results WHERE job_id = 'job-st'")
            ).fetchone()
        )[0] == "completed"


async def test_usage_after_snapshot_and_legacy_read_backfill_races(
    _storage, monkeypatch
) -> None:
    """Post-snapshot usage merges on next write; legacy read UUID backfill never clobbers patches or invents IDs."""
    # 1. Usage recorded during encode lands in usage table and merges on next write.
    await storage.save_result("job-usage", "", "running", _payload(failure_count=20))
    real_dump, encoding, encodes = storage._dump_result_json, threading.Event(), []

    def slow_dump(result: dict[str, Any], *, job_id: str) -> Any:
        encodes.append(len(encodes))
        if len(encodes) == 1:
            encoding.set()
            time.sleep(0.15)
        return real_dump(result, job_id=job_id)

    with patch.object(storage, "_dump_result_json", slow_dump):
        finishing = asyncio.create_task(
            storage.update_status(
                "job-usage", "completed", _payload(failure_count=20, summary="fin")
            )
        )
        await asyncio.to_thread(encoding.wait)
        await storage.record_token_usage(
            "job-usage", "claude", "opus", "primary", input_tokens=7, output_tokens=3
        )
        assert await finishing is True
    assert (
        "total_input_tokens"
        not in storage.parse_result_json((await _stored("job-usage"))["result_json"])[
            "token_usage"
        ]
    )
    await storage.update_status(
        "job-usage", "completed", _payload(failure_count=20, summary="fin")
    )
    assert (
        storage.parse_result_json((await _stored("job-usage"))["result_json"])[
            "token_usage"
        ]["total_input_tokens"]
        == 7
    )

    # 2. Legacy read backfill does not clobber a concurrent patch.
    legacy = _payload(failure_count=3)
    for f in legacy["failures"]:
        f.pop("id")
    await _insert_legacy("job-leg-read", legacy)
    real_connect, opened, patch_task = storage._connect_db, 0, None

    @contextlib.asynccontextmanager
    async def racing_connect():
        nonlocal opened, patch_task
        opened += 1
        if opened == 2:
            patch_task = asyncio.create_task(
                storage.patch_result_json(
                    "job-leg-read", lambda d: d.update({"summary": "patched"})
                )
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(patch_task), 0.15)
        async with real_connect() as db:
            yield db

    with patch.object(storage, "_connect_db", racing_connect):
        read = await storage.get_result("job-leg-read")
    assert patch_task is not None
    await patch_task
    stored = storage.parse_result_json((await _stored("job-leg-read"))["result_json"])
    ids = [f["id"] for f in stored["failures"]]
    assert stored["summary"] == "patched" and len(set(ids)) == 3
    assert [f["id"] for f in read["result"]["failures"]] == ids

    # 3. Refused rival backfill returns the IDs already persisted by the winner.
    legacy2 = _payload(failure_count=3)
    for f in legacy2["failures"]:
        f.pop("id")
    await _insert_legacy("job-refused-bf", legacy2)
    second_read = storage.parse_result_json_lenient(
        json.dumps(legacy2), job_id="job-refused-bf"
    )
    first = await storage.get_result("job-refused-bf")
    refused = await storage._backfill_failure_uuids("job-refused-bf", second_read)
    stored_ids = [
        f["id"]
        for f in storage.parse_result_json(
            (await _stored("job-refused-bf"))["result_json"]
        )["failures"]
    ]
    assert (
        [f["id"] for f in first["result"]["failures"]]
        == [f["id"] for f in refused["failures"]]
        == stored_ids
    )
    for fid in stored_ids:
        assert await storage.find_failure_by_uuid(fid) is not None


async def test_two_processes_editing_one_job_keep_both_edits(
    _storage, monkeypatch
) -> None:
    """Without a shared in-process lock, CAS retry preserves both workers' patches."""
    await storage.save_result(
        "job-two-workers", "", "running", _payload(failure_count=2)
    )
    monkeypatch.setattr(storage, "_job_write_lock", lambda _job_id: asyncio.Lock())
    real_connect, opened = storage._connect_db, 0
    first_read, second_written = asyncio.Event(), asyncio.Event()

    @contextlib.asynccontextmanager
    async def pausing_connect():
        nonlocal opened
        opened += 1
        if opened == 2:
            first_read.set()
            await second_written.wait()
        async with real_connect() as db:
            yield db

    monkeypatch.setattr(storage, "_connect_db", pausing_connect)
    first = asyncio.create_task(
        storage.patch_result_json(
            "job-two-workers", lambda d: d.update({"first": True})
        )
    )
    await asyncio.wait_for(first_read.wait(), 5)
    await storage.patch_result_json(
        "job-two-workers", lambda d: d.update({"second": True})
    )
    second_written.set()
    await first

    stored = storage.parse_result_json(
        (await _stored("job-two-workers"))["result_json"], job_id="job-two-workers"
    )
    assert stored["first"] is True and stored["second"] is True


# --- inline size limit for enriched_xml (#456) ------------------------------


async def test_enriched_xml_inline_limit_across_writers_and_sweeps(_storage) -> None:
    """Documents <= limit stay inline; > limit are omitted across save, status, patch, backfill, and sweeps."""
    limit = storage._ENRICHED_XML_INLINE_MAX_CHARS
    at_limit, over_limit, small = _xml(limit), _xml(limit + 1), _xml(50_000)

    # save_result: inclusive at limit, dropped 1 char over.
    await storage.save_result(
        "job-at",
        "http://ci",
        "completed",
        _payload(failure_count=2) | {"enriched_xml": at_limit},
    )
    kept = (await storage.get_result("job-at"))["result"]
    assert kept["enriched_xml"] == at_limit and "enriched_xml_omitted" not in kept

    await storage.save_result(
        "job-over",
        "http://ci",
        "completed",
        _payload(failure_count=3) | {"enriched_xml": over_limit},
    )
    stored, text = _decoded(await _stored("job-over"))
    assert stored["enriched_xml"] is None and stored["enriched_xml_omitted"] == {
        "characters": len(over_limit),
        "limit": limit,
    }
    assert (
        over_limit[:4096] not in text
        and stored["summary"] == "many failures"
        and len(stored["failures"]) == 3
    )

    # update_status obeys limit.
    await storage.save_result("job-st-xml", "", "running", _payload(failure_count=2))
    assert await storage.update_status(
        "job-st-xml",
        "completed",
        _payload(failure_count=2) | {"enriched_xml": over_limit},
    )
    assert (await storage.get_result("job-st-xml"))["result"]["enriched_xml"] is None

    # patch_result_json: preserves omission on unrelated patch, clears on small, omits on oversized.
    await storage.patch_result_json("job-over", lambda d: d.update({"patched": True}))
    p1 = (await storage.get_result("job-over"))["result"]
    assert (
        p1["enriched_xml"] is None
        and p1["enriched_xml_omitted"]["characters"] == len(over_limit)
        and p1["patched"] is True
    )
    await storage.patch_result_json(
        "job-over", lambda d: d.update({"enriched_xml": small})
    )
    p2 = (await storage.get_result("job-over"))["result"]
    assert p2["enriched_xml"] == small and "enriched_xml_omitted" not in p2
    await storage.patch_result_json(
        "job-over", lambda d: d.update({"enriched_xml": over_limit})
    )
    assert (await storage.get_result("job-over"))["result"]["enriched_xml"] is None

    # Legacy failure-id backfill drops oversized enriched_xml instead of re-inlining.
    legacy = _payload(failure_count=2) | {"enriched_xml": over_limit}
    for f in legacy["failures"]:
        f.pop("id")
    await _insert_legacy("job-leg-xml", legacy)
    await storage.get_result("job-leg-xml")
    leg_stored, leg_text = _decoded(await _stored("job-leg-xml"))
    assert leg_stored["enriched_xml"] is None and over_limit[:4096] not in leg_text
    assert all(f["id"] for f in leg_stored["failures"])

    # Background sweeps preserve omission marker without re-inlining.
    marker = {"characters": 4_000_000, "limit": limit}
    await _insert_legacy(
        "job-swept",
        _payload(failure_count=30)
        | {"enriched_xml": None, "enriched_xml_omitted": marker},
    )
    assert await storage.backfill_results_denorm() >= 1
    assert (await storage.backfill_result_json_compression())["rows"] >= 1
    swept_row = await _stored("job-swept")
    assert swept_row["kind"] == "blob"
    swept_data, _ = _decoded(swept_row)
    assert (
        swept_data["enriched_xml"] is None
        and swept_data["enriched_xml_omitted"] == marker
    )


async def test_every_writer_reports_exactly_the_documents_it_dropped(
    _storage, _omission_sink, storage_logs
) -> None:
    """Omission sink fires once per dropped document across all writers, never on no-ops/refusals."""
    limit = storage._ENRICHED_XML_INLINE_MAX_CHARS
    huge, expected = _xml(limit + 1), {"characters": limit + 1, "limit": limit}

    await storage.save_result(
        "job-r-save",
        "",
        "completed",
        _payload(failure_count=2) | {"enriched_xml": huge},
    )
    assert _omission_sink == [("job-r-save", expected)]

    _omission_sink.clear()
    await storage.save_result("job-r-status", "", "running", _payload(failure_count=2))
    assert await storage.update_status(
        "job-r-status", "completed", _payload(failure_count=2) | {"enriched_xml": huge}
    )
    assert _omission_sink == [("job-r-status", expected)]

    _omission_sink.clear()
    await storage.save_result("job-r-patch", "", "completed", _payload(failure_count=2))
    await storage.patch_result_json(
        "job-r-patch", lambda d: d.update({"enriched_xml": huge})
    )
    assert _omission_sink == [("job-r-patch", expected)]

    _omission_sink.clear()
    legacy = _payload(failure_count=2) | {"enriched_xml": huge}
    for f in legacy["failures"]:
        f.pop("id")
    await _insert_legacy("job-r-bf", legacy)
    await storage.get_result("job-r-bf")
    assert _omission_sink == [("job-r-bf", expected)]

    # Same-sized repeat drop reports again; unrelated patch, fitting doc, refused write, and status-only report nothing.
    _omission_sink.clear()
    await storage.patch_result_json(
        "job-r-save", lambda d: d.update({"enriched_xml": _xml(limit + 1)})
    )
    assert _omission_sink == [("job-r-save", expected)]

    _omission_sink.clear()
    await storage.patch_result_json("job-r-save", lambda d: d.update({"patched": True}))
    await storage.patch_result_json(
        "job-r-save", lambda d: d.update({"enriched_xml": _xml(1_000)})
    )
    await _insert_newer_encoding("job-r-refused", b"\xff\xfe\x00newer payload")
    with pytest.raises(storage.UnsupportedResultEncoding):
        await storage.save_result(
            "job-r-refused",
            "",
            "completed",
            _payload(failure_count=2) | {"enriched_xml": huge},
        )
    await storage.save_result("job-r-status", "", "running")
    assert await storage.update_status("job-r-status", "completed") is True
    assert _omission_sink == []

    # Unregistered sink logs a warning and still lands the write.
    storage.set_enriched_xml_omission_sink(None)
    await storage.save_result(
        "job-r-unsunk",
        "",
        "completed",
        _payload(failure_count=2) | {"enriched_xml": huge},
    )
    stored = (await storage.get_result("job-r-unsunk"))["result"]
    assert stored["enriched_xml"] is None and stored["enriched_xml_omitted"] == expected
    assert (
        len(
            [
                r
                for r in storage_logs.records
                if r.levelno >= logging.WARNING
                and "job-r-unsunk" in r.getMessage()
                and "sink" in r.getMessage()
            ]
        )
        == 1
    )
