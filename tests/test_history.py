"""Tests for failure history, child-job history, test_entries, and classify-source security."""

import asyncio
import json
import os
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiosqlite
import pytest
from starlette.testclient import TestClient

from rootcoz import main as main_mod
from rootcoz import storage
from rootcoz.config import clear_settings_cache


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    """Set up a test database with storage.DB_PATH patched."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


def _failure_item(
    test_name: str = "tests.TestA.test_one",
    *,
    error: str = "failed",
    sig: str = "sig-1",
    classification: str = "CODE ISSUE",
    details: str = "...",
) -> dict[str, Any]:
    return {
        "test_name": test_name,
        "error": error,
        "error_signature": sig,
        "analysis": {"classification": classification, "details": details},
    }


def _result_doc(
    job_name: str = "ocp-4.16-e2e",
    build_number: Any = 1,
    failures: list[dict[str, Any]] | None = None,
    child_job_analyses: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "job_name": job_name,
        "build_number": build_number,
        "failures": failures or [],
        "child_job_analyses": child_job_analyses or [],
        **extra,
    }


async def _insert_build(
    db: aiosqlite.Connection,
    job_id: str,
    job_name: str,
    *,
    status: str = "completed",
    build_number: int = 1,
    created_at: str | None = None,
    result_payload: Any | None = None,
) -> None:
    payload = (
        json.dumps(_result_doc(job_name, build_number))
        if result_payload is None
        else (
            result_payload
            if isinstance(result_payload, (str, bytes))
            else json.dumps(result_payload)
        )
    )
    if created_at is not None:
        await db.execute(
            "INSERT INTO results (job_id, build_url, status, result_json, job_name, created_at)"
            " VALUES (?, '', ?, ?, ?, ?)",
            (job_id, status, payload, job_name, created_at),
        )
    else:
        await db.execute(
            "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
            " VALUES (?, '', ?, ?, ?)",
            (job_id, status, payload, job_name),
        )


async def _insert_test_entry(
    db: aiosqlite.Connection,
    job_id: str,
    test_name: str,
    status: str,
    *,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> None:
    await db.execute(
        "INSERT INTO test_entries"
        " (job_id, child_job_name, child_build_number, test_name, duration, status)"
        " VALUES (?, ?, ?, ?, 1.0, ?)",
        (job_id, child_job_name, child_build_number, test_name, status),
    )


async def _insert_failure(
    db: aiosqlite.Connection,
    job_id: str,
    job_name: str,
    test_name: str,
    *,
    child_job_name: str = "",
    child_build_number: int = 0,
    build_number: int = 1,
    classification: str = "PRODUCT BUG",
    error_message: str = "boom",
    error_signature: str = "sig-1",
    analyzed_at: str | None = None,
) -> None:
    cols = (
        "job_id, job_name, build_number, test_name, error_message, "
        "error_signature, classification, child_job_name, child_build_number"
    )
    vals: list[Any] = [
        job_id,
        job_name,
        build_number,
        test_name,
        error_message,
        error_signature,
        classification,
        child_job_name,
        child_build_number,
    ]
    if analyzed_at is not None:
        cols += ", analyzed_at"
        vals.append(analyzed_at)
    placeholders = ", ".join("?" for _ in vals)
    await db.execute(
        f"INSERT INTO failure_history ({cols}) VALUES ({placeholders})", vals
    )


async def _seed_runs(db_path: Path, runs: list[dict[str, Any]]) -> None:
    """Declaratively seed builds, test_entries, failure_history, and comments in one transaction."""
    async with aiosqlite.connect(db_path) as db:
        for idx, run in enumerate(runs, start=1):
            jid = run["job_id"]
            job_name = run.get("job_name", "ocp-e2e")
            build_num = run.get("build_number", idx)
            ts = run.get("created_at")
            if run.get("insert_build", True):
                await _insert_build(
                    db,
                    jid,
                    job_name,
                    status=run.get("status", "completed"),
                    build_number=build_num,
                    created_at=ts,
                    result_payload=run.get("result_payload"),
                )
            for entry in run.get("entries", ()):
                await _insert_test_entry(
                    db,
                    jid,
                    entry["test_name"],
                    entry["status"],
                    child_job_name=entry.get("child_job_name", ""),
                    child_build_number=entry.get("child_build_number", 0),
                )
            for fail in run.get("failures", ()):
                await _insert_failure(
                    db,
                    jid,
                    job_name,
                    fail["test_name"],
                    child_job_name=fail.get("child_job_name", ""),
                    child_build_number=fail.get("child_build_number", 0),
                    build_number=build_num,
                    classification=fail.get("classification", "PRODUCT BUG"),
                    error_message=fail.get("error_message", "boom"),
                    error_signature=fail.get("error_signature", "sig-1"),
                    analyzed_at=fail.get("analyzed_at", ts),
                )
            for cmt in run.get("comments", ()):
                await db.execute(
                    "INSERT INTO comments (job_id, test_name, comment, error_signature, username, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        jid,
                        cmt["test_name"],
                        cmt["comment"],
                        cmt.get("error_signature", ""),
                        cmt.get("username", "alice"),
                        cmt.get("created_at", ts or "2026-04-01 10:00:00"),
                    ),
                )
        await db.commit()


def _record_query_plans(db_path: Path):
    """Context manager patching storage DB access to record EXPLAIN QUERY PLANs."""

    @contextmanager
    def _ctx():
        plans: list[tuple[str, list[str]]] = []

        class _PlanProxy:
            def __init__(self, conn):
                self._conn = conn

            async def execute(self, sql: str, params=()):
                if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                    cur = await self._conn.execute("EXPLAIN QUERY PLAN " + sql, params)
                    plans.append((sql, [r[-1] for r in await cur.fetchall()]))
                return await self._conn.execute(sql, params)

            def __getattr__(self, name: str):
                return getattr(self._conn, name)

        @asynccontextmanager
        async def _rec_connect():
            async with aiosqlite.connect(db_path) as conn:
                conn.row_factory = aiosqlite.Row
                yield _PlanProxy(conn)

        with (
            patch.object(storage, "DB_PATH", db_path),
            patch.object(storage, "_connect_db", _rec_connect),
        ):
            yield plans

    return _ctx()


class TestPopulateFailureHistory:
    @pytest.mark.parametrize(
        (
            "job_id",
            "doc",
            "expected_build_number",
            "expected_build_id",
            "expected_count",
        ),
        [
            (
                "job-1",
                _result_doc(
                    "ocp-4.16-e2e",
                    247,
                    [
                        _failure_item(
                            "tests.network.TestDNS.test_lookup",
                            error="DNS failed",
                            sig="sig-abc123",
                            classification="PRODUCT BUG",
                        ),
                        _failure_item(
                            "tests.storage.TestPV.test_create",
                            error="PV timeout",
                            sig="sig-def456",
                        ),
                    ],
                ),
                247,
                "247",
                2,
            ),
            (
                "job-prow",
                _result_doc(
                    "periodic-ci-e2e-aws",
                    0,
                    [_failure_item(sig="sig-prow")],
                    build_id="2072319655766134784",
                ),
                0,
                "2072319655766134784",
                1,
            ),
            (
                "job-overflow",
                _result_doc(
                    "periodic-ci-e2e-aws",
                    "9223372036854775808",
                    [_failure_item(sig="sig-overflow")],
                    build_id="9223372036854775808",
                ),
                0,
                "9223372036854775808",
                1,
            ),
            (
                "job-bool",
                _result_doc(
                    "periodic-ci-e2e-aws", True, [_failure_item(sig="sig-bool")]
                ),
                0,
                "",
                1,
            ),
        ],
        ids=[
            "top_level",
            "prow_build_id",
            "sqlite_int_overflow",
            "reject_bool_build_number",
        ],
    )
    async def test_populate_top_level_and_build_id_handling(
        self,
        setup_test_db,
        job_id,
        doc,
        expected_build_number,
        expected_build_id,
        expected_count,
    ):
        await storage.populate_failure_history(job_id, doc)
        async with aiosqlite.connect(setup_test_db) as db:
            db.row_factory = aiosqlite.Row
            rows = [
                dict(r)
                for r in await (
                    await db.execute(
                        "SELECT * FROM failure_history WHERE job_id = ? ORDER BY test_name",
                        (job_id,),
                    )
                ).fetchall()
            ]
        assert len(rows) == expected_count
        assert rows[0]["build_number"] == expected_build_number
        assert rows[0]["build_id"] == expected_build_id
        assert rows[0]["child_job_name"] == "" and rows[0]["child_build_number"] == 0

    async def test_populate_child_and_nested_failed_children(self, setup_test_db):
        await storage.populate_failure_history(
            "job-child",
            _result_doc(
                "pipeline-main",
                100,
                child_job_analyses=[
                    {
                        "job_name": "child-e2e",
                        "build_number": 50,
                        "failures": [_failure_item(sig="sig-child1")],
                        "failed_children": [],
                    }
                ],
            ),
        )
        await storage.populate_failure_history(
            "job-nested",
            _result_doc(
                "pipeline-main",
                200,
                child_job_analyses=[
                    {
                        "job_name": "mid-pipeline",
                        "build_number": 10,
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "leaf-job",
                                "build_number": 5,
                                "failures": [
                                    _failure_item(
                                        "tests.Deep.test_nested",
                                        sig="sig-deep",
                                        classification="PRODUCT BUG",
                                    )
                                ],
                                "failed_children": [],
                            }
                        ],
                    }
                ],
            ),
        )
        async with aiosqlite.connect(setup_test_db) as db:
            db.row_factory = aiosqlite.Row
            child_rows = [
                dict(r)
                for r in await (
                    await db.execute(
                        "SELECT * FROM failure_history WHERE job_id = 'job-child'"
                    )
                ).fetchall()
            ]
            nested_rows = [
                dict(r)
                for r in await (
                    await db.execute(
                        "SELECT * FROM failure_history WHERE job_id = 'job-nested'"
                    )
                ).fetchall()
            ]
        assert len(child_rows) == 1
        assert (
            child_rows[0]["child_job_name"],
            child_rows[0]["child_build_number"],
            child_rows[0]["job_name"],
        ) == ("child-e2e", 50, "pipeline-main")
        assert len(nested_rows) == 1 and nested_rows[0]["child_job_name"] == "leaf-job"

    async def test_populate_idempotent_empty_and_clears_stale_rows(self, setup_test_db):
        failing = _result_doc(
            "ocp-4.16-e2e", 247, [_failure_item("tests.TestA.test_one")]
        )
        await storage.populate_failure_history("job-idem", failing)
        await storage.populate_failure_history("job-idem", failing)
        await storage.populate_failure_history("job-other", failing)
        await storage.populate_failure_history(
            "job-empty", _result_doc("ocp-4.16-e2e", 1)
        )

        # Re-analysis with empty failures removes stale rows for that job only.
        await storage.populate_failure_history(
            "job-idem", _result_doc("ocp-4.16-e2e", 247)
        )

        async with aiosqlite.connect(setup_test_db) as db:
            counts = dict(
                await (
                    await db.execute(
                        "SELECT job_id, COUNT(*) FROM failure_history GROUP BY job_id"
                    )
                ).fetchall()
            )
        assert counts == {"job-other": 1}


class TestBackfillFailureHistory:
    async def test_backfill_populates_missing_and_is_resumable(self, setup_test_db):
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "existing-1",
                    "job_name": "some-job",
                    "result_payload": _result_doc(
                        "some-job", 1, [_failure_item("test_existing")]
                    ),
                    "failures": [{"test_name": "test_existing"}],
                },
                {
                    "job_id": "backfill-1",
                    "job_name": "ocp-4.16-e2e",
                    "result_payload": _result_doc(
                        "ocp-4.16-e2e",
                        100,
                        [_failure_item(sig="sig-bf1", classification="PRODUCT BUG")],
                    ),
                },
                {
                    "job_id": "backfill-2",
                    "job_name": "ocp-4.16-e2e",
                    "result_payload": _result_doc(
                        "ocp-4.16-e2e",
                        200,
                        [_failure_item("tests.TestB.test_two", sig="sig-bf2")],
                    ),
                },
            ],
        )
        await storage.backfill_failure_history()
        async with aiosqlite.connect(setup_test_db) as db:
            counts = dict(
                await (
                    await db.execute(
                        "SELECT job_id, COUNT(*) FROM failure_history GROUP BY job_id"
                    )
                ).fetchall()
            )
        assert counts == {"existing-1": 1, "backfill-1": 1, "backfill-2": 1}

    async def test_backfill_skips_non_completed_results(self, setup_test_db):
        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json) VALUES ('p-1', '', 'pending', NULL)"
            )
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json) VALUES ('f-1', '', 'failed', ?)",
                (json.dumps({"error": "boom"}),),
            )
            await db.commit()
        await storage.backfill_failure_history()
        async with aiosqlite.connect(setup_test_db) as db:
            assert (
                await (
                    await db.execute("SELECT COUNT(*) FROM failure_history")
                ).fetchone()
            )[0] == 0


class TestHistoryQueries:
    async def test_get_test_history_basic_filtered_and_nonexistent(self, setup_test_db):
        test_name = "tests.network.TestDNS.test_lookup"
        runs = [
            {
                "job_id": f"job-{i}",
                "job_name": "ocp-4.16-e2e",
                "build_number": i + 1,
                "failures": [
                    {
                        "test_name": test_name,
                        "error_signature": "sig-dns",
                        "analyzed_at": f"2026-03-{15 + i:02d} 10:00:00",
                    }
                ]
                if i < 3
                else [],
                "comments": [
                    {
                        "test_name": test_name,
                        "comment": "Opened bug: OCPBUGS-12345",
                        "error_signature": "sig-dns",
                        "username": "motti",
                    }
                ]
                if i == 0
                else [],
            }
            for i in range(5)
        ] + [
            {
                "job_id": "job-other",
                "job_name": "other-job",
                "failures": [
                    {
                        "test_name": test_name,
                        "error_signature": "sig-dns",
                        "classification": "CODE ISSUE",
                    }
                ],
            },
            {"job_id": "job-other-2", "job_name": "other-job"},
        ]
        await _seed_runs(setup_test_db, runs)

        basic = await storage.get_test_history(test_name)
        assert basic["failures"] == 4
        assert basic["comments"][0]["comment"] == "Opened bug: OCPBUGS-12345"

        filtered = await storage.get_test_history(test_name, job_name="ocp-4.16-e2e")
        assert (filtered["failures"], filtered["total_runs"], filtered["passes"]) == (
            3,
            5,
            2,
        )
        assert filtered["last_classification"] == "PRODUCT BUG"
        assert filtered["classifications"] == {"PRODUCT BUG": 3}

        missing = await storage.get_test_history("nonexistent.test")
        assert (missing["test_name"], missing["failures"], missing["recent_runs"]) == (
            "nonexistent.test",
            0,
            [],
        )

    async def test_search_by_signature_found_and_nonexistent(self, setup_test_db):
        runs = [
            {
                "job_id": f"job-sig-{t}-{i}",
                "job_name": "ocp-e2e",
                "insert_build": False,
                "failures": [{"test_name": t, "error_signature": "sig-shared"}],
            }
            for t, n in (("tests.TestA.test_one", 3), ("tests.TestB.test_two", 2))
            for i in range(n)
        ]
        await _seed_runs(setup_test_db, runs)
        found = await storage.search_by_signature("sig-shared")
        assert (
            found["signature"],
            found["total_occurrences"],
            found["unique_tests"],
            len(found["tests"]),
        ) == ("sig-shared", 5, 2, 2)
        missing = await storage.search_by_signature("nonexistent-sig")
        assert (missing["total_occurrences"], missing["tests"]) == (0, [])

    async def test_get_job_stats_basic_and_nonexistent(self, setup_test_db):
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": f"stats-{i}",
                    "job_name": "ocp-e2e",
                    "failures": [{"test_name": "tests.TestA.test_one"}]
                    if i < 2
                    else [],
                }
                for i in range(3)
            ],
        )
        stats = await storage.get_job_stats("ocp-e2e")
        assert (
            stats["job_name"],
            stats["total_builds_analyzed"],
            stats["builds_with_failures"],
        ) == ("ocp-e2e", 3, 2)
        assert len(stats["most_common_failures"]) >= 1
        assert (await storage.get_job_stats("nonexistent-job"))[
            "total_builds_analyzed"
        ] == 0


class TestChildJobHistory:
    """Tests for matching child_job_name across history and job stats queries (#715)."""

    async def test_child_job_test_history_matching_exclude_and_mixed(
        self, setup_test_db
    ):
        t = "tests.api.TestRunner.test_case"
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "p-0",
                    "job_name": "parent-pipeline",
                    "entries": [
                        {
                            "test_name": t,
                            "status": "failed",
                            "child_job_name": "child-runner",
                            "child_build_number": 10,
                        }
                    ],
                    "failures": [
                        {
                            "test_name": t,
                            "child_job_name": "child-runner",
                            "child_build_number": 10,
                        }
                    ],
                },
                {
                    "job_id": "p-1",
                    "job_name": "parent-pipeline",
                    "entries": [
                        {
                            "test_name": t,
                            "status": "passed",
                            "child_job_name": "child-runner",
                            "child_build_number": 11,
                        }
                    ],
                },
                {
                    "job_id": "p-2",
                    "job_name": "parent-pipeline",
                    "entries": [
                        {
                            "test_name": t,
                            "status": "passed",
                            "child_job_name": "child-runner",
                            "child_build_number": 12,
                        }
                    ],
                },
                {
                    "job_id": "p-other",
                    "job_name": "parent-pipeline",
                    "entries": [
                        {
                            "test_name": t,
                            "status": "passed",
                            "child_job_name": "other-child",
                            "child_build_number": 20,
                        }
                    ],
                },
                # Mixed standalone + child under "runner-a"
                {
                    "job_id": "standalone-1",
                    "job_name": "runner-a",
                    "entries": [{"test_name": t, "status": "failed"}],
                    "failures": [{"test_name": t}],
                },
                {
                    "job_id": "parent-rf",
                    "job_name": "parent-mix",
                    "entries": [
                        {
                            "test_name": t,
                            "status": "failed",
                            "child_job_name": "runner-a",
                            "child_build_number": 2,
                        }
                    ],
                    "failures": [
                        {
                            "test_name": t,
                            "child_job_name": "runner-a",
                            "child_build_number": 2,
                        }
                    ],
                },
                {
                    "job_id": "parent-rp",
                    "job_name": "parent-mix",
                    "entries": [
                        {
                            "test_name": t,
                            "status": "passed",
                            "child_job_name": "runner-a",
                            "child_build_number": 3,
                        }
                    ],
                },
            ],
        )

        child_res = await storage.get_test_history(t, job_name="child-runner")
        assert (
            child_res["failures"],
            child_res["total_runs"],
            child_res["passes"],
            child_res["failure_rate"],
        ) == (1, 3, 2, round(1 / 3, 4))
        parent_res = await storage.get_test_history(t, job_name="parent-pipeline")
        assert (
            parent_res["failures"],
            parent_res["total_runs"],
            parent_res["passes"],
        ) == (1, 4, 3)

        excl_fail = await storage.get_test_history(
            t, job_name="child-runner", exclude_job_id="p-0"
        )
        assert (
            excl_fail["failures"],
            excl_fail["total_runs"],
            excl_fail["passes"],
        ) == (0, 2, 2)
        excl_pass = await storage.get_test_history(
            t, job_name="child-runner", exclude_job_id="p-2"
        )
        assert (
            excl_pass["failures"],
            excl_pass["total_runs"],
            excl_pass["passes"],
        ) == (1, 2, 1)

        mixed = await storage.get_test_history(t, job_name="runner-a")
        assert (mixed["total_runs"], mixed["failures"], mixed["passes"]) == (3, 2, 1)

    async def test_child_job_stats_matching_exclude_legacy_and_empty_name(
        self, setup_test_db
    ):
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "sc-0",
                    "job_name": "parent-p",
                    "entries": [
                        {
                            "test_name": "tests.t1",
                            "status": "failed",
                            "child_job_name": "child-r",
                            "child_build_number": 1,
                        }
                    ],
                    "failures": [
                        {
                            "test_name": "tests.t1",
                            "child_job_name": "child-r",
                            "child_build_number": 1,
                        }
                    ],
                },
                {
                    "job_id": "sc-1",
                    "job_name": "parent-p",
                    "entries": [
                        {
                            "test_name": "tests.t1",
                            "status": "failed",
                            "child_job_name": "child-r",
                            "child_build_number": 2,
                        }
                    ],
                    "failures": [
                        {
                            "test_name": "tests.t1",
                            "child_job_name": "child-r",
                            "child_build_number": 2,
                        }
                    ],
                },
                {
                    "job_id": "sc-2",
                    "job_name": "parent-p",
                    "entries": [
                        {
                            "test_name": "tests.t1",
                            "status": "passed",
                            "child_job_name": "child-r",
                            "child_build_number": 3,
                        }
                    ],
                },
                {
                    "job_id": "sc-run",
                    "job_name": "parent-p",
                    "status": "running",
                    "failures": [
                        {
                            "test_name": "tests.ignored",
                            "child_job_name": "child-r",
                            "child_build_number": 4,
                        }
                    ],
                },
                {
                    "job_id": "sc-other",
                    "job_name": "parent-p",
                    "entries": [
                        {
                            "test_name": "tests.t1",
                            "status": "passed",
                            "child_job_name": "other-child",
                            "child_build_number": 5,
                        }
                    ],
                },
                # Legacy child without test_entries
                {
                    "job_id": "leg-1",
                    "job_name": "parent-leg",
                    "failures": [
                        {
                            "test_name": "tests.leg",
                            "child_job_name": "legacy-child",
                            "child_build_number": 1,
                        }
                    ],
                },
                # Standalone row with empty child_job_name
                {
                    "job_id": "stand-1",
                    "job_name": "standalone-job",
                    "entries": [{"test_name": "tests.s", "status": "failed"}],
                    "failures": [{"test_name": "tests.s"}],
                },
            ],
        )

        stats = await storage.get_job_stats("child-r")
        assert (
            stats["total_builds_analyzed"],
            stats["builds_with_failures"],
            stats["overall_failure_rate"],
        ) == (3, 2, round(2 / 3, 4))
        common = [f["test_name"] for f in stats["most_common_failures"]]
        assert "tests.t1" in common and "tests.ignored" not in common

        excl = await storage.get_job_stats("child-r", exclude_job_id="sc-0")
        assert (
            excl["total_builds_analyzed"],
            excl["builds_with_failures"],
            excl["overall_failure_rate"],
        ) == (2, 1, 0.5)
        assert (await storage.get_job_stats("parent-p"))["total_builds_analyzed"] == 4

        leg = await storage.get_job_stats("legacy-child")
        assert (
            leg["total_builds_analyzed"],
            leg["builds_with_failures"],
            leg["overall_failure_rate"],
        ) == (1, 1, 1.0)

        empty = await storage.get_job_stats("")
        assert (
            empty["total_builds_analyzed"],
            empty["builds_with_failures"],
            empty["most_common_failures"],
        ) == (0, 0, [])
        async with aiosqlite.connect(setup_test_db) as db:
            assert await storage._count_completed_builds_for_job(db, "") == 0

    @pytest.mark.parametrize(
        ("child_name", "spec", "expected_trend"),
        [
            (
                "child-worsening",
                [(2, "completed"), (2, "completed"), (10, "completed"), (2, "running")],
                "worsening",
            ),
            (
                "child-improving",
                [
                    (2, "completed"),
                    (2, "running"),
                    (2, "running"),
                    (10, "completed"),
                    (10, "completed"),
                ],
                "improving",
            ),
            (
                "child-stable",
                [(2, "completed"), (2, "running"), (10, "completed")],
                "stable",
            ),
        ],
    )
    async def test_get_job_stats_child_job_recent_trend(
        self, setup_test_db, child_name, spec, expected_trend
    ):
        now = datetime.now(tz=UTC)
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": f"{child_name}-{idx}",
                    "job_name": f"parent-{child_name}",
                    "status": status,
                    "build_number": idx,
                    "failures": [
                        {
                            "test_name": "tests.t",
                            "child_job_name": child_name,
                            "child_build_number": idx,
                            "analyzed_at": (now - timedelta(days=days)).strftime(
                                "%Y-%m-%d %H:%M:%S"
                            ),
                        }
                    ],
                }
                for idx, (days, status) in enumerate(spec, start=1)
            ],
        )
        assert (await storage.get_job_stats(child_name))[
            "recent_trend"
        ] == expected_trend

    async def test_get_all_failures_matches_child_job_name_and_search_escapes_like(
        self, setup_test_db
    ):
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": f"f-{i}",
                    "job_name": "parent-pipeline",
                    "insert_build": False,
                    "failures": [
                        {
                            "test_name": f"tests.t{i}",
                            "child_job_name": cname,
                            "child_build_number": i,
                        }
                    ],
                }
                for i, cname in enumerate(
                    ("child-runner", "runner_a", "runnerXa"), start=1
                )
            ],
        )
        by_job = await storage.get_all_failures(job_name="child-runner")
        assert (
            by_job["total"] == 1
            and by_job["failures"][0]["child_job_name"] == "child-runner"
        )

        by_search = await storage.get_all_failures(search="child-runner")
        assert (
            by_search["total"] == 1
            and by_search["failures"][0]["child_job_name"] == "child-runner"
        )

        # LIKE metacharacter escaping: '_' must match literal underscore, not 'X', and '%' matches nothing.
        underscore = await storage.get_all_failures(search="runner_a")
        assert (
            underscore["total"] == 1
            and underscore["failures"][0]["child_job_name"] == "runner_a"
        )
        assert (await storage.get_all_failures(search="%"))["total"] == 0

    async def test_child_job_indexes_and_query_plan(self, setup_test_db):
        async with aiosqlite.connect(setup_test_db) as db:
            indexes = {
                r[0]
                for r in await (
                    await db.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                ).fetchall()
            }
            assert {
                "idx_fh_child_job_name",
                "idx_test_entries_child_job",
                "idx_result_child_jobs_name",
            } <= indexes
            for i in range(50):
                jid = f"plan-{i}"
                await _insert_build(db, jid, f"parent-{i % 5}", build_number=i + 1)
                await db.execute(
                    "INSERT INTO result_child_jobs (job_id, child_job_name) VALUES (?, ?)",
                    (jid, f"child-{i % 10}"),
                )
                await _insert_test_entry(
                    db,
                    jid,
                    f"tests.t_{i % 10}",
                    "passed",
                    child_job_name=f"child-{i % 10}",
                    child_build_number=i + 1,
                )
                await _insert_failure(
                    db,
                    jid,
                    f"parent-{i % 5}",
                    f"tests.t_{i % 10}",
                    child_job_name=f"child-{i % 10}",
                    child_build_number=i + 1,
                )
            await db.execute("ANALYZE")
            await db.commit()

        with _record_query_plans(setup_test_db) as plans:
            await storage.get_job_stats("child-1")
            await storage.get_test_history("tests.t_1", job_name="child-1")

        union_plans = [
            p
            for sql, p in plans
            if "UNION" in sql and "test_entries te" in sql and "NOT EXISTS" not in sql
        ]
        assert union_plans, f"Expected 3-branch UNION query in plans: {plans}"
        union_plan = union_plans[0]
        for idx_name in (
            "idx_results_job_name",
            "idx_result_child_jobs_name",
            "idx_test_entries_child_job",
            "idx_fh_child_job_name",
        ):
            assert any(idx_name in step for step in union_plan), (idx_name, union_plan)
        assert not any(
            "SCAN te" in step or "SCAN test_entries" in step for step in union_plan
        ), union_plan

        fh_plans = [p for sql, p in plans if "COUNT(DISTINCT fh.job_id)" in sql]
        assert fh_plans and not any("SCAN fh" in step for step in fh_plans[0]), fh_plans

    async def test_child_job_indexes_deferred_on_non_empty_upgrade(self, setup_test_db):
        expected = {
            "idx_fh_child_job_name",
            "idx_test_entries_child_job",
            "idx_test_entries_name_job_status",
            "idx_results_child_jobs_pending",
        }

        async def _present() -> set[str]:
            async with aiosqlite.connect(setup_test_db) as db:
                ph = ", ".join("?" * len(expected))
                rows = await (
                    await db.execute(
                        f"SELECT name FROM sqlite_master WHERE type='index' AND name IN ({ph})",
                        tuple(expected),
                    )
                ).fetchall()
                return {r[0] for r in rows}

        assert await _present() == expected
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "upg-1",
                    "job_name": "parent-upg",
                    "entries": [
                        {
                            "test_name": "tests.t",
                            "status": "passed",
                            "child_job_name": "child-upg",
                            "child_build_number": 1,
                        }
                    ],
                    "failures": [
                        {
                            "test_name": "tests.t",
                            "child_job_name": "child-upg",
                            "child_build_number": 1,
                        }
                    ],
                }
            ],
        )
        async with aiosqlite.connect(setup_test_db) as db:
            for idx in expected:
                await db.execute(f"DROP INDEX {idx}")
            await db.commit()
        assert await _present() == set()

        # init_db() must NOT synchronously build indexes on non-empty tables; backfill creates them.
        await storage.init_db()
        assert await _present() == set()
        await storage.backfill_results_denorm()
        assert await _present() == expected

    async def test_child_build_without_test_entries_or_failures_is_counted(
        self, setup_test_db
    ):
        await storage.save_result(
            "rcj-1",
            status="completed",
            result=_result_doc(
                "parent-rcj",
                1,
                child_job_analyses=[
                    {
                        "job_name": "mid-pipeline",
                        "build_number": 10,
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "leaf-child",
                                "build_number": 100,
                                "failures": [
                                    _failure_item(
                                        "tests.leaf.test_one",
                                        sig="sig-leaf",
                                        classification="PRODUCT BUG",
                                    )
                                ],
                            }
                        ],
                    }
                ],
            ),
        )
        saved_1 = await storage.get_result("rcj-1")
        assert saved_1 is not None
        await storage.populate_failure_history("rcj-1", saved_1["result"])

        await storage.save_result(
            "rcj-2",
            status="completed",
            result=_result_doc(
                "parent-rcj",
                2,
                child_job_analyses=[
                    {
                        "job_name": "mid-pipeline",
                        "build_number": 11,
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "leaf-child",
                                "build_number": 101,
                                "failures": [],
                            }
                        ],
                    }
                ],
            ),
        )
        mid = await storage.get_job_stats("mid-pipeline")
        assert (mid["total_builds_analyzed"], mid["builds_with_failures"]) == (2, 0)
        leaf = await storage.get_job_stats("leaf-child")
        assert (
            leaf["total_builds_analyzed"],
            leaf["builds_with_failures"],
            leaf["overall_failure_rate"],
        ) == (2, 1, 0.5)
        leaf_hist = await storage.get_test_history(
            "tests.leaf.test_one", job_name="leaf-child"
        )
        assert (
            leaf_hist["total_runs"],
            leaf_hist["failures"],
            leaf_hist["passes"],
        ) == (2, 1, 1)

    async def test_backfill_result_child_jobs_upgrade_unreadable_mixed_and_repair(
        self, setup_test_db
    ):
        # Empty-DB sweep must not disable future sweeps.
        await storage.backfill_results_denorm()

        def _child_doc(parent: str, child: str, bnum: int) -> dict[str, Any]:
            return _result_doc(
                parent,
                bnum,
                child_job_analyses=[
                    {"job_name": child, "build_number": bnum, "failures": []}
                ],
            )

        # Seed pre-upgrade, unreadable zstd, malformed JSON, and mixed-version rows.
        await storage.save_result(
            "mixed-run", status="running", result=_result_doc("parent-mixed", 1)
        )
        async with aiosqlite.connect(setup_test_db) as db:
            await _insert_build(
                db,
                "pre-upg-1",
                "parent-pre",
                result_payload=_child_doc("parent-pre", "pre-upg-child", 7),
            )
            await _insert_build(
                db, "bad-row", "parent-bad", result_payload=b"\x28\xb5\x2f\xfdgarbage"
            )
            await _insert_build(
                db, "malformed-1", "parent-m", result_payload="{broken json"
            )
            await _insert_build(
                db,
                "mixed-ins",
                "parent-mixed",
                result_payload=_child_doc("parent-mixed", "mixed-child", 2),
            )
            await db.execute(
                "UPDATE results SET status = 'completed', result_json = ? WHERE job_id = 'mixed-run'",
                (json.dumps(_child_doc("parent-mixed", "mixed-child", 1)),),
            )
            await db.commit()

        assert (await storage.get_job_stats("pre-upg-child"))[
            "total_builds_analyzed"
        ] == 0
        await storage.backfill_results_denorm()
        assert (await storage.get_job_stats("pre-upg-child"))[
            "total_builds_analyzed"
        ] == 1
        assert (await storage.get_job_stats("mixed-child"))[
            "total_builds_analyzed"
        ] == 2

        # Second sweep visits ONLY unreadable/malformed rows, not already-synced rows.
        seen: list[str] = []
        orig_extract = storage._extract_child_job_rows

        def _spy_extract(rows):
            seen.extend(r["job_id"] for r in rows)
            return orig_extract(rows)

        with patch.object(storage, "_extract_child_job_rows", _spy_extract):
            await storage.backfill_results_denorm()
        assert set(seen) == {"bad-row", "malformed-1"}

        # Repairing malformed JSON restores child history on next sweep.
        async with aiosqlite.connect(setup_test_db) as db:
            row = await (
                await db.execute(
                    "SELECT child_jobs_synced FROM results WHERE job_id = 'malformed-1'"
                )
            ).fetchone()
            assert row is not None and row[0] == 0
            await db.execute(
                "UPDATE results SET result_json = ? WHERE job_id = 'malformed-1'",
                (json.dumps(_child_doc("parent-m", "repaired-child", 1)),),
            )
            await db.commit()
        await storage.backfill_results_denorm()
        assert (await storage.get_job_stats("repaired-child"))[
            "total_builds_analyzed"
        ] == 1

    async def test_backfill_result_child_jobs_concurrent_edit_does_not_write_stale_child(
        self, setup_test_db
    ):
        async with aiosqlite.connect(setup_test_db) as db:
            await _insert_build(
                db,
                "race-1",
                "parent-race",
                result_payload=_result_doc(
                    "parent-race",
                    1,
                    child_job_analyses=[
                        {"job_name": "stale-child", "build_number": 1, "failures": []}
                    ],
                ),
            )
            await db.commit()

        orig_to_thread = storage.asyncio.to_thread
        raced = False

        async def _racy_to_thread(fn, *args, **kwargs):
            nonlocal raced
            res = await orig_to_thread(fn, *args, **kwargs)
            if fn is storage._extract_child_job_rows and not raced:
                raced = True
                await storage.save_result(
                    "race-1",
                    status="completed",
                    result=_result_doc(
                        "parent-race",
                        1,
                        child_job_analyses=[
                            {
                                "job_name": "live-child",
                                "build_number": 2,
                                "failures": [],
                            }
                        ],
                    ),
                )
            return res

        with patch.object(storage.asyncio, "to_thread", _racy_to_thread):
            await storage.backfill_results_denorm()

        assert raced
        assert (await storage.get_job_stats("live-child"))["total_builds_analyzed"] == 1
        assert (await storage.get_job_stats("stale-child"))[
            "total_builds_analyzed"
        ] == 0


