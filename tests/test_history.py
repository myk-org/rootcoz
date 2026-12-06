"""Tests for failure history storage and query functions."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from rootcoz import storage


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    """Set up a test database with the path patched."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


class TestFailureHistoryTable:
    async def test_failure_history_table_exists(self, setup_test_db, temp_db_path):
        import aiosqlite

        async with aiosqlite.connect(temp_db_path) as db:
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='failure_history'"
            )
            row = await cursor.fetchone()
            assert row is not None, "failure_history table should exist"

    async def test_failure_history_indexes_exist(self, setup_test_db, temp_db_path):
        import aiosqlite

        expected_indexes = [
            "idx_fh_test_name",
            "idx_fh_error_signature",
            "idx_fh_job_name",
            "idx_fh_analyzed_at",
            "idx_fh_job_test",
        ]
        async with aiosqlite.connect(temp_db_path) as db:
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
            rows = await cursor.fetchall()
            existing = {row[0] for row in rows}
            for idx_name in expected_indexes:
                assert idx_name in existing, f"Index {idx_name} should exist"


class TestPopulateFailureHistory:
    async def test_populate_from_top_level_failures(self, setup_test_db):
        """Test populating from a result with top-level failures."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            result_data = {
                "job_name": "ocp-4.16-e2e",
                "build_number": 247,
                "failures": [
                    {
                        "test_name": "tests.network.TestDNS.test_lookup",
                        "error": "DNS resolution failed",
                        "error_signature": "sig-abc123",
                        "analysis": {
                            "classification": "PRODUCT BUG",
                            "details": "DNS service is down",
                        },
                    },
                    {
                        "test_name": "tests.storage.TestPV.test_create",
                        "error": "PV creation timeout",
                        "error_signature": "sig-def456",
                        "analysis": {
                            "classification": "CODE ISSUE",
                            "details": "Test timeout too short",
                        },
                    },
                ],
                "child_job_analyses": [],
            }
            await storage.populate_failure_history("job-1", result_data)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("job-1",),
                )
                count = (await cursor.fetchone())[0]
                assert count == 2

                db.row_factory = aiosqlite.Row
                cursor = await db.execute(
                    "SELECT * FROM failure_history WHERE job_id = ? ORDER BY test_name",
                    ("job-1",),
                )
                rows = await cursor.fetchall()
                row0 = dict(rows[0])
                assert row0["test_name"] == "tests.network.TestDNS.test_lookup"
                assert row0["job_name"] == "ocp-4.16-e2e"
                assert row0["build_number"] == 247
                assert row0["error_signature"] == "sig-abc123"
                assert row0["classification"] == "PRODUCT BUG"
                assert row0["child_job_name"] == ""
                assert row0["child_build_number"] == 0

    async def test_populate_stores_prow_build_id(self, setup_test_db):
        """Prow snowflake build IDs must be stored in failure_history.build_id."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            prow_build_id = "2072319655766134784"
            result_data = {
                "job_name": "periodic-ci-e2e-aws",
                "build_number": 0,
                "build_id": prow_build_id,
                "failures": [
                    {
                        "test_name": "tests.TestA.test_one",
                        "error": "failed",
                        "error_signature": "sig-prow",
                        "analysis": {"classification": "CODE ISSUE"},
                    },
                ],
                "child_job_analyses": [],
            }
            await storage.populate_failure_history("job-prow", result_data)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute(
                    "SELECT build_id, build_number FROM failure_history WHERE job_id = ?",
                    ("job-prow",),
                )
                row = dict(await cursor.fetchone())
                assert row["build_id"] == prow_build_id
                assert row["build_number"] == 0

    async def test_populate_avoids_sqlite_int_overflow(self, setup_test_db):
        """Large Prow build_number strings must not overflow failure_history INTEGER."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            prow_build_id = "9223372036854775808"
            result_data = {
                "job_name": "periodic-ci-e2e-aws",
                "build_number": prow_build_id,
                "build_id": prow_build_id,
                "failures": [
                    {
                        "test_name": "tests.TestA.test_one",
                        "error": "failed",
                        "error_signature": "sig-overflow",
                        "analysis": {"classification": "CODE ISSUE"},
                    },
                ],
                "child_job_analyses": [],
            }
            await storage.populate_failure_history("job-overflow", result_data)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute(
                    "SELECT build_id, build_number FROM failure_history WHERE job_id = ?",
                    ("job-overflow",),
                )
                row = dict(await cursor.fetchone())
                assert row["build_id"] == prow_build_id
                assert row["build_number"] == 0

    async def test_populate_rejects_bool_build_number(self, setup_test_db):
        """JSON bool build_number must not coerce to 1 or stamp build_id."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            result_data = {
                "job_name": "periodic-ci-e2e-aws",
                "build_number": True,
                "failures": [
                    {
                        "test_name": "tests.TestA.test_one",
                        "error": "failed",
                        "error_signature": "sig-bool",
                        "analysis": {"classification": "CODE ISSUE"},
                    },
                ],
                "child_job_analyses": [],
            }
            await storage.populate_failure_history("job-bool", result_data)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute(
                    "SELECT build_id, build_number FROM failure_history WHERE job_id = ?",
                    ("job-bool",),
                )
                row = dict(await cursor.fetchone())
                assert row["build_number"] == 0
                assert row["build_id"] == ""

    async def test_populate_from_child_job_analyses(self, setup_test_db):
        """Test populating from a result with child job failures."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            result_data = {
                "job_name": "pipeline-main",
                "build_number": 100,
                "failures": [],
                "child_job_analyses": [
                    {
                        "job_name": "child-e2e",
                        "build_number": 50,
                        "failures": [
                            {
                                "test_name": "tests.TestA.test_one",
                                "error": "Assertion failed",
                                "error_signature": "sig-child1",
                                "analysis": {
                                    "classification": "CODE ISSUE",
                                    "details": "...",
                                },
                            },
                        ],
                        "failed_children": [],
                    },
                ],
            }
            await storage.populate_failure_history("job-2", result_data)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute(
                    "SELECT * FROM failure_history WHERE job_id = ?",
                    ("job-2",),
                )
                rows = await cursor.fetchall()
                assert len(rows) == 1
                row = dict(rows[0])
                assert row["test_name"] == "tests.TestA.test_one"
                assert row["child_job_name"] == "child-e2e"
                assert row["child_build_number"] == 50
                assert row["job_name"] == "pipeline-main"

    async def test_populate_from_nested_failed_children(self, setup_test_db):
        """Test populating from deeply nested child job failures."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            result_data = {
                "job_name": "pipeline-main",
                "build_number": 200,
                "failures": [],
                "child_job_analyses": [
                    {
                        "job_name": "mid-pipeline",
                        "build_number": 10,
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "leaf-job",
                                "build_number": 5,
                                "failures": [
                                    {
                                        "test_name": "tests.Deep.test_nested",
                                        "error": "deep error",
                                        "error_signature": "sig-deep",
                                        "analysis": {
                                            "classification": "PRODUCT BUG",
                                            "details": "...",
                                        },
                                    },
                                ],
                                "failed_children": [],
                            },
                        ],
                    },
                ],
            }
            await storage.populate_failure_history("job-3", result_data)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("job-3",),
                )
                count = (await cursor.fetchone())[0]
                assert count == 1

    async def test_populate_idempotent(self, setup_test_db):
        """Calling populate twice should not create duplicate rows."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            result_data = {
                "job_name": "ocp-4.16-e2e",
                "build_number": 247,
                "failures": [
                    {
                        "test_name": "tests.TestA.test_one",
                        "error": "err",
                        "error_signature": "sig-1",
                        "analysis": {"classification": "CODE ISSUE", "details": "..."},
                    },
                ],
                "child_job_analyses": [],
            }
            await storage.populate_failure_history("job-idem", result_data)
            await storage.populate_failure_history("job-idem", result_data)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("job-idem",),
                )
                count = (await cursor.fetchone())[0]
                assert count == 1

    async def test_populate_empty_failures(self, setup_test_db):
        """Passing a result with no failures should leave no rows for the job."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            result_data = {
                "job_name": "ocp-4.16-e2e",
                "build_number": 1,
                "failures": [],
                "child_job_analyses": [],
            }
            await storage.populate_failure_history("job-empty", result_data)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("job-empty",),
                )
                count = (await cursor.fetchone())[0]
                assert count == 0

    async def test_populate_empty_failures_clears_stale_rows(self, setup_test_db):
        """Re-analysis with empty failures deletes previously stored failure_history rows."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            failing = {
                "job_name": "ocp-4.16-e2e",
                "build_number": 248,
                "failures": [
                    {
                        "test_name": "tests.TestA.test_stale",
                        "error": "boom",
                        "error_signature": "sig-stale",
                        "analysis": {"classification": "CODE ISSUE", "details": "..."},
                    },
                ],
                "child_job_analyses": [],
            }
            await storage.populate_failure_history("job-reanalyzed", failing)
            await storage.populate_failure_history("job-other", failing)

            # Re-analysis resolves all failures: stale rows for job-reanalyzed must be removed,
            # while unrelated jobs remain intact.
            resolved = {
                "job_name": "ocp-4.16-e2e",
                "build_number": 248,
                "failures": [],
                "child_job_analyses": [],
            }
            await storage.populate_failure_history("job-reanalyzed", resolved)

            import aiosqlite

            async with aiosqlite.connect(setup_test_db) as db:
                cur = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("job-reanalyzed",),
                )
                assert (await cur.fetchone())[0] == 0
                cur = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("job-other",),
                )
                assert (await cur.fetchone())[0] == 1


class TestBackfillFailureHistory:
    async def test_backfill_populates_from_existing_results(self, setup_test_db):
        """Backfill should populate from existing completed results when table is empty."""
        import aiosqlite

        with patch.object(storage, "DB_PATH", setup_test_db):
            # Insert a completed result directly into the results table
            result_data = {
                "job_name": "ocp-4.16-e2e",
                "build_number": 100,
                "failures": [
                    {
                        "test_name": "tests.TestA.test_one",
                        "error": "some error",
                        "error_signature": "sig-backfill",
                        "analysis": {
                            "classification": "PRODUCT BUG",
                            "details": "...",
                        },
                    },
                ],
                "child_job_analyses": [],
            }
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json) VALUES (?, ?, ?, ?)",
                    (
                        "backfill-1",
                        "https://jenkins.example.com/job/test/100/",
                        "completed",
                        json.dumps(result_data),
                    ),
                )
                await db.commit()

            # Run backfill
            await storage.backfill_failure_history()

            async with aiosqlite.connect(setup_test_db) as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("backfill-1",),
                )
                count = (await cursor.fetchone())[0]
                assert count == 1

    async def test_backfill_processes_missing_results_when_table_not_empty(
        self, setup_test_db
    ):
        """Backfill should still process missing results even when failure_history has data."""
        import aiosqlite

        with patch.object(storage, "DB_PATH", setup_test_db):
            # Insert existing failure_history row (table is non-empty)
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    "INSERT INTO failure_history (job_id, job_name, build_number, test_name) VALUES (?, ?, ?, ?)",
                    ("existing-1", "some-job", 1, "test_existing"),
                )
                # Insert a completed result whose job_id is already in failure_history
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json) VALUES (?, ?, ?, ?)",
                    (
                        "existing-1",
                        "https://jenkins.example.com/job/test/100/",
                        "completed",
                        json.dumps(
                            {
                                "job_name": "some-job",
                                "build_number": 1,
                                "failures": [
                                    {
                                        "test_name": "test_existing",
                                        "error": "e",
                                        "error_signature": "s",
                                        "analysis": {
                                            "classification": "CODE ISSUE",
                                            "details": "d",
                                        },
                                    }
                                ],
                                "child_job_analyses": [],
                            }
                        ),
                    ),
                )
                await db.commit()

            # Insert a NEW completed result not yet in failure_history
            result_data = {
                "job_name": "ocp-4.16-e2e",
                "build_number": 200,
                "failures": [
                    {
                        "test_name": "tests.TestB.test_two",
                        "error": "err",
                        "error_signature": "sig-skip",
                        "analysis": {
                            "classification": "CODE ISSUE",
                            "details": "...",
                        },
                    },
                ],
                "child_job_analyses": [],
            }
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json) VALUES (?, ?, ?, ?)",
                    (
                        "backfill-2",
                        "https://jenkins.example.com/job/test/200/",
                        "completed",
                        json.dumps(result_data),
                    ),
                )
                await db.commit()

            await storage.backfill_failure_history()

            # The missing result (backfill-2) SHOULD have been backfilled
            # even though the table already had data — the backfill is resumable
            async with aiosqlite.connect(setup_test_db) as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("backfill-2",),
                )
                count = (await cursor.fetchone())[0]
                assert count == 1

            # The already-present result (existing-1) should NOT be duplicated
            async with aiosqlite.connect(setup_test_db) as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM failure_history WHERE job_id = ?",
                    ("existing-1",),
                )
                count = (await cursor.fetchone())[0]
                assert count == 1

    async def test_backfill_skips_non_completed_results(self, setup_test_db):
        """Backfill should only process completed results."""
        import aiosqlite

        with patch.object(storage, "DB_PATH", setup_test_db):
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json) VALUES (?, ?, ?, ?)",
                    (
                        "pending-1",
                        "https://jenkins.example.com/job/test/1/",
                        "pending",
                        None,
                    ),
                )
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json) VALUES (?, ?, ?, ?)",
                    (
                        "failed-1",
                        "https://jenkins.example.com/job/test/2/",
                        "failed",
                        json.dumps({"error": "boom"}),
                    ),
                )
                await db.commit()

            await storage.backfill_failure_history()

            async with aiosqlite.connect(setup_test_db) as db:
                cursor = await db.execute("SELECT COUNT(*) FROM failure_history")
                count = (await cursor.fetchone())[0]
                assert count == 0


class TestGetTestHistory:
    async def _seed_failures(self, db_path):
        """Helper to seed failure_history with test data."""
        import aiosqlite

        async with aiosqlite.connect(db_path) as db:
            # Insert results rows for pass inference
            for i in range(5):
                await db.execute(
                    "INSERT INTO results"
                    " (job_id, build_url, status, result_json, job_name)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        f"job-{i}",
                        "https://jenkins.example.com/job/test/1/",
                        "completed",
                        json.dumps(
                            {
                                "job_name": "ocp-4.16-e2e",
                                "build_number": i + 1,
                                "failures": [],
                                "child_job_analyses": [],
                            }
                        ),
                        "ocp-4.16-e2e",
                    ),
                )

            # Insert failure_history rows: test_lookup failed in jobs 0,1,2 (passed in 3,4)
            for i in range(3):
                await db.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature,
                        classification, analyzed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"job-{i}",
                        "ocp-4.16-e2e",
                        i + 1,
                        "tests.network.TestDNS.test_lookup",
                        "DNS resolution failed",
                        "sig-dns",
                        "PRODUCT BUG",
                        f"2026-03-{15 + i:02d} 10:00:00",
                    ),
                )

            # Insert a comment for the test
            await db.execute(
                "INSERT INTO comments"
                " (job_id, test_name, comment, error_signature, username, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "job-0",
                    "tests.network.TestDNS.test_lookup",
                    "Opened bug: OCPBUGS-12345",
                    "sig-dns",
                    "motti",
                    "2026-03-15 09:00:00",
                ),
            )
            await db.commit()

    async def test_get_test_history_basic(self, setup_test_db):
        with patch.object(storage, "DB_PATH", setup_test_db):
            await self._seed_failures(setup_test_db)
            result = await storage.get_test_history("tests.network.TestDNS.test_lookup")

            assert result["test_name"] == "tests.network.TestDNS.test_lookup"
            assert result["failures"] == 3
            assert result["last_classification"] == "PRODUCT BUG"
            assert result["classifications"]["PRODUCT BUG"] == 3
            assert len(result["recent_runs"]) == 3
            assert result["comments"][0]["comment"] == "Opened bug: OCPBUGS-12345"

    async def test_get_test_history_with_job_name_filter(self, setup_test_db):
        import aiosqlite

        with patch.object(storage, "DB_PATH", setup_test_db):
            await self._seed_failures(setup_test_db)
            # Add a failure and a completed result for a different job
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name, error_signature, classification)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        "job-other",
                        "other-job",
                        1,
                        "tests.network.TestDNS.test_lookup",
                        "sig-dns",
                        "CODE ISSUE",
                    ),
                )
                await db.execute(
                    "INSERT INTO results"
                    " (job_id, status, result_json, job_name)"
                    " VALUES (?, 'completed', ?, ?)",
                    (
                        "job-other-res",
                        json.dumps({"job_name": "other-job", "failures": []}),
                        "other-job",
                    ),
                )
                await db.commit()

            result = await storage.get_test_history(
                "tests.network.TestDNS.test_lookup", job_name="ocp-4.16-e2e"
            )
            assert result["failures"] == 3  # Only from ocp-4.16-e2e
            # Denominator counts only the filtered job's completed results.
            assert result["total_runs"] == 5
            assert result["passes"] == 2

    async def test_get_test_history_nonexistent(self, setup_test_db):
        with patch.object(storage, "DB_PATH", setup_test_db):
            result = await storage.get_test_history("nonexistent.test")
            assert result["test_name"] == "nonexistent.test"
            assert result["failures"] == 0
            assert result["recent_runs"] == []


class TestSearchBySignature:
    async def test_search_finds_matching_tests(self, setup_test_db):
        import aiosqlite

        with patch.object(storage, "DB_PATH", setup_test_db):
            async with aiosqlite.connect(setup_test_db) as db:
                # Two different tests with the same error signature
                for test_name, count in [
                    ("tests.TestA.test_one", 3),
                    ("tests.TestB.test_two", 2),
                ]:
                    for i in range(count):
                        await db.execute(
                            """INSERT INTO failure_history
                               (job_id, job_name, build_number, test_name, error_signature, classification)
                               VALUES (?, ?, ?, ?, ?, ?)""",
                            (
                                f"job-sig-{test_name}-{i}",
                                "ocp-e2e",
                                i + 1,
                                test_name,
                                "sig-shared",
                                "PRODUCT BUG",
                            ),
                        )
                await db.commit()

            result = await storage.search_by_signature("sig-shared")
            assert result["signature"] == "sig-shared"
            assert result["total_occurrences"] == 5
            assert result["unique_tests"] == 2
            assert len(result["tests"]) == 2

    async def test_search_nonexistent_signature(self, setup_test_db):
        with patch.object(storage, "DB_PATH", setup_test_db):
            result = await storage.search_by_signature("nonexistent-sig")
            assert result["total_occurrences"] == 0
            assert result["tests"] == []


class TestGetJobStats:
    async def test_get_job_stats_basic(self, setup_test_db):
        import aiosqlite

        with patch.object(storage, "DB_PATH", setup_test_db):
            async with aiosqlite.connect(setup_test_db) as db:
                # 3 builds, 2 with failures
                for i in range(3):
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, build_url, status, result_json, job_name)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (
                            f"stats-{i}",
                            "https://j.example.com/job/test/1/",
                            "completed",
                            json.dumps(
                                {
                                    "job_name": "ocp-e2e",
                                    "build_number": i + 1,
                                    "failures": [],
                                    "child_job_analyses": [],
                                }
                            ),
                            "ocp-e2e",
                        ),
                    )

                # Failures in builds 0 and 1
                for i in range(2):
                    await db.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name, error_signature, classification)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (
                            f"stats-{i}",
                            "ocp-e2e",
                            i + 1,
                            "tests.TestA.test_one",
                            "sig-a",
                            "PRODUCT BUG",
                        ),
                    )
                await db.commit()

            result = await storage.get_job_stats("ocp-e2e")
            assert result["job_name"] == "ocp-e2e"
            assert result["total_builds_analyzed"] == 3
            assert result["builds_with_failures"] == 2
            assert len(result["most_common_failures"]) >= 1

    async def test_get_job_stats_nonexistent(self, setup_test_db):
        with patch.object(storage, "DB_PATH", setup_test_db):
            result = await storage.get_job_stats("nonexistent-job")
            assert result["total_builds_analyzed"] == 0


async def _insert_build(
    db,
    job_id: str,
    job_name: str,
    *,
    status: str = "completed",
    build_number: int = 1,
    created_at: str | None = None,
) -> None:
    result_payload = json.dumps(
        {
            "job_name": job_name,
            "build_number": build_number,
            "failures": [],
            "child_job_analyses": [],
        }
    )
    if created_at is not None:
        await db.execute(
            "INSERT INTO results (job_id, build_url, status, result_json, job_name, created_at)"
            " VALUES (?, '', ?, ?, ?, ?)",
            (job_id, status, result_payload, job_name, created_at),
        )
    else:
        await db.execute(
            "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
            " VALUES (?, '', ?, ?, ?)",
            (job_id, status, result_payload, job_name),
        )


async def _insert_test_entry(
    db,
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
    db,
    job_id: str,
    job_name: str,
    test_name: str,
    *,
    child_job_name: str = "",
    child_build_number: int = 0,
    build_number: int = 1,
    classification: str = "PRODUCT BUG",
    error_message: str = "boom",
    analyzed_at: str | None = None,
) -> None:
    if analyzed_at is not None:
        await db.execute(
            "INSERT INTO failure_history"
            " (job_id, job_name, build_number, test_name, error_message,"
            "  error_signature, classification, child_job_name, child_build_number, analyzed_at)"
            " VALUES (?, ?, ?, ?, ?, 'sig-1', ?, ?, ?, ?)",
            (
                job_id,
                job_name,
                build_number,
                test_name,
                error_message,
                classification,
                child_job_name,
                child_build_number,
                analyzed_at,
            ),
        )
    else:
        await db.execute(
            "INSERT INTO failure_history"
            " (job_id, job_name, build_number, test_name, error_message,"
            "  error_signature, classification, child_job_name, child_build_number)"
            " VALUES (?, ?, ?, ?, ?, 'sig-1', ?, ?, ?)",
            (
                job_id,
                job_name,
                build_number,
                test_name,
                error_message,
                classification,
                child_job_name,
                child_build_number,
            ),
        )


def _record_query_plans(db_path):
    """Context manager patching storage DB access to record EXPLAIN QUERY PLANs."""
    from contextlib import asynccontextmanager, contextmanager

    import aiosqlite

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


class TestChildJobHistory:
    """Tests for matching child_job_name across history and job stats queries (#715)."""

    _insert_build = staticmethod(_insert_build)
    _insert_test_entry = staticmethod(_insert_test_entry)
    _insert_failure = staticmethod(_insert_failure)

    async def test_get_test_history_matches_child_job_name(self, setup_test_db):
        import aiosqlite

        test_name = "tests.api.TestRunner.test_case"
        async with aiosqlite.connect(setup_test_db) as db:
            # 3 completed parent builds where child-runner ran (1 failed, 2 passed)
            for i in range(3):
                jid = f"parent-{i}"
                await self._insert_build(db, jid, "parent-pipeline", build_number=i + 1)
                if i == 0:
                    await self._insert_test_entry(
                        db,
                        jid,
                        test_name,
                        "failed",
                        child_job_name="child-runner",
                        child_build_number=10,
                    )
                    await self._insert_failure(
                        db,
                        jid,
                        "parent-pipeline",
                        test_name,
                        child_job_name="child-runner",
                        child_build_number=10,
                    )
                else:
                    await self._insert_test_entry(
                        db,
                        jid,
                        test_name,
                        "passed",
                        child_job_name="child-runner",
                        child_build_number=10 + i,
                    )

            # 1 unrelated build with a different child
            await self._insert_build(
                db, "parent-other", "parent-pipeline", build_number=4
            )
            await self._insert_test_entry(
                db,
                "parent-other",
                test_name,
                "passed",
                child_job_name="other-child",
                child_build_number=20,
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            child_res = await storage.get_test_history(
                test_name, job_name="child-runner"
            )
            assert child_res["failures"] == 1
            assert child_res["total_runs"] == 3
            assert child_res["passes"] == 2
            assert child_res["failure_rate"] == round(1 / 3, 4)

            # Parent-job non-regression on the same dataset
            parent_res = await storage.get_test_history(
                test_name, job_name="parent-pipeline"
            )
            assert parent_res["failures"] == 1
            assert parent_res["total_runs"] == 4
            assert parent_res["passes"] == 3

    async def test_get_test_history_child_job_exclude_job_id(self, setup_test_db):
        import aiosqlite

        test_name = "tests.api.TestRunner.test_exclude"
        async with aiosqlite.connect(setup_test_db) as db:
            for i, failed in enumerate([True, True, False]):
                jid = f"child-excl-{i}"
                await self._insert_build(db, jid, "parent-pipeline", build_number=i + 1)
                await self._insert_test_entry(
                    db,
                    jid,
                    test_name,
                    "failed" if failed else "passed",
                    child_job_name="child-runner",
                    child_build_number=i + 1,
                )
                if failed:
                    await self._insert_failure(
                        db,
                        jid,
                        "parent-pipeline",
                        test_name,
                        child_job_name="child-runner",
                        child_build_number=i + 1,
                    )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            excl_fail = await storage.get_test_history(
                test_name, job_name="child-runner", exclude_job_id="child-excl-0"
            )
            assert excl_fail["failures"] == 1
            assert excl_fail["total_runs"] == 2
            assert excl_fail["passes"] == 1

            excl_pass = await storage.get_test_history(
                test_name, job_name="child-runner", exclude_job_id="child-excl-2"
            )
            assert excl_pass["failures"] == 2
            assert excl_pass["total_runs"] == 2
            assert excl_pass["passes"] == 0

    async def test_get_test_history_mixed_standalone_and_child(self, setup_test_db):
        import aiosqlite

        test_name = "tests.api.TestRunner.test_mixed"
        async with aiosqlite.connect(setup_test_db) as db:
            # 1 standalone build with job_name="runner-a" (failed)
            await self._insert_build(db, "standalone-1", "runner-a", build_number=1)
            await self._insert_test_entry(db, "standalone-1", test_name, "failed")
            await self._insert_failure(db, "standalone-1", "runner-a", test_name)

            # 2 parent builds with child_job_name="runner-a" (1 failing, 1 passing)
            await self._insert_build(
                db, "parent-fail", "parent-pipeline", build_number=1
            )
            await self._insert_test_entry(
                db,
                "parent-fail",
                test_name,
                "failed",
                child_job_name="runner-a",
                child_build_number=2,
            )
            await self._insert_failure(
                db,
                "parent-fail",
                "parent-pipeline",
                test_name,
                child_job_name="runner-a",
                child_build_number=2,
            )

            await self._insert_build(
                db, "parent-pass", "parent-pipeline", build_number=2
            )
            await self._insert_test_entry(
                db,
                "parent-pass",
                test_name,
                "passed",
                child_job_name="runner-a",
                child_build_number=3,
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="runner-a")
            assert res["total_runs"] == 3
            assert res["failures"] == 2
            assert res["passes"] == 1

    async def test_get_job_stats_matches_child_job_name(self, setup_test_db):
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            # 3 completed parent builds with child-runner (2 failing, 1 passing)
            for i in range(3):
                jid = f"stats-child-{i}"
                await self._insert_build(db, jid, "parent-pipeline", build_number=i + 1)
                if i < 2:
                    await self._insert_test_entry(
                        db,
                        jid,
                        "tests.TestA.test_one",
                        "failed",
                        child_job_name="child-runner",
                        child_build_number=i + 1,
                    )
                    await self._insert_failure(
                        db,
                        jid,
                        "parent-pipeline",
                        "tests.TestA.test_one",
                        child_job_name="child-runner",
                        child_build_number=i + 1,
                    )
                else:
                    await self._insert_test_entry(
                        db,
                        jid,
                        "tests.TestA.test_one",
                        "passed",
                        child_job_name="child-runner",
                        child_build_number=i + 1,
                    )

            # 1 running parent build with a failure_history row for child-runner (must be excluded)
            await self._insert_build(
                db, "stats-running", "parent-pipeline", status="running", build_number=4
            )
            await self._insert_failure(
                db,
                "stats-running",
                "parent-pipeline",
                "tests.TestRunning.test_ignored",
                child_job_name="child-runner",
                child_build_number=4,
            )

            # 1 completed parent build with other-child
            await self._insert_build(
                db, "stats-other", "parent-pipeline", build_number=5
            )
            await self._insert_test_entry(
                db,
                "stats-other",
                "tests.TestA.test_one",
                "passed",
                child_job_name="other-child",
                child_build_number=5,
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            stats = await storage.get_job_stats("child-runner")
            assert stats["total_builds_analyzed"] == 3
            assert stats["builds_with_failures"] == 2
            assert stats["overall_failure_rate"] == round(2 / 3, 4)
            common_names = [f["test_name"] for f in stats["most_common_failures"]]
            assert "tests.TestA.test_one" in common_names
            assert "tests.TestRunning.test_ignored" not in common_names

            excl_stats = await storage.get_job_stats(
                "child-runner", exclude_job_id="stats-child-0"
            )
            assert excl_stats["total_builds_analyzed"] == 2
            assert excl_stats["builds_with_failures"] == 1
            assert excl_stats["overall_failure_rate"] == 0.5

            # Parent-job non-regression on the same dataset
            parent_stats = await storage.get_job_stats("parent-pipeline")
            assert parent_stats["total_builds_analyzed"] == 4

    async def test_get_job_stats_child_job_recent_trend(self, setup_test_db):
        from datetime import UTC, datetime, timedelta

        import aiosqlite

        now = datetime.now(tz=UTC)
        recent_ts = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        prev_ts = (now - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")

        async with aiosqlite.connect(setup_test_db) as db:
            # Worsening: 2 recent completed vs 1 previous completed (+ 1 running recent ignored)
            for idx, (jid, ts, status) in enumerate(
                [
                    ("w-rec-1", recent_ts, "completed"),
                    ("w-rec-2", recent_ts, "completed"),
                    ("w-prev-1", prev_ts, "completed"),
                    ("w-run-1", recent_ts, "running"),
                ]
            ):
                await self._insert_build(
                    db, jid, "parent-w", status=status, build_number=idx + 1
                )
                await self._insert_failure(
                    db,
                    jid,
                    "parent-w",
                    "tests.t",
                    child_job_name="child-worsening",
                    child_build_number=idx + 1,
                    analyzed_at=ts,
                )

            # Improving: 1 recent completed (+ 2 running recent ignored) vs 2 previous completed
            for idx, (jid, ts, status) in enumerate(
                [
                    ("i-rec-1", recent_ts, "completed"),
                    ("i-run-1", recent_ts, "running"),
                    ("i-run-2", recent_ts, "running"),
                    ("i-prev-1", prev_ts, "completed"),
                    ("i-prev-2", prev_ts, "completed"),
                ]
            ):
                await self._insert_build(
                    db, jid, "parent-i", status=status, build_number=idx + 1
                )
                await self._insert_failure(
                    db,
                    jid,
                    "parent-i",
                    "tests.t",
                    child_job_name="child-improving",
                    child_build_number=idx + 1,
                    analyzed_at=ts,
                )

            # Stable: 1 recent completed vs 1 previous completed (+ 1 running recent ignored)
            for idx, (jid, ts, status) in enumerate(
                [
                    ("s-rec-1", recent_ts, "completed"),
                    ("s-run-1", recent_ts, "running"),
                    ("s-prev-1", prev_ts, "completed"),
                ]
            ):
                await self._insert_build(
                    db, jid, "parent-s", status=status, build_number=idx + 1
                )
                await self._insert_failure(
                    db,
                    jid,
                    "parent-s",
                    "tests.t",
                    child_job_name="child-stable",
                    child_build_number=idx + 1,
                    analyzed_at=ts,
                )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            assert (await storage.get_job_stats("child-worsening"))[
                "recent_trend"
            ] == "worsening"
            assert (await storage.get_job_stats("child-improving"))[
                "recent_trend"
            ] == "improving"
            assert (await storage.get_job_stats("child-stable"))[
                "recent_trend"
            ] == "stable"

    async def test_get_job_stats_legacy_child_without_test_entries(self, setup_test_db):
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            await self._insert_build(db, "legacy-1", "parent-legacy", build_number=1)
            await self._insert_failure(
                db,
                "legacy-1",
                "parent-legacy",
                "tests.legacy.test_one",
                child_job_name="legacy-child",
                child_build_number=1,
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            stats = await storage.get_job_stats("legacy-child")
            assert stats["total_builds_analyzed"] == 1
            assert stats["builds_with_failures"] == 1
            assert stats["overall_failure_rate"] == 1.0

    async def test_get_all_failures_matches_child_job_name_and_search_escapes_like(
        self, setup_test_db
    ):
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            await self._insert_failure(
                db,
                "f-1",
                "parent-pipeline",
                "tests.t1",
                child_job_name="child-runner",
                child_build_number=1,
            )
            await self._insert_failure(
                db,
                "f-2",
                "parent-pipeline",
                "tests.t2",
                child_job_name="runner_a",
                child_build_number=2,
            )
            await self._insert_failure(
                db,
                "f-3",
                "parent-pipeline",
                "tests.t3",
                child_job_name="runnerXa",
                child_build_number=3,
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            by_job = await storage.get_all_failures(job_name="child-runner")
            assert by_job["total"] == 1
            assert by_job["failures"][0]["child_job_name"] == "child-runner"

            by_search = await storage.get_all_failures(search="child-runner")
            assert by_search["total"] == 1
            assert by_search["failures"][0]["child_job_name"] == "child-runner"

            # LIKE metacharacter escaping: '_' must match literal underscore, not 'X'
            underscore = await storage.get_all_failures(search="runner_a")
            assert underscore["total"] == 1
            assert underscore["failures"][0]["child_job_name"] == "runner_a"

            percent = await storage.get_all_failures(search="%")
            assert percent["total"] == 0

    async def test_empty_job_name_does_not_match_standalone_rows(self, setup_test_db):
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            await self._insert_build(db, "stand-1", "standalone-job", build_number=1)
            await self._insert_test_entry(
                db, "stand-1", "tests.t", "failed", child_job_name=""
            )
            await self._insert_failure(
                db, "stand-1", "standalone-job", "tests.t", child_job_name=""
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            stats = await storage.get_job_stats("")
            assert stats["total_builds_analyzed"] == 0
            assert stats["builds_with_failures"] == 0
            assert stats["overall_failure_rate"] == 0.0
            assert stats["most_common_failures"] == []

            async with aiosqlite.connect(setup_test_db) as db:
                assert await storage._count_completed_builds_for_job(db, "") == 0

    async def test_child_job_indexes_and_query_plan(self, setup_test_db):
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
            indexes = {row[0] for row in await cursor.fetchall()}
            assert "idx_fh_child_job_name" in indexes
            assert "idx_test_entries_child_job" in indexes
            assert "idx_result_child_jobs_name" in indexes

            # Seed realistic rows so SQLite's planner uses indexes after ANALYZE
            for i in range(50):
                jid = f"plan-{i}"
                await self._insert_build(db, jid, f"parent-{i % 5}", build_number=i + 1)
                await db.execute(
                    "INSERT INTO result_child_jobs (job_id, child_job_name)"
                    " VALUES (?, ?)",
                    (jid, f"child-{i % 10}"),
                )
                await self._insert_test_entry(
                    db,
                    jid,
                    f"tests.t_{i % 10}",
                    "passed",
                    child_job_name=f"child-{i % 10}",
                    child_build_number=i + 1,
                )
                await self._insert_failure(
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
        assert any("idx_results_job_name" in step for step in union_plan), union_plan
        assert any("idx_result_child_jobs_name" in step for step in union_plan), (
            union_plan
        )
        assert any("idx_test_entries_child_job" in step for step in union_plan), (
            union_plan
        )
        assert any("idx_fh_child_job_name" in step for step in union_plan), union_plan
        assert not any(
            "SCAN te" in step or "SCAN test_entries" in step for step in union_plan
        ), union_plan

        fh_plans = [p for sql, p in plans if "COUNT(DISTINCT fh.job_id)" in sql]
        assert fh_plans, (
            f"Expected get_test_history failure count query in plans: {plans}"
        )
        assert not any("SCAN fh" in step for step in fh_plans[0]), fh_plans[0]

    async def test_child_job_indexes_deferred_on_non_empty_upgrade(self, setup_test_db):
        """Non-empty upgraded DBs defer child-job index builds to backfill_results_denorm()."""
        import aiosqlite

        expected = {
            "idx_fh_child_job_name",
            "idx_test_entries_child_job",
            "idx_test_entries_name_job_status",
            "idx_results_child_jobs_pending",
        }

        async def _present() -> set[str]:
            async with aiosqlite.connect(setup_test_db) as db:
                placeholders = ", ".join("?" * len(expected))
                rows = await (
                    await db.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                        f" AND name IN ({placeholders})",
                        tuple(expected),
                    )
                ).fetchall()
                return {row[0] for row in rows}

        # Fresh empty DB created them eagerly in init_db().
        assert await _present() == expected

        # Seed rows into both tables and drop both indexes to simulate an upgraded DB.
        async with aiosqlite.connect(setup_test_db) as db:
            await self._insert_build(db, "upg-1", "parent-upg", build_number=1)
            await self._insert_test_entry(
                db,
                "upg-1",
                "tests.t",
                "passed",
                child_job_name="child-upg",
                child_build_number=1,
            )
            await self._insert_failure(
                db,
                "upg-1",
                "parent-upg",
                "tests.t",
                child_job_name="child-upg",
                child_build_number=1,
            )
            for idx in expected:
                await db.execute(f"DROP INDEX {idx}")
            await db.commit()
        assert await _present() == set()

        with patch.object(storage, "DB_PATH", setup_test_db):
            # init_db() must NOT synchronously build indexes on non-empty tables.
            await storage.init_db()
            assert await _present() == set()

            # Background backfill creates them.
            await storage.backfill_results_denorm()
            assert await _present() == expected

    async def test_child_build_without_test_entries_or_failures_is_counted(
        self, setup_test_db
    ):
        """Completed child analyses with 0 test_entries and 0 failures still count."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            # Build 1: failing child with failure_history row
            await storage.save_result(
                "rcj-1",
                status="completed",
                result={
                    "job_name": "parent-rcj",
                    "build_number": 1,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "mid-pipeline",
                            "build_number": 10,
                            "failures": [],
                            "failed_children": [
                                {
                                    "job_name": "leaf-child",
                                    "build_number": 100,
                                    "failures": [
                                        {
                                            "test_name": "tests.leaf.test_one",
                                            "error": "boom",
                                            "error_signature": "sig-leaf",
                                            "analysis": {
                                                "classification": "PRODUCT BUG"
                                            },
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            )
            saved_build_1 = await storage.get_result("rcj-1")
            assert saved_build_1 is not None
            await storage.populate_failure_history("rcj-1", saved_build_1["result"])

            # Build 2: passing/empty child analysis (0 test_entries, 0 failures)
            await storage.save_result(
                "rcj-2",
                status="completed",
                result={
                    "job_name": "parent-rcj",
                    "build_number": 2,
                    "failures": [],
                    "child_job_analyses": [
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
                },
            )

            # Intermediate pipeline child (no direct failures, no own test_entries)
            mid_stats = await storage.get_job_stats("mid-pipeline")
            assert mid_stats["total_builds_analyzed"] == 2
            assert mid_stats["builds_with_failures"] == 0

            # Leaf child (1 failing build + 1 zero-entry zero-failure build)
            leaf_stats = await storage.get_job_stats("leaf-child")
            assert leaf_stats["total_builds_analyzed"] == 2
            assert leaf_stats["builds_with_failures"] == 1
            assert leaf_stats["overall_failure_rate"] == 0.5

            leaf_hist = await storage.get_test_history(
                "tests.leaf.test_one", job_name="leaf-child"
            )
            assert leaf_hist["total_runs"] == 2
            assert leaf_hist["failures"] == 1
            assert leaf_hist["passes"] == 1

    async def test_backfill_result_child_jobs_on_upgrade(self, setup_test_db):
        """Upgraded completed results with child_job_analyses are backfilled in background."""
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            # Simulate pre-upgrade row inserted directly (child_jobs_synced=0,
            # not in result_child_jobs, no test_entries, no failure_history).
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                " VALUES ('pre-upg-1', '', 'completed', ?, 'parent-pre')",
                (
                    json.dumps(
                        {
                            "job_name": "parent-pre",
                            "build_number": 1,
                            "failures": [],
                            "child_job_analyses": [
                                {
                                    "job_name": "pre-upg-child",
                                    "build_number": 7,
                                    "failures": [],
                                }
                            ],
                        }
                    ),
                ),
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            # Before background backfill: not yet in result_child_jobs
            before = await storage.get_job_stats("pre-upg-child")
            assert before["total_builds_analyzed"] == 0

            await storage.backfill_results_denorm()

            after = await storage.get_job_stats("pre-upg-child")
            assert after["total_builds_analyzed"] == 1
            assert after["builds_with_failures"] == 0

    async def test_backfill_result_child_jobs_unreadable_row_does_not_rescan_readable_rows(
        self, setup_test_db
    ):
        """One unreadable payload must not force subsequent sweeps to rescan readable rows."""
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                " VALUES ('bad-row', '', 'completed', ?, 'parent-bad')",
                (b"\x28\xb5\x2f\xfd" + b"garbage",),
            )
            for idx in (1, 2):
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                    " VALUES (?, '', 'completed', ?, 'parent-good')",
                    (
                        f"good-row-{idx}",
                        json.dumps(
                            {
                                "job_name": "parent-good",
                                "build_number": idx,
                                "failures": [],
                                "child_job_analyses": [
                                    {
                                        "job_name": "good-child",
                                        "build_number": idx,
                                        "failures": [],
                                    }
                                ],
                            }
                        ),
                    ),
                )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.backfill_results_denorm()

            stats = await storage.get_job_stats("good-child")
            assert stats["total_builds_analyzed"] == 2

            # Second sweep must visit ONLY the unreadable row, not the 2 synced rows.
            seen_job_ids: list[str] = []
            orig_extract = storage._extract_child_job_rows

            def _spy_extract(rows):
                seen_job_ids.extend(r["job_id"] for r in rows)
                return orig_extract(rows)

            with patch.object(storage, "_extract_child_job_rows", _spy_extract):
                await storage.backfill_results_denorm()

            assert seen_job_ids == ["bad-row"]

    async def test_backfill_result_child_jobs_concurrent_edit_does_not_write_stale_child(
        self, setup_test_db
    ):
        """A live writer beating the backfill CAS prevents stale child names from landing."""
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                " VALUES ('race-1', '', 'completed', ?, 'parent-race')",
                (
                    json.dumps(
                        {
                            "job_name": "parent-race",
                            "build_number": 1,
                            "failures": [],
                            "child_job_analyses": [
                                {
                                    "job_name": "stale-child",
                                    "build_number": 1,
                                    "failures": [],
                                }
                            ],
                        }
                    ),
                ),
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            orig_to_thread = storage.asyncio.to_thread
            raced = False

            async def _racy_to_thread(fn, *args, **kwargs):
                nonlocal raced
                res = await orig_to_thread(fn, *args, **kwargs)
                if fn is storage._extract_child_job_rows and not raced:
                    raced = True
                    # Simulate a live writer replacing the child analysis while
                    # the backfill was parsing the page off the event loop.
                    await storage.save_result(
                        "race-1",
                        status="completed",
                        result={
                            "job_name": "parent-race",
                            "build_number": 1,
                            "failures": [],
                            "child_job_analyses": [
                                {
                                    "job_name": "live-child",
                                    "build_number": 2,
                                    "failures": [],
                                }
                            ],
                        },
                    )
                return res

            with patch.object(storage.asyncio, "to_thread", _racy_to_thread):
                await storage.backfill_results_denorm()

            assert raced
            assert (await storage.get_job_stats("live-child"))[
                "total_builds_analyzed"
            ] == 1
            assert (await storage.get_job_stats("stale-child"))[
                "total_builds_analyzed"
            ] == 0

    async def test_backfill_result_child_jobs_picks_up_older_mixed_version_writer(
        self, setup_test_db
    ):
        """Mixed-version older writers inserting/completing rows are still backfilled."""
        import aiosqlite

        with patch.object(storage, "DB_PATH", setup_test_db):
            # Initial boot sweep on empty DB must NOT permanently disable future sweeps.
            await storage.backfill_results_denorm()

            # 1) New writer saves a running row; older writer completes it without
            #    updating result_child_jobs or child_jobs_synced.
            await storage.save_result(
                "mixed-run",
                status="running",
                result={"job_name": "parent-mixed", "failures": []},
            )
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    "UPDATE results SET status = 'completed', result_json = ?"
                    " WHERE job_id = 'mixed-run'",
                    (
                        json.dumps(
                            {
                                "job_name": "parent-mixed",
                                "build_number": 1,
                                "failures": [],
                                "child_job_analyses": [
                                    {
                                        "job_name": "mixed-child",
                                        "build_number": 1,
                                        "failures": [],
                                    }
                                ],
                            }
                        ),
                    ),
                )
                # 2) Older writer inserts a brand-new completed row directly.
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                    " VALUES ('mixed-ins', '', 'completed', ?, 'parent-mixed')",
                    (
                        json.dumps(
                            {
                                "job_name": "parent-mixed",
                                "build_number": 2,
                                "failures": [],
                                "child_job_analyses": [
                                    {
                                        "job_name": "mixed-child",
                                        "build_number": 2,
                                        "failures": [],
                                    }
                                ],
                            }
                        ),
                    ),
                )
                await db.commit()

            await storage.backfill_results_denorm()

            stats = await storage.get_job_stats("mixed-child")
            assert stats["total_builds_analyzed"] == 2
            assert stats["builds_with_failures"] == 0

    async def test_backfill_result_child_jobs_malformed_json_stays_pending_until_repaired(
        self, setup_test_db
    ):
        """Malformed/non-dict JSON stays pending so later repair still restores child history."""
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                " VALUES ('malformed-1', '', 'completed', '{broken json', 'parent-m')"
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.backfill_results_denorm()

            async with aiosqlite.connect(setup_test_db) as db:
                row = await (
                    await db.execute(
                        "SELECT child_jobs_synced FROM results WHERE job_id = 'malformed-1'"
                    )
                ).fetchone()
                assert row is not None and row[0] == 0

                # Older writer repairs result_json without touching child_jobs_synced.
                await db.execute(
                    "UPDATE results SET result_json = ? WHERE job_id = 'malformed-1'",
                    (
                        json.dumps(
                            {
                                "job_name": "parent-m",
                                "build_number": 1,
                                "failures": [],
                                "child_job_analyses": [
                                    {
                                        "job_name": "repaired-child",
                                        "build_number": 1,
                                        "failures": [],
                                    }
                                ],
                            }
                        ),
                    ),
                )
                await db.commit()

            await storage.backfill_results_denorm()

            stats = await storage.get_job_stats("repaired-child")
            assert stats["total_builds_analyzed"] == 1
            assert stats["builds_with_failures"] == 0


class TestTestEntriesHistory:
    """Tests for test_entries pass/skip history & true streak in get_test_history (#714)."""

    async def test_get_test_history_passes_only_zero_failures(self, setup_test_db):
        import aiosqlite

        test_name = "tests.storage.TestPVC.test_bind"
        async with aiosqlite.connect(setup_test_db) as db:
            for i in range(4):
                jid = f"pass-only-{i}"
                await _insert_build(
                    db,
                    jid,
                    "ocp-e2e",
                    build_number=i + 1,
                    created_at=f"2026-04-0{i + 1} 10:00:00",
                )
                await _insert_test_entry(db, jid, test_name, "passed")
            await db.execute(
                "INSERT INTO comments (job_id, test_name, comment, username, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    "pass-only-0",
                    test_name,
                    "stable test",
                    "alice",
                    "2026-04-01 11:00:00",
                ),
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            for job_arg in ("ocp-e2e", ""):
                res = await storage.get_test_history(test_name, job_name=job_arg)
                assert res["total_runs"] == 4
                assert res["passes"] == 4
                assert res["failures"] == 0
                assert res["skipped"] == 0
                assert res["failure_rate"] == 0.0
                assert res["consecutive_failures"] == 0
                assert res["first_seen"] == "2026-04-01 10:00:00"
                assert res["last_seen"] == "2026-04-04 10:00:00"
                assert res["recent_runs"] == []
                assert res["comments"][0]["comment"] == "stable test"
                assert "recorded test runs" in res["note"]

    async def test_get_test_history_mixed_pass_and_fail_without_job_name(
        self, setup_test_db
    ):
        import aiosqlite

        test_name = "tests.net.TestIngress.test_tls"
        async with aiosqlite.connect(setup_test_db) as db:
            for i in range(4):
                jid = f"mixed-{i}"
                ts = f"2026-04-0{i + 1} 08:00:00"
                await _insert_build(
                    db, jid, "ocp-e2e", build_number=i + 1, created_at=ts
                )
                status = "failed" if i == 3 else "passed"
                await _insert_test_entry(db, jid, test_name, status)
                if status == "failed":
                    await _insert_failure(
                        db,
                        jid,
                        "ocp-e2e",
                        test_name,
                        build_number=i + 1,
                        analyzed_at=ts,
                    )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name)
            assert res["total_runs"] == 4
            assert res["passes"] == 3
            assert res["failures"] == 1
            assert res["skipped"] == 0
            assert res["failure_rate"] == 0.25
            assert res["consecutive_failures"] == 1
            assert res["first_seen"] == "2026-04-01 08:00:00"
            assert res["last_seen"] == "2026-04-04 08:00:00"

    async def test_get_test_history_unexecuted_builds_do_not_inflate_passes(
        self, setup_test_db
    ):
        import aiosqlite

        test_name = "tests.selective.TestSubset.test_only_four"
        async with aiosqlite.connect(setup_test_db) as db:
            for i in range(10):
                jid = f"sel-{i}"
                ts = f"2026-04-{i + 1:02d} 09:00:00"
                await _insert_build(db, jid, "job-a", build_number=i + 1, created_at=ts)
                # Every build has test_entries (modern builds)
                await _insert_test_entry(db, jid, "tests.other.test_always", "passed")
                if i < 3:
                    await _insert_test_entry(db, jid, test_name, "passed")
                elif i == 3:
                    await _insert_test_entry(db, jid, test_name, "failed")
                    await _insert_failure(
                        db, jid, "job-a", test_name, build_number=i + 1, analyzed_at=ts
                    )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="job-a")
            assert res["total_runs"] == 4
            assert res["passes"] == 3
            assert res["failures"] == 1
            assert res["failure_rate"] == 0.25

    async def test_get_test_history_true_consecutive_failures_streak(
        self, setup_test_db
    ):
        import aiosqlite

        test_name = "tests.streak.TestStreak.test_interleaved"
        # Chronological order: fail, fail, pass, fail, fail (newest)
        outcomes = ["failed", "failed", "passed", "failed", "failed"]
        async with aiosqlite.connect(setup_test_db) as db:
            for i, outcome in enumerate(outcomes):
                jid = f"streak-{i}"
                ts = f"2026-04-0{i + 1} 12:00:00"
                await _insert_build(
                    db, jid, "streak-job", build_number=i + 1, created_at=ts
                )
                await _insert_test_entry(db, jid, test_name, outcome)
                if outcome == "failed":
                    await _insert_failure(
                        db,
                        jid,
                        "streak-job",
                        test_name,
                        build_number=i + 1,
                        analyzed_at=ts,
                    )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="streak-job")
            assert res["failures"] == 4
            assert res["passes"] == 1
            assert res["total_runs"] == 5
            assert res["consecutive_failures"] == 2

        # Add a newest skipped build — streak must stay 2 (skip neither breaks nor increments)
        async with aiosqlite.connect(setup_test_db) as db:
            await _insert_build(
                db,
                "streak-5",
                "streak-job",
                build_number=6,
                created_at="2026-04-06 12:00:00",
            )
            await _insert_test_entry(db, "streak-5", test_name, "skipped")
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res_skip = await storage.get_test_history(test_name, job_name="streak-job")
            assert res_skip["consecutive_failures"] == 2
            assert res_skip["skipped"] == 1

        # Add a newest passing build — streak resets to 0
        async with aiosqlite.connect(setup_test_db) as db:
            await _insert_build(
                db,
                "streak-6",
                "streak-job",
                build_number=7,
                created_at="2026-04-07 12:00:00",
            )
            await _insert_test_entry(db, "streak-6", test_name, "passed")
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res_pass = await storage.get_test_history(test_name, job_name="streak-job")
            assert res_pass["consecutive_failures"] == 0
            assert res_pass["passes"] == 2

    async def test_get_test_history_skipped_runs(self, setup_test_db):
        import aiosqlite

        mixed_test = "tests.skip.TestSkip.test_mixed"
        skip_only_test = "tests.skip.TestSkip.test_only_skipped"
        async with aiosqlite.connect(setup_test_db) as db:
            for i, status in enumerate(
                ["passed", "passed", "failed", "skipped", "skipped"]
            ):
                jid = f"skip-mix-{i}"
                ts = f"2026-04-0{i + 1} 10:00:00"
                await _insert_build(
                    db, jid, "skip-job", build_number=i + 1, created_at=ts
                )
                await _insert_test_entry(db, jid, mixed_test, status)
                if status == "failed":
                    await _insert_failure(
                        db,
                        jid,
                        "skip-job",
                        mixed_test,
                        build_number=i + 1,
                        analyzed_at=ts,
                    )
            for i in range(2):
                jid = f"skip-only-{i}"
                ts = f"2026-04-1{i} 10:00:00"
                await _insert_build(
                    db, jid, "skip-job", build_number=10 + i, created_at=ts
                )
                await _insert_test_entry(db, jid, skip_only_test, "skipped")
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(mixed_test, job_name="skip-job")
            assert res["total_runs"] == 3
            assert res["passes"] == 2
            assert res["failures"] == 1
            assert res["skipped"] == 2
            assert res["failure_rate"] == round(1 / 3, 4)
            assert "2 skipped run(s)" in res["note"]

            res_only = await storage.get_test_history(
                skip_only_test, job_name="skip-job"
            )
            assert res_only["total_runs"] == 0
            assert res_only["passes"] == 0
            assert res_only["failures"] == 0
            assert res_only["skipped"] == 2
            assert res_only["failure_rate"] == 0.0
            assert res_only["first_seen"] == "2026-04-10 10:00:00"
            assert res_only["last_seen"] == "2026-04-11 10:00:00"
            assert "2 skipped run(s)" in res_only["note"]

    async def test_get_test_history_child_job_passes_and_failures(self, setup_test_db):
        import aiosqlite

        test_name = "tests.child.TestChild.test_pass_and_fail"
        async with aiosqlite.connect(setup_test_db) as db:
            for i, status in enumerate(["passed", "passed", "failed"]):
                jid = f"child-pf-{i}"
                ts = f"2026-04-0{i + 1} 10:00:00"
                await _insert_build(
                    db, jid, "parent-job", build_number=i + 1, created_at=ts
                )
                await _insert_test_entry(
                    db,
                    jid,
                    test_name,
                    status,
                    child_job_name="child-a",
                    child_build_number=100 + i,
                )
                if status == "failed":
                    await _insert_failure(
                        db,
                        jid,
                        "parent-job",
                        test_name,
                        child_job_name="child-a",
                        child_build_number=100 + i,
                        analyzed_at=ts,
                    )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="child-a")
            assert res["total_runs"] == 3
            assert res["passes"] == 2
            assert res["failures"] == 1
            assert res["skipped"] == 0
            assert res["failure_rate"] == round(1 / 3, 4)
            assert res["consecutive_failures"] == 1

    async def test_get_test_history_exclude_job_id_excludes_test_entries(
        self, setup_test_db
    ):
        import aiosqlite

        test_name = "tests.excl.TestExclude.test_pass_excluded"
        async with aiosqlite.connect(setup_test_db) as db:
            for i in range(3):
                jid = f"excl-te-{i}"
                await _insert_build(db, jid, "excl-job", build_number=i + 1)
                await _insert_test_entry(db, jid, test_name, "passed")
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(
                test_name, job_name="excl-job", exclude_job_id="excl-te-0"
            )
            assert res["total_runs"] == 2
            assert res["passes"] == 2
            assert res["failures"] == 0

    async def test_get_test_history_legacy_and_modern_mixed(self, setup_test_db):
        import aiosqlite

        test_name = "tests.legacy.TestMix.test_transition"
        async with aiosqlite.connect(setup_test_db) as db:
            # 2 legacy completed builds (no test_entries): 1 failed, 1 passed implicitly
            await _insert_build(
                db,
                "leg-0",
                "mix-job",
                build_number=1,
                created_at="2026-03-01 10:00:00",
            )
            await _insert_failure(
                db,
                "leg-0",
                "mix-job",
                test_name,
                build_number=1,
                analyzed_at="2026-03-01 10:00:00",
            )
            await _insert_build(
                db,
                "leg-1",
                "mix-job",
                build_number=2,
                created_at="2026-03-02 10:00:00",
            )

            # 2 modern completed builds (with test_entries): 1 passed, 1 failed
            await _insert_build(
                db,
                "mod-0",
                "mix-job",
                build_number=3,
                created_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(db, "mod-0", test_name, "passed")

            await _insert_build(
                db,
                "mod-1",
                "mix-job",
                build_number=4,
                created_at="2026-04-02 10:00:00",
            )
            await _insert_test_entry(db, "mod-1", test_name, "failed")
            await _insert_failure(
                db,
                "mod-1",
                "mix-job",
                test_name,
                build_number=4,
                analyzed_at="2026-04-02 10:00:00",
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="mix-job")
            assert res["failures"] == 2
            assert res["passes"] == 2
            assert res["total_runs"] == 4
            assert res["failure_rate"] == 0.5
            assert res["consecutive_failures"] == 1
            assert "legacy builds" in res["note"]

    async def test_get_test_history_ignores_non_completed_test_entries(
        self, setup_test_db
    ):
        import aiosqlite

        test_name = "tests.status.TestStatus.test_completed_only"
        async with aiosqlite.connect(setup_test_db) as db:
            await _insert_build(db, "done-1", "st-job", status="completed")
            await _insert_test_entry(db, "done-1", test_name, "passed")

            for status in ("running", "pending", "failed"):
                jid = f"non-done-{status}"
                await _insert_build(db, jid, "st-job", status=status)
                await _insert_test_entry(db, jid, test_name, "passed")
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="st-job")
            assert res["total_runs"] == 1
            assert res["passes"] == 1
            assert res["failures"] == 0

    async def test_get_test_history_same_build_pass_and_fail_precedence(
        self, setup_test_db
    ):
        import aiosqlite

        test_name = "tests.multi.TestMulti.test_dual_outcome"
        async with aiosqlite.connect(setup_test_db) as db:
            await _insert_build(
                db,
                "dual-1",
                "parent-job",
                build_number=1,
                created_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(
                db,
                "dual-1",
                test_name,
                "failed",
                child_job_name="child-fail",
                child_build_number=1,
            )
            await _insert_failure(
                db,
                "dual-1",
                "parent-job",
                test_name,
                child_job_name="child-fail",
                child_build_number=1,
                analyzed_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(
                db,
                "dual-1",
                test_name,
                "passed",
                child_job_name="child-pass",
                child_build_number=2,
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            parent_res = await storage.get_test_history(
                test_name, job_name="parent-job"
            )
            assert parent_res["failures"] == 1
            assert parent_res["passes"] == 0
            assert parent_res["total_runs"] == 1
            assert parent_res["consecutive_failures"] == 1

            child_pass_res = await storage.get_test_history(
                test_name, job_name="child-pass"
            )
            assert child_pass_res["failures"] == 0
            assert child_pass_res["passes"] == 1
            assert child_pass_res["total_runs"] == 1
            assert child_pass_res["consecutive_failures"] == 0

    async def test_get_test_history_overlapping_analyses_single_clock(
        self, setup_test_db
    ):
        """Older failing build finishing later must not outrank a newer passing build."""
        import aiosqlite

        test_name = "tests.clock.TestClock.test_overlap"
        async with aiosqlite.connect(setup_test_db) as db:
            # Build A submitted at 10:00, AI analysis finishes at 10:05
            await _insert_build(
                db,
                "build-a",
                "clock-job",
                build_number=1,
                created_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(db, "build-a", test_name, "failed")
            await _insert_failure(
                db,
                "build-a",
                "clock-job",
                test_name,
                build_number=1,
                analyzed_at="2026-04-01 10:05:00",
            )

            # Build B submitted at 10:02 and passes immediately (fast path)
            await _insert_build(
                db,
                "build-b",
                "clock-job",
                build_number=2,
                created_at="2026-04-01 10:02:00",
            )
            await _insert_test_entry(db, "build-b", test_name, "passed")
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="clock-job")
            assert res["failures"] == 1
            assert res["passes"] == 1
            assert res["consecutive_failures"] == 0
            assert res["first_seen"] == "2026-04-01 10:00:00"
            assert res["last_seen"] == "2026-04-01 10:02:00"

    async def test_get_test_history_excludes_non_completed_failure_history(
        self, setup_test_db
    ):
        """failure_history rows tied to non-completed results must not inflate metrics."""
        import aiosqlite

        test_name = "tests.inprog.TestStatus.test_fh_completed_only"
        async with aiosqlite.connect(setup_test_db) as db:
            # 1 completed failure
            await _insert_build(
                db,
                "fh-done",
                "st-fh-job",
                status="completed",
                build_number=1,
                created_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(db, "fh-done", test_name, "failed")
            await _insert_failure(
                db,
                "fh-done",
                "st-fh-job",
                test_name,
                build_number=1,
                classification="PRODUCT BUG",
                analyzed_at="2026-04-01 10:00:00",
            )

            # Non-completed builds that still have failure_history rows (e.g. re-analysis)
            for idx, status in enumerate(("running", "failed", "pending"), start=2):
                jid = f"fh-{status}"
                await _insert_build(
                    db,
                    jid,
                    "st-fh-job",
                    status=status,
                    build_number=idx,
                    created_at=f"2026-04-0{idx} 10:00:00",
                )
                await _insert_failure(
                    db,
                    jid,
                    "st-fh-job",
                    test_name,
                    build_number=idx,
                    classification="INFRASTRUCTURE",
                    analyzed_at=f"2026-04-0{idx} 10:00:00",
                )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="st-fh-job")
            assert res["failures"] == 1
            assert res["total_runs"] == 1
            assert res["consecutive_failures"] == 1
            assert res["classifications"] == {"PRODUCT BUG": 1}
            assert res["last_classification"] == "PRODUCT BUG"
            assert [r["job_id"] for r in res["recent_runs"]] == ["fh-done"]

    async def test_get_test_history_passes_only_preserves_legacy_builds(
        self, setup_test_db
    ):
        """Passing tests with job_name include completed legacy builds without test_entries."""
        import aiosqlite

        test_name = "tests.legacy.TestPassOnly.test_with_legacy"
        async with aiosqlite.connect(setup_test_db) as db:
            # 2 legacy completed builds (no test_entries)
            for i in range(2):
                await _insert_build(
                    db,
                    f"leg-pass-{i}",
                    "legacy-pass-job",
                    build_number=i + 1,
                    created_at=f"2026-03-0{i + 1} 10:00:00",
                )
            # 2 modern passing builds (with test_entries)
            for i in range(2):
                jid = f"mod-pass-{i}"
                await _insert_build(
                    db,
                    jid,
                    "legacy-pass-job",
                    build_number=i + 3,
                    created_at=f"2026-04-0{i + 1} 10:00:00",
                )
                await _insert_test_entry(db, jid, test_name, "passed")
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="legacy-pass-job")
            assert res["failures"] == 0
            assert res["passes"] == 4
            assert res["total_runs"] == 4
            assert res["failure_rate"] == 0.0
            assert "legacy builds" in res["note"]

    async def test_get_test_history_legacy_pass_resets_consecutive_failures(
        self, setup_test_db
    ):
        """Completed legacy builds without failures interrupt consecutive_failures."""
        import aiosqlite

        test_name = "tests.legacy.TestStreak.test_legacy_pass_breaks"
        async with aiosqlite.connect(setup_test_db) as db:
            # Build 1 (legacy): failed
            await _insert_build(
                db,
                "ls-1",
                "ls-job",
                build_number=1,
                created_at="2026-03-01 10:00:00",
            )
            await _insert_failure(
                db,
                "ls-1",
                "ls-job",
                test_name,
                build_number=1,
                analyzed_at="2026-03-01 10:00:00",
            )
            # Build 2 (legacy): completed without failure -> inferred legacy pass
            await _insert_build(
                db,
                "ls-2",
                "ls-job",
                build_number=2,
                created_at="2026-03-02 10:00:00",
            )
            # Build 3 (modern): failed
            await _insert_build(
                db,
                "ls-3",
                "ls-job",
                build_number=3,
                created_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(db, "ls-3", test_name, "failed")
            await _insert_failure(
                db,
                "ls-3",
                "ls-job",
                test_name,
                build_number=3,
                analyzed_at="2026-04-01 10:00:00",
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="ls-job")
            assert res["failures"] == 2
            assert res["passes"] == 1
            assert res["total_runs"] == 3
            assert res["consecutive_failures"] == 1

    async def test_get_test_history_unscoped_mixed_legacy_and_modern_returns_none_rate(
        self, setup_test_db
    ):
        """Unscoped mixed legacy-failure + modern-pass history avoids mismatched rate."""
        import aiosqlite

        test_name = "tests.legacy.TestUnscoped.test_mixed"
        async with aiosqlite.connect(setup_test_db) as db:
            # 2 legacy builds (1 failed, 1 implicitly passed)
            await _insert_build(
                db,
                "um-leg-1",
                "um-job",
                build_number=1,
                created_at="2026-03-01 10:00:00",
            )
            await _insert_failure(
                db,
                "um-leg-1",
                "um-job",
                test_name,
                build_number=1,
                analyzed_at="2026-03-01 10:00:00",
            )
            await _insert_build(
                db,
                "um-leg-2",
                "um-job",
                build_number=2,
                created_at="2026-03-02 10:00:00",
            )
            # 2 modern passing builds
            for i in range(2):
                jid = f"um-mod-{i}"
                await _insert_build(
                    db,
                    jid,
                    "um-job",
                    build_number=i + 3,
                    created_at=f"2026-04-0{i + 1} 10:00:00",
                )
                await _insert_test_entry(db, jid, test_name, "passed")
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            unscoped = await storage.get_test_history(test_name)
            assert unscoped["failures"] == 1
            assert unscoped["passes"] is None
            assert unscoped["failure_rate"] is None
            assert unscoped["total_runs"] == 1
            assert "without job_name" in unscoped["note"]

            scoped = await storage.get_test_history(test_name, job_name="um-job")
            assert scoped["failures"] == 1
            assert scoped["passes"] == 3
            assert scoped["total_runs"] == 4
            assert scoped["failure_rate"] == 0.25

    async def test_get_test_history_stale_failure_history_does_not_override_test_entries(
        self, setup_test_db
    ):
        """Current test_entries pass/skip overrides stale failure_history rows for the same build."""
        import aiosqlite

        test_name = "tests.reanalyze.TestStale.test_now_passing"
        async with aiosqlite.connect(setup_test_db) as db:
            # Build 1: genuine failure
            await _insert_build(
                db,
                "stale-1",
                "stale-job",
                build_number=1,
                created_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(db, "stale-1", test_name, "failed")
            await _insert_failure(
                db,
                "stale-1",
                "stale-job",
                test_name,
                build_number=1,
                classification="PRODUCT BUG",
                analyzed_at="2026-04-01 10:00:00",
            )
            # Build 2: test_entries was replaced with 'passed' on re-analysis,
            # while a stale failure_history row remained.
            await _insert_build(
                db,
                "stale-2",
                "stale-job",
                build_number=2,
                created_at="2026-04-02 10:00:00",
            )
            await _insert_test_entry(db, "stale-2", test_name, "passed")
            await _insert_failure(
                db,
                "stale-2",
                "stale-job",
                test_name,
                build_number=2,
                classification="CODE ISSUE",
                analyzed_at="2026-04-02 10:00:00",
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="stale-job")
            assert res["failures"] == 1
            assert res["passes"] == 1
            assert res["total_runs"] == 2
            assert res["failure_rate"] == 0.5
            assert res["consecutive_failures"] == 0
            assert res["classifications"] == {"PRODUCT BUG": 1}
            assert [r["job_id"] for r in res["recent_runs"]] == ["stale-1"]

    async def test_get_test_history_child_build_number_scopes_superseding_test_entries(
        self, setup_test_db
    ):
        """A pass in child build #11 must not hide a failure_history failure in child build #10."""
        import aiosqlite

        test_name = "tests.child.TestScope.test_child_build_num"
        async with aiosqlite.connect(setup_test_db) as db:
            await _insert_build(
                db,
                "cb-1",
                "parent-cb",
                build_number=1,
                created_at="2026-04-01 10:00:00",
            )
            # Child build #10 failed (failure_history only)
            await _insert_failure(
                db,
                "cb-1",
                "parent-cb",
                test_name,
                child_job_name="child-a",
                child_build_number=10,
                classification="PRODUCT BUG",
                analyzed_at="2026-04-01 10:00:00",
            )
            # Child build #11 of the same child_job_name passed (test_entries)
            await _insert_test_entry(
                db,
                "cb-1",
                test_name,
                "passed",
                child_job_name="child-a",
                child_build_number=11,
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="child-a")
            assert res["failures"] == 1
            assert res["passes"] == 0
            assert res["total_runs"] == 1
            assert res["consecutive_failures"] == 1
            assert res["classifications"] == {"PRODUCT BUG": 1}
            assert [r["child_build_number"] for r in res["recent_runs"]] == [10]

    async def test_get_test_history_other_child_pass_does_not_hide_fh_only_child_failure(
        self, setup_test_db
    ):
        """A test_entries pass in child-pass must not mask a failure_history-only failure in child-fail."""
        import aiosqlite

        test_name = "tests.child.TestScope.test_other_child"
        async with aiosqlite.connect(setup_test_db) as db:
            await _insert_build(
                db,
                "oc-1",
                "parent-oc",
                build_number=1,
                created_at="2026-04-01 10:00:00",
            )
            await _insert_failure(
                db,
                "oc-1",
                "parent-oc",
                test_name,
                child_job_name="child-fail",
                child_build_number=10,
                classification="INFRASTRUCTURE",
                analyzed_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(
                db,
                "oc-1",
                test_name,
                "passed",
                child_job_name="child-pass",
                child_build_number=20,
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            parent_res = await storage.get_test_history(test_name, job_name="parent-oc")
            assert parent_res["failures"] == 1
            assert parent_res["passes"] == 0
            assert parent_res["total_runs"] == 1
            assert parent_res["failure_rate"] == 1.0
            assert parent_res["consecutive_failures"] == 1
            assert parent_res["classifications"] == {"INFRASTRUCTURE": 1}
            assert [r["child_job_name"] for r in parent_res["recent_runs"]] == [
                "child-fail"
            ]

            child_pass_res = await storage.get_test_history(
                test_name, job_name="child-pass"
            )
            assert child_pass_res["failures"] == 0
            assert child_pass_res["passes"] == 1
            assert child_pass_res["total_runs"] == 1
            assert child_pass_res["consecutive_failures"] == 0

    async def test_get_test_history_modern_empty_report_build_not_counted_as_pass(
        self, setup_test_db
    ):
        """Modern builds with zero test_entries (compile/infra failures) never count as passes or reset streaks."""
        import aiosqlite

        test_name = "tests.modern.TestEmpty.test_compile_break"
        async with aiosqlite.connect(setup_test_db) as db:
            # Build 1 (modern): failed with test_entries
            await _insert_build(
                db,
                "emp-1",
                "emp-job",
                build_number=1,
                created_at="2026-04-01 10:00:00",
            )
            await _insert_test_entry(db, "emp-1", test_name, "failed")
            await _insert_failure(
                db,
                "emp-1",
                "emp-job",
                test_name,
                build_number=1,
                analyzed_at="2026-04-01 10:00:00",
            )
            # Build 2 (modern): failed with test_entries
            await _insert_build(
                db,
                "emp-2",
                "emp-job",
                build_number=2,
                created_at="2026-04-02 10:00:00",
            )
            await _insert_test_entry(db, "emp-2", test_name, "failed")
            await _insert_failure(
                db,
                "emp-2",
                "emp-job",
                test_name,
                build_number=2,
                analyzed_at="2026-04-02 10:00:00",
            )
            # Build 3 (modern): compile/infra failure — completed with zero test_entries
            await _insert_build(
                db,
                "emp-3",
                "emp-job",
                build_number=3,
                created_at="2026-04-03 10:00:00",
            )
            await db.commit()

        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.get_test_history(test_name, job_name="emp-job")
            assert res["failures"] == 2
            assert res["passes"] == 0
            assert res["total_runs"] == 2
            assert res["failure_rate"] == 1.0
            assert res["consecutive_failures"] == 2

    async def test_test_entries_name_index_used_in_query_plan(self, setup_test_db):
        import aiosqlite

        async with aiosqlite.connect(setup_test_db) as db:
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
            indexes = {row[0] for row in await cursor.fetchall()}
            assert "idx_test_entries_name_job_status" in indexes
            assert "idx_test_entries_failed_name" in indexes

            # Seed 10,000 realistic rows (100 builds x 100 tests) so ANALYZE has
            # non-trivial selectivity statistics.
            build_rows = [
                (
                    f"idx-plan-{b}",
                    "",
                    "completed",
                    json.dumps({"job_name": f"job-{b % 5}", "failures": []}),
                    f"job-{b % 5}",
                )
                for b in range(100)
            ]
            await db.executemany(
                "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                " VALUES (?, ?, ?, ?, ?)",
                build_rows,
            )
            entry_rows = [
                (
                    f"idx-plan-{b}",
                    f"child-{b % 5}",
                    b + 1,
                    f"tests.suite.test_{t}",
                    1.0,
                    "failed" if (b + t) % 25 == 0 else "passed",
                )
                for b in range(100)
                for t in range(100)
            ]
            await db.executemany(
                "INSERT INTO test_entries"
                " (job_id, child_job_name, child_build_number, test_name, duration, status)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                entry_rows,
            )
            await db.execute("ANALYZE")
            await db.commit()

        def _assert_plans(plans: list[tuple[str, list[str]]], label: str) -> None:
            te_run_plans = [
                p
                for sql, p in plans
                if "FROM test_entries te" in sql and "has_failed" in sql
            ]
            assert te_run_plans, f"[{label}] Expected te_builds plans: {plans}"
            for plan in te_run_plans:
                assert any(
                    "idx_test_entries_name_job_status" in step for step in plan
                ), (label, plan)
                assert not any(
                    step in ("SCAN te", "SCAN test_entries", "SCAN r")
                    or step.startswith(("SCAN te ", "SCAN test_entries ", "SCAN r "))
                    for step in plan
                ), (label, plan)

            failed_typeahead_plans = [
                p
                for sql, p in plans
                if "FROM test_entries" in sql and "failure_count" in sql
            ]
            assert failed_typeahead_plans, (
                f"[{label}] Expected list_failed_test_names query plan: {plans}"
            )
            assert any(
                "idx_test_entries_failed_name" in step
                for step in failed_typeahead_plans[0]
            ), (label, failed_typeahead_plans[0])

        with _record_query_plans(setup_test_db) as plans_10k:
            await storage.get_test_history("tests.suite.test_1")
            await storage.get_test_history("tests.suite.test_1", job_name="child-1")
            await storage.list_failed_test_names("suite", limit=10)
        _assert_plans(plans_10k, "10k-rows")

        # Also simulate production scale (~1.3M test_entries rows, 50k failed rows)
        # in sqlite_stat1 to verify SQLite's cost-based planner keeps using the
        # covering index and partial typeahead index at million-row cardinality.
        async with aiosqlite.connect(setup_test_db) as db:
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
        import asyncio
        import os

        from starlette.testclient import TestClient

        from rootcoz.config import clear_settings_cache
        from rootcoz.main import app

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
            with TestClient(app) as client:
                yield client
            clear_settings_cache()

    @staticmethod
    async def _fetch_classification_and_audits(
        db_path: Path, classification_id: int, job_id: str
    ) -> tuple[dict, list[dict]]:
        import aiosqlite

        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            row_cur = await db.execute(
                "SELECT id, test_name, pattern, created_by, visible"
                " FROM test_classifications WHERE id = ?",
                (classification_id,),
            )
            row = await row_cur.fetchone()
            assert row is not None
            audit_cur = await db.execute(
                "SELECT actor, action, outcome, target_id, details"
                " FROM audit_events"
                " WHERE action = 'classification.override' AND target_id = ?"
                " ORDER BY id",
                (job_id,),
            )
            audits = [dict(r) for r in await audit_cur.fetchall()]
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
            "/api/auth/login",
            json={"username": username, "api_key": api_key},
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
        assert row["created_by"] == username
        assert row["created_by"] != storage.AI_SYSTEM_USERNAME
        assert row["visible"] == 1
        assert len(audits) == 1
        assert audits[0]["actor"] == username
        assert audits[0]["outcome"] == "success"

    @pytest.mark.asyncio
    async def test_bootstrap_admin_and_api_key_cannot_spoof_ai_source(
        self, classify_client, temp_db_path: Path
    ):
        """Bootstrap admin key and user API key sending source='ai' use human attribution and audit."""
        _, reviewer_key = await storage.create_user("api_alice", role="reviewer")
        cases = [
            (
                "Bearer test-admin-key-16chars",  # pragma: allowlist secret
                "admin",
                "job-spoof-bootstrap-admin",
            ),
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
            assert row["created_by"] == expected_actor
            assert row["visible"] == 1
            assert len(audits) == 1
            assert audits[0]["actor"] == expected_actor

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_admin", [False, True])
    async def test_chat_minted_session_cannot_spoof_ai_source(
        self, classify_client, temp_db_path: Path, is_admin: bool
    ):
        """Chat-minted sessions (is_ai_session=False) cannot forge rootcoz-ai attribution."""
        from rootcoz import main

        username = "chat_admin" if is_admin else "chat_reviewer"
        role = "admin" if is_admin else "reviewer"
        await storage.create_user(username, role=role)
        chat_auth_header = await main._create_ai_auth_header(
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
        assert row["created_by"] == username
        assert row["created_by"] != storage.AI_SYSTEM_USERNAME
        assert row["visible"] == 1
        assert len(audits) == 1
        assert audits[0]["actor"] == username

    @pytest.mark.asyncio
    async def test_analysis_ai_session_legitimate_and_human_source_paths(
        self, classify_client, temp_db_path: Path
    ):
        """Server-minted analysis session (is_ai_session=True) respects source='ai' vs source=''."""
        from rootcoz import main

        await storage.create_user("op_user", role="operator")
        ai_auth_header = await main._create_ai_auth_header(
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
                "reason": "Intermittent across recent builds",
                "job_id": ai_job_id,
                "source": "ai",
            },
        )
        assert resp_ai.status_code == 201, resp_ai.text
        row_ai, audits_ai = await self._fetch_classification_and_audits(
            temp_db_path, resp_ai.json()["id"], ai_job_id
        )
        assert row_ai["created_by"] == storage.AI_SYSTEM_USERNAME
        assert row_ai["visible"] == 0
        assert audits_ai == []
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
        assert row_human["created_by"] == "op_user"
        assert row_human["visible"] == 1
        assert len(audits_human) == 1
        assert audits_human[0]["actor"] == "op_user"

    def test_only_analysis_callers_mint_ai_sessions(self):
        """Guard: only the two analysis pipeline callers pass is_ai_session=True."""
        import inspect

        from rootcoz import main

        assert inspect.getsource(main).count("is_ai_session=True") == 2