class TestTestEntriesHistory:
    """Tests for test_entries pass/skip history, streak, superseding, and query plans (#714)."""

    @pytest.mark.parametrize(
        ("runs", "query_kwargs", "expected"),
        [
            # Passes-only zero failures (both scoped and unscoped verified via separate param below).
            (
                [
                    {
                        "job_id": f"po-{i}",
                        "job_name": "ocp-e2e",
                        "created_at": f"2026-04-0{i + 1} 10:00:00",
                        "entries": [{"test_name": "tests.pvc", "status": "passed"}],
                        "comments": [
                            {"test_name": "tests.pvc", "comment": "stable test"}
                        ]
                        if i == 0
                        else [],
                    }
                    for i in range(4)
                ],
                {"test_name": "tests.pvc", "job_name": "ocp-e2e"},
                {
                    "total_runs": 4,
                    "passes": 4,
                    "failures": 0,
                    "skipped": 0,
                    "failure_rate": 0.0,
                    "consecutive_failures": 0,
                    "first_seen": "2026-04-01 10:00:00",
                    "last_seen": "2026-04-04 10:00:00",
                    "note_sub": "recorded test runs",
                },
            ),
            # Mixed pass and fail without job_name.
            (
                [
                    {
                        "job_id": f"mx-{i}",
                        "job_name": "ocp-e2e",
                        "created_at": f"2026-04-0{i + 1} 08:00:00",
                        "entries": [
                            {
                                "test_name": "tests.tls",
                                "status": "failed" if i == 3 else "passed",
                            }
                        ],
                        "failures": [{"test_name": "tests.tls"}] if i == 3 else [],
                    }
                    for i in range(4)
                ],
                {"test_name": "tests.tls"},
                {
                    "total_runs": 4,
                    "passes": 3,
                    "failures": 1,
                    "skipped": 0,
                    "failure_rate": 0.25,
                    "consecutive_failures": 1,
                    "first_seen": "2026-04-01 08:00:00",
                    "last_seen": "2026-04-04 08:00:00",
                },
            ),
            # Unexecuted modern builds (other tests ran, target did not) do not inflate passes.
            (
                [
                    {
                        "job_id": f"sel-{i}",
                        "job_name": "job-a",
                        "created_at": f"2026-04-{i + 1:02d} 09:00:00",
                        "entries": [{"test_name": "tests.other", "status": "passed"}]
                        + (
                            [{"test_name": "tests.sel", "status": "passed"}]
                            if i < 3
                            else (
                                [{"test_name": "tests.sel", "status": "failed"}]
                                if i == 3
                                else []
                            )
                        ),
                        "failures": [{"test_name": "tests.sel"}] if i == 3 else [],
                    }
                    for i in range(10)
                ],
                {"test_name": "tests.sel", "job_name": "job-a"},
                {"total_runs": 4, "passes": 3, "failures": 1, "failure_rate": 0.25},
            ),
            # Skipped runs excluded from total_runs/failure_rate, tracked in skipped + note.
            (
                [
                    {
                        "job_id": f"sk-{i}",
                        "job_name": "skip-job",
                        "created_at": f"2026-04-0{i + 1} 10:00:00",
                        "entries": [{"test_name": "tests.sk", "status": st}],
                        "failures": [{"test_name": "tests.sk"}]
                        if st == "failed"
                        else [],
                    }
                    for i, st in enumerate(
                        ["passed", "passed", "failed", "skipped", "skipped"]
                    )
                ],
                {"test_name": "tests.sk", "job_name": "skip-job"},
                {
                    "total_runs": 3,
                    "passes": 2,
                    "failures": 1,
                    "skipped": 2,
                    "failure_rate": round(1 / 3, 4),
                    "note_sub": "2 skipped run(s)",
                },
            ),
            # Skip-only test has 0 total_runs, first/last_seen populated, note mentions skips.
            (
                [
                    {
                        "job_id": f"sko-{i}",
                        "job_name": "skip-job",
                        "created_at": f"2026-04-1{i} 10:00:00",
                        "entries": [{"test_name": "tests.sko", "status": "skipped"}],
                    }
                    for i in range(2)
                ],
                {"test_name": "tests.sko", "job_name": "skip-job"},
                {
                    "total_runs": 0,
                    "passes": 0,
                    "failures": 0,
                    "skipped": 2,
                    "failure_rate": 0.0,
                    "first_seen": "2026-04-10 10:00:00",
                    "last_seen": "2026-04-11 10:00:00",
                    "note_sub": "2 skipped run(s)",
                },
            ),
            # Child job passes & failures.
            (
                [
                    {
                        "job_id": f"cp-{i}",
                        "job_name": "parent-job",
                        "created_at": f"2026-04-0{i + 1} 10:00:00",
                        "entries": [
                            {
                                "test_name": "tests.cp",
                                "status": st,
                                "child_job_name": "child-a",
                                "child_build_number": 100 + i,
                            }
                        ],
                        "failures": [
                            {
                                "test_name": "tests.cp",
                                "child_job_name": "child-a",
                                "child_build_number": 100 + i,
                            }
                        ]
                        if st == "failed"
                        else [],
                    }
                    for i, st in enumerate(["passed", "passed", "failed"])
                ],
                {"test_name": "tests.cp", "job_name": "child-a"},
                {
                    "total_runs": 3,
                    "passes": 2,
                    "failures": 1,
                    "skipped": 0,
                    "failure_rate": round(1 / 3, 4),
                    "consecutive_failures": 1,
                },
            ),
            # exclude_job_id excludes test_entries.
            (
                [
                    {
                        "job_id": f"ex-{i}",
                        "job_name": "excl-job",
                        "entries": [{"test_name": "tests.ex", "status": "passed"}],
                    }
                    for i in range(3)
                ],
                {
                    "test_name": "tests.ex",
                    "job_name": "excl-job",
                    "exclude_job_id": "ex-0",
                },
                {"total_runs": 2, "passes": 2, "failures": 0},
            ),
            # Non-completed test_entries are ignored.
            (
                [
                    {
                        "job_id": f"st-{st}",
                        "job_name": "st-job",
                        "status": st,
                        "entries": [{"test_name": "tests.st", "status": "passed"}],
                    }
                    for st in ("completed", "running", "pending", "failed")
                ],
                {"test_name": "tests.st", "job_name": "st-job"},
                {"total_runs": 1, "passes": 1, "failures": 0},
            ),
            # Modern empty-report build (compile/infra failure with 0 test_entries) never counts as pass or resets streak.
            (
                [
                    {
                        "job_id": "emp-1",
                        "job_name": "emp-job",
                        "created_at": "2026-04-01 10:00:00",
                        "entries": [{"test_name": "tests.emp", "status": "failed"}],
                        "failures": [{"test_name": "tests.emp"}],
                    },
                    {
                        "job_id": "emp-2",
                        "job_name": "emp-job",
                        "created_at": "2026-04-02 10:00:00",
                        "entries": [{"test_name": "tests.emp", "status": "failed"}],
                        "failures": [{"test_name": "tests.emp"}],
                    },
                    {
                        "job_id": "emp-3",
                        "job_name": "emp-job",
                        "created_at": "2026-04-03 10:00:00",
                    },
                ],
                {"test_name": "tests.emp", "job_name": "emp-job"},
                {
                    "failures": 2,
                    "passes": 0,
                    "total_runs": 2,
                    "failure_rate": 1.0,
                    "consecutive_failures": 2,
                },
            ),
        ],
        ids=[
            "passes_only",
            "mixed_unscoped",
            "unexecuted_builds_ignored",
            "skipped_mixed",
            "skipped_only",
            "child_job_pass_and_fail",
            "exclude_job_id_test_entries",
            "non_completed_entries_ignored",
            "modern_empty_report_not_pass",
        ],
    )
    async def test_test_entries_history_scenarios(
        self, setup_test_db, runs, query_kwargs, expected
    ):
        await _seed_runs(setup_test_db, runs)
        res = await storage.get_test_history(**query_kwargs)
        for key, val in expected.items():
            if key == "note_sub":
                assert val in res["note"]
            else:
                assert res[key] == val, (key, res[key], val)

    async def test_consecutive_failures_streak_skip_pass_and_legacy_reset(
        self, setup_test_db
    ):
        t = "tests.streak"
        outcomes = ["failed", "failed", "passed", "failed", "failed"]
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": f"s-{i}",
                    "job_name": "streak-job",
                    "created_at": f"2026-04-0{i + 1} 12:00:00",
                    "entries": [{"test_name": t, "status": out}],
                    "failures": [{"test_name": t}] if out == "failed" else [],
                }
                for i, out in enumerate(outcomes)
            ],
        )
        res = await storage.get_test_history(t, job_name="streak-job")
        assert (
            res["failures"],
            res["passes"],
            res["total_runs"],
            res["consecutive_failures"],
        ) == (4, 1, 5, 2)

        # Skip neither breaks nor increments streak; pass resets to 0.
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "s-5",
                    "job_name": "streak-job",
                    "created_at": "2026-04-06 12:00:00",
                    "entries": [{"test_name": t, "status": "skipped"}],
                }
            ],
        )
        res_skip = await storage.get_test_history(t, job_name="streak-job")
        assert (res_skip["consecutive_failures"], res_skip["skipped"]) == (2, 1)

        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "s-6",
                    "job_name": "streak-job",
                    "created_at": "2026-04-07 12:00:00",
                    "entries": [{"test_name": t, "status": "passed"}],
                }
            ],
        )
        res_pass = await storage.get_test_history(t, job_name="streak-job")
        assert (res_pass["consecutive_failures"], res_pass["passes"]) == (0, 2)

        # Completed legacy build without failure interrupts consecutive_failures.
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "ls-1",
                    "job_name": "ls-job",
                    "created_at": "2026-03-01 10:00:00",
                    "failures": [{"test_name": "tests.ls"}],
                },
                {
                    "job_id": "ls-2",
                    "job_name": "ls-job",
                    "created_at": "2026-03-02 10:00:00",
                },
                {
                    "job_id": "ls-3",
                    "job_name": "ls-job",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [{"test_name": "tests.ls", "status": "failed"}],
                    "failures": [{"test_name": "tests.ls"}],
                },
            ],
        )
        ls_res = await storage.get_test_history("tests.ls", job_name="ls-job")
        assert (
            ls_res["failures"],
            ls_res["passes"],
            ls_res["total_runs"],
            ls_res["consecutive_failures"],
        ) == (2, 1, 3, 1)

    async def test_legacy_and_modern_mixed_scoped_unscoped_and_passes_only(
        self, setup_test_db
    ):
        # 1. Mixed legacy + modern: scoped computes exact rate; unscoped returns None passes/rate.
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "um-l1",
                    "job_name": "um-job",
                    "created_at": "2026-03-01 10:00:00",
                    "failures": [{"test_name": "tests.um"}],
                },
                {
                    "job_id": "um-l2",
                    "job_name": "um-job",
                    "created_at": "2026-03-02 10:00:00",
                },
                {
                    "job_id": "um-m0",
                    "job_name": "um-job",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [{"test_name": "tests.um", "status": "passed"}],
                },
                {
                    "job_id": "um-m1",
                    "job_name": "um-job",
                    "created_at": "2026-04-02 10:00:00",
                    "entries": [{"test_name": "tests.um", "status": "passed"}],
                },
            ],
        )
        unscoped = await storage.get_test_history("tests.um")
        assert (
            unscoped["failures"],
            unscoped["passes"],
            unscoped["failure_rate"],
            unscoped["total_runs"],
        ) == (1, None, None, 1)
        assert "without job_name" in unscoped["note"]

        scoped = await storage.get_test_history("tests.um", job_name="um-job")
        assert (
            scoped["failures"],
            scoped["passes"],
            scoped["total_runs"],
            scoped["failure_rate"],
        ) == (1, 3, 4, 0.25)
        assert "legacy builds" in scoped["note"]

        # 2. Passes-only preserves legacy completed builds when job_name is scoped.
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "lp-0",
                    "job_name": "lp-job",
                    "created_at": "2026-03-01 10:00:00",
                },
                {
                    "job_id": "lp-1",
                    "job_name": "lp-job",
                    "created_at": "2026-03-02 10:00:00",
                },
                {
                    "job_id": "mp-0",
                    "job_name": "lp-job",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [{"test_name": "tests.lp", "status": "passed"}],
                },
                {
                    "job_id": "mp-1",
                    "job_name": "lp-job",
                    "created_at": "2026-04-02 10:00:00",
                    "entries": [{"test_name": "tests.lp", "status": "passed"}],
                },
            ],
        )
        lp = await storage.get_test_history("tests.lp", job_name="lp-job")
        assert (lp["failures"], lp["passes"], lp["total_runs"], lp["failure_rate"]) == (
            0,
            4,
            4,
            0.0,
        )
        assert "legacy builds" in lp["note"]

    async def test_same_build_precedence_single_clock_and_non_completed_fh_exclusion(
        self, setup_test_db
    ):
        # 1. Same build fail + pass across two children: fail wins for parent, pass wins for child-pass.
        await _seed_runs(
            setup_test_db,
            [
                {
                    "job_id": "dual-1",
                    "job_name": "parent-job",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [
                        {
                            "test_name": "tests.dual",
                            "status": "failed",
                            "child_job_name": "child-fail",
                            "child_build_number": 1,
                        },
                        {
                            "test_name": "tests.dual",
                            "status": "passed",
                            "child_job_name": "child-pass",
                            "child_build_number": 2,
                        },
                    ],
                    "failures": [
                        {
                            "test_name": "tests.dual",
                            "child_job_name": "child-fail",
                            "child_build_number": 1,
                        }
                    ],
                },
                # 2. Overlapping analyses: older failing build finishing later (analyzed_at 10:05) must not outrank newer pass (created_at 10:02).
                {
                    "job_id": "clk-a",
                    "job_name": "clock-job",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [{"test_name": "tests.clk", "status": "failed"}],
                    "failures": [
                        {"test_name": "tests.clk", "analyzed_at": "2026-04-01 10:05:00"}
                    ],
                },
                {
                    "job_id": "clk-b",
                    "job_name": "clock-job",
                    "created_at": "2026-04-01 10:02:00",
                    "entries": [{"test_name": "tests.clk", "status": "passed"}],
                },
                # 3. Non-completed failure_history rows must not inflate metrics or classifications.
                {
                    "job_id": "fh-done",
                    "job_name": "fh-job",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [{"test_name": "tests.fh", "status": "failed"}],
                    "failures": [
                        {"test_name": "tests.fh", "classification": "PRODUCT BUG"}
                    ],
                },
            ]
            + [
                {
                    "job_id": f"fh-{st}",
                    "job_name": "fh-job",
                    "status": st,
                    "created_at": f"2026-04-0{idx} 10:00:00",
                    "failures": [
                        {"test_name": "tests.fh", "classification": "INFRASTRUCTURE"}
                    ],
                }
                for idx, st in enumerate(("running", "failed", "pending"), start=2)
            ],
        )
        p_res = await storage.get_test_history("tests.dual", job_name="parent-job")
        assert (
            p_res["failures"],
            p_res["passes"],
            p_res["total_runs"],
            p_res["consecutive_failures"],
        ) == (1, 0, 1, 1)
        cp_res = await storage.get_test_history("tests.dual", job_name="child-pass")
        assert (
            cp_res["failures"],
            cp_res["passes"],
            cp_res["total_runs"],
            cp_res["consecutive_failures"],
        ) == (0, 1, 1, 0)

        clk = await storage.get_test_history("tests.clk", job_name="clock-job")
        assert (
            clk["failures"],
            clk["passes"],
            clk["consecutive_failures"],
            clk["first_seen"],
            clk["last_seen"],
        ) == (1, 1, 0, "2026-04-01 10:00:00", "2026-04-01 10:02:00")

        fh = await storage.get_test_history("tests.fh", job_name="fh-job")
        assert (
            fh["failures"],
            fh["total_runs"],
            fh["classifications"],
            fh["last_classification"],
        ) == (1, 1, {"PRODUCT BUG": 1}, "PRODUCT BUG")
        assert [r["job_id"] for r in fh["recent_runs"]] == ["fh-done"]

    async def test_test_entries_supersedes_stale_fh_with_child_build_scoping(
        self, setup_test_db
    ):
        """Current test_entries supersedes stale failure_history on same build+child, never across child builds/jobs."""
        await _seed_runs(
            setup_test_db,
            [
                # 1. Build 2 test_entries='passed' supersedes stale failure_history on same build.
                {
                    "job_id": "stale-1",
                    "job_name": "stale-job",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [{"test_name": "tests.stale", "status": "failed"}],
                    "failures": [
                        {"test_name": "tests.stale", "classification": "PRODUCT BUG"}
                    ],
                },
                {
                    "job_id": "stale-2",
                    "job_name": "stale-job",
                    "created_at": "2026-04-02 10:00:00",
                    "entries": [{"test_name": "tests.stale", "status": "passed"}],
                    "failures": [
                        {"test_name": "tests.stale", "classification": "CODE ISSUE"}
                    ],
                },
                # 2. Pass in child build #11 must NOT hide failure_history failure in child build #10.
                {
                    "job_id": "cb-1",
                    "job_name": "parent-cb",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [
                        {
                            "test_name": "tests.cb",
                            "status": "passed",
                            "child_job_name": "child-a",
                            "child_build_number": 11,
                        }
                    ],
                    "failures": [
                        {
                            "test_name": "tests.cb",
                            "child_job_name": "child-a",
                            "child_build_number": 10,
                            "classification": "PRODUCT BUG",
                        }
                    ],
                },
                # 3. Pass in child-pass must NOT mask failure_history-only failure in child-fail.
                {
                    "job_id": "oc-1",
                    "job_name": "parent-oc",
                    "created_at": "2026-04-01 10:00:00",
                    "entries": [
                        {
                            "test_name": "tests.oc",
                            "status": "passed",
                            "child_job_name": "child-pass",
                            "child_build_number": 20,
                        }
                    ],
                    "failures": [
                        {
                            "test_name": "tests.oc",
                            "child_job_name": "child-fail",
                            "child_build_number": 10,
                            "classification": "INFRASTRUCTURE",
                        }
                    ],
                },
            ],
        )

        stale = await storage.get_test_history("tests.stale", job_name="stale-job")
        assert (
            stale["failures"],
            stale["passes"],
            stale["total_runs"],
            stale["consecutive_failures"],
        ) == (1, 1, 2, 0)
        assert stale["classifications"] == {"PRODUCT BUG": 1}
        assert [r["job_id"] for r in stale["recent_runs"]] == ["stale-1"]

        cb = await storage.get_test_history("tests.cb", job_name="child-a")
        assert (
            cb["failures"],
            cb["passes"],
            cb["total_runs"],
            cb["consecutive_failures"],
        ) == (1, 0, 1, 1)
        assert [r["child_build_number"] for r in cb["recent_runs"]] == [10]

        oc_parent = await storage.get_test_history("tests.oc", job_name="parent-oc")
        assert (
            oc_parent["failures"],
            oc_parent["passes"],
            oc_parent["classifications"],
        ) == (1, 0, {"INFRASTRUCTURE": 1})
        assert [r["child_job_name"] for r in oc_parent["recent_runs"]] == ["child-fail"]
        oc_pass = await storage.get_test_history("tests.oc", job_name="child-pass")
        assert (
            oc_pass["failures"],
            oc_pass["passes"],
            oc_pass["consecutive_failures"],
        ) == (0, 1, 0)

    async def test_test_entries_name_index_used_in_query_plan(self, setup_test_db):
        async with aiosqlite.connect(setup_test_db) as db:
            indexes = {
                r[0]
                for r in await (
                    await db.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                ).fetchall()
            }
            assert {
                "idx_test_entries_name_job_status",
                "idx_test_entries_failed_name",
            } <= indexes
            await db.executemany(
                "INSERT INTO results (job_id, build_url, status, result_json, job_name) VALUES (?, '', 'completed', ?, ?)",
                [
                    (
                        f"idx-plan-{b}",
                        json.dumps({"job_name": f"job-{b % 5}", "failures": []}),
                        f"job-{b % 5}",
                    )
                    for b in range(100)
                ],
            )
            await db.executemany(
                "INSERT INTO test_entries (job_id, child_job_name, child_build_number, test_name, duration, status) VALUES (?, ?, ?, ?, 1.0, ?)",
                [
                    (
                        f"idx-plan-{b}",
                        f"child-{b % 5}",
                        b + 1,
                        f"tests.suite.test_{t}",
                        "failed" if (b + t) % 25 == 0 else "passed",
                    )
                    for b in range(100)
                    for t in range(100)
                ],
            )
            await db.execute("ANALYZE")
            await db.commit()

        def _assert_plans(plans: list[tuple[str, list[str]]], label: str) -> None:
            te_plans = [
                p
                for sql, p in plans
                if "FROM test_entries te" in sql and "has_failed" in sql
            ]
            assert te_plans, f"[{label}] Expected te_builds plans: {plans}"
            for plan in te_plans:
                assert any(
                    "idx_test_entries_name_job_status" in step for step in plan
                ), (label, plan)
                assert not any(
                    step in ("SCAN te", "SCAN test_entries", "SCAN r")
                    or step.startswith(("SCAN te ", "SCAN test_entries ", "SCAN r "))
                    for step in plan
                ), (label, plan)
            typeahead = [
                p
                for sql, p in plans
                if "FROM test_entries" in sql and "failure_count" in sql
            ]
            assert typeahead and any(
                "idx_test_entries_failed_name" in step for step in typeahead[0]
            ), (label, typeahead)

        with _record_query_plans(setup_test_db) as plans_10k:
            await storage.get_test_history("tests.suite.test_1")
            await storage.get_test_history("tests.suite.test_1", job_name="child-1")
            await storage.list_failed_test_names("suite", limit=10)
        _assert_plans(plans_10k, "10k-rows")

        # Verify base failure_history lookup indexes exist alongside test_entries indexes.
        async with aiosqlite.connect(setup_test_db) as db:
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
            existing_indexes = {row[0] for row in await cursor.fetchall()}
            assert {
                "idx_fh_test_name",
                "idx_fh_error_signature",
                "idx_fh_job_name",
                "idx_fh_analyzed_at",
                "idx_fh_job_test",
            } <= existing_indexes
            await db.execute("DELETE FROM sqlite_stat1 WHERE tbl = 'test_entries'")
            await db.executemany(
                "INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES (?, ?, ?)",
                [
                    (
                        "test_entries",
                        "idx_test_entries_name_job_status",
                        "1300000 1000 1 1 1",
                    ),
                    (
                        "test_entries",
                        "idx_test_entries_job_status",
                        "1300000 200 100 100 100",
                    ),
                    ("test_entries", "idx_test_entries_failed_name", "50000 50"),
                    ("test_entries", "idx_test_entries_child_job", "1300000 50000 500"),
                ],
            )
            await db.commit()

        with _record_query_plans(setup_test_db) as plans_1m:
            await storage.get_test_history("tests.suite.test_1")
            await storage.get_test_history("tests.suite.test_1", job_name="child-1")
            await storage.list_failed_test_names("suite", limit=10)
        _assert_plans(plans_1m, "1.3M-stat1")


class TestClassifySourceSpoofing:
    """Regression tests for POST /history/classify source='ai' spoofing (#618)."""

    @pytest.fixture
    def classify_client(self, temp_db_path: Path):
        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch.dict(
                os.environ,
                {
                    "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
                    "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
                    "SECURE_COOKIES": "false",
                    "DB_PATH": str(temp_db_path),
                    "REQUIRE_APPROVAL": "false",
                },
            ),
        ):
            clear_settings_cache()
            asyncio.run(storage.init_db())
            with TestClient(main_mod.app) as client:
                yield client
            clear_settings_cache()

    @staticmethod
    async def _fetch_classification_and_audits(
        db_path: Path, classification_id: int, job_id: str
    ) -> tuple[dict, list[dict]]:
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            row = await (
                await db.execute(
                    "SELECT id, test_name, pattern, created_by, visible FROM test_classifications WHERE id = ?",
                    (classification_id,),
                )
            ).fetchone()
            assert row is not None
            audits = [
                dict(r)
                for r in await (
                    await db.execute(
                        "SELECT actor, action, outcome, target_id, details FROM audit_events"
                        " WHERE action = 'classification.override' AND target_id = ? ORDER BY id",
                        (job_id,),
                    )
                ).fetchall()
            ]
        return dict(row), audits

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["reviewer", "operator", "admin"])
    async def test_human_roles_cannot_spoof_ai_source(
        self, classify_client, temp_db_path: Path, role: str
    ):
        """Human reviewer/operator/admin sending source='ai' is attributed to self, visible=1, and audited."""
        username = f"human_{role}"
        _, api_key = await storage.create_user(username, role=role)
        login_resp = classify_client.post(
            "/api/auth/login", json={"username": username, "api_key": api_key}
        )
        assert login_resp.status_code == 200
        job_id = f"job-spoof-{role}"

        resp = classify_client.post(
            "/history/classify",
            cookies=dict(login_resp.cookies),
            json={
                "test_name": "test_spoofed_ai",
                "classification": "FLAKY",
                "reason": "attempting spoof",
                "job_id": job_id,
                "source": "ai",
            },
        )
        assert resp.status_code == 201, resp.text
        row, audits = await self._fetch_classification_and_audits(
            temp_db_path, resp.json()["id"], job_id
        )
        assert (
            row["created_by"] == username
            and row["created_by"] != storage.AI_SYSTEM_USERNAME
        )
        assert row["visible"] == 1
        assert (
            len(audits) == 1
            and audits[0]["actor"] == username
            and audits[0]["outcome"] == "success"
        )

    @pytest.mark.asyncio
    async def test_bootstrap_admin_and_api_key_cannot_spoof_ai_source(
        self, classify_client, temp_db_path: Path
    ):
        """Bootstrap admin key and user API key sending source='ai' use human attribution and audit."""
        _, reviewer_key = await storage.create_user("api_alice", role="reviewer")
        cases = [
            (
                "Bearer test-admin-key-16chars",
                "admin",
                "job-spoof-bootstrap-admin",
            ),  # pragma: allowlist secret
            (f"Bearer {reviewer_key}", "api_alice", "job-spoof-api-key"),
        ]
        for auth_value, expected_actor, job_id in cases:
            resp = classify_client.post(
                "/history/classify",
                headers={"Authorization": auth_value},
                json={
                    "test_name": "test_spoofed_key",
                    "classification": "FLAKY",
                    "job_id": job_id,
                    "source": "ai",
                },
            )
            assert resp.status_code == 201, resp.text
            row, audits = await self._fetch_classification_and_audits(
                temp_db_path, resp.json()["id"], job_id
            )
            assert row["created_by"] == expected_actor and row["visible"] == 1
            assert len(audits) == 1 and audits[0]["actor"] == expected_actor

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_admin", [False, True])
    async def test_chat_minted_session_cannot_spoof_ai_source(
        self, classify_client, temp_db_path: Path, is_admin: bool
    ):
        """Chat-minted sessions (is_ai_session=False) cannot forge rootcoz-ai attribution."""
        username = "chat_admin" if is_admin else "chat_reviewer"
        role = "admin" if is_admin else "reviewer"
        await storage.create_user(username, role=role)
        chat_auth_header = await main_mod._create_ai_auth_header(
            username, is_admin=is_admin
        )
        assert chat_auth_header.startswith("Bearer ")
        job_id = f"job-chat-spoof-{role}"

        resp = classify_client.post(
            "/history/classify",
            headers={"Authorization": chat_auth_header},
            json={
                "test_name": "test_chat_spoof",
                "classification": "FLAKY",
                "job_id": job_id,
                "source": "ai",
            },
        )
        assert resp.status_code == 201, resp.text
        row, audits = await self._fetch_classification_and_audits(
            temp_db_path, resp.json()["id"], job_id
        )
        assert (
            row["created_by"] == username
            and row["created_by"] != storage.AI_SYSTEM_USERNAME
        )
        assert row["visible"] == 1
        assert len(audits) == 1 and audits[0]["actor"] == username

    @pytest.mark.asyncio
    async def test_analysis_ai_session_legitimate_and_human_source_paths(
        self, classify_client, temp_db_path: Path
    ):
        """Server-minted analysis session (is_ai_session=True) respects source='ai' vs source=''."""
        await storage.create_user("op_user", role="operator")
        ai_auth_header = await main_mod._create_ai_auth_header(
            "op_user", is_ai_session=True
        )
        assert ai_auth_header.startswith("Bearer ")

        # 1. With source="ai": attributed to rootcoz-ai, hidden until revealed, no override audit.
        ai_job_id = "job-legit-ai"
        resp_ai = classify_client.post(
            "/history/classify",
            headers={"Authorization": ai_auth_header},
            json={
                "test_name": "test_legit_ai",
                "classification": "FLAKY",
                "reason": "Intermittent",
                "job_id": ai_job_id,
                "source": "ai",
            },
        )
        assert resp_ai.status_code == 201, resp_ai.text
        row_ai, audits_ai = await self._fetch_classification_and_audits(
            temp_db_path, resp_ai.json()["id"], ai_job_id
        )
        assert (
            row_ai["created_by"] == storage.AI_SYSTEM_USERNAME
            and row_ai["visible"] == 0
            and audits_ai == []
        )
        assert (
            await storage.get_history_classification(ai_job_id, "test_legit_ai") == ""
        )

        await storage.make_classifications_visible(ai_job_id)
        assert (
            await storage.get_history_classification(ai_job_id, "test_legit_ai")
            == "FLAKY"
        )

        # 2. Same AI-scoped session with source="": uses human attribution, visible=1, audited.
        human_job_id = "job-ai-session-empty-source"
        resp_human = classify_client.post(
            "/history/classify",
            headers={"Authorization": ai_auth_header},
            json={
                "test_name": "test_empty_source",
                "classification": "REGRESSION",
                "job_id": human_job_id,
                "source": "",
            },
        )
        assert resp_human.status_code == 201, resp_human.text
        row_human, audits_human = await self._fetch_classification_and_audits(
            temp_db_path, resp_human.json()["id"], human_job_id
        )
        assert row_human["created_by"] == "op_user" and row_human["visible"] == 1
        assert len(audits_human) == 1 and audits_human[0]["actor"] == "op_user"
