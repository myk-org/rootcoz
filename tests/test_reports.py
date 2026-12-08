"""Tests for reports API endpoints and storage functions."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from rootcoz import storage


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    """Set up a test database with the path patched."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


@pytest.fixture
async def populated_db(setup_test_db: Path):
    """DB with sample data for reports tests."""
    with patch.object(storage, "DB_PATH", setup_test_db):
        # Insert a completed result with result_json
        result_data = {
            "job_name": "test-job",
            "build_number": 42,
            "failures": [
                {
                    "test_name": "test_foo",
                    "error": "AssertionError",
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
        }
        await storage.save_result(
            job_id="job-1",
            jenkins_url="https://jenkins.example.com/job/test/1/",
            status="completed",
            result=result_data,
        )

        # Insert failure_history via direct SQL (populate_failure_history
        # takes a full result dict, but we just need one row for testing)
        async with storage._connect_db() as conn:
            await conn.execute(
                """INSERT INTO failure_history
                   (job_id, job_name, build_number, test_name,
                    error_message, error_signature, classification)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job-1",
                    "test-job",
                    42,
                    "test_foo",
                    "AssertionError",
                    "sig1",
                    "CODE ISSUE",
                ),
            )
            await conn.commit()

        # Insert a review
        async with storage._connect_db() as conn:
            await conn.execute(
                "INSERT INTO failure_reviews (job_id, test_name, reviewed, username) VALUES (?, ?, ?, ?)",
                ("job-1", "test_foo", 1, "tester"),
            )
            await conn.commit()

        # Insert a test_classification override.
        # job_name='' for top-level (non-pipeline) analyses, matching
        # fh.child_job_name default of ''.
        async with storage._connect_db() as conn:
            await conn.execute(
                """INSERT INTO test_classifications
                   (test_name, job_name, classification, original_classification,
                    created_by, job_id, visible)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    "test_foo",
                    "",
                    "PRODUCT BUG",
                    "CODE ISSUE",
                    "reviewer",
                    "job-1",
                    1,
                ),
            )
            await conn.commit()

        # Insert a comment with a GitHub issue link
        await storage.add_comment(
            job_id="job-1",
            test_name="test_foo",
            comment="GitHub Issue [GH-123]: [Fix the bug](https://github.com/org/repo/issues/123)",
            username="creator",
        )

        # Insert job metadata with labels for tag filtering
        await storage.set_job_metadata("tagged-job", labels=["nightly", "smoke"])

        # Insert a failed result with tags
        failed_result_data = {
            "job_name": "tagged-job",
            "build_number": 99,
            "tags": ["nightly", "smoke"],
            "failures": [
                {
                    "test_name": "test_bar",
                    "error": "TimeoutError",
                    "analysis": {"classification": "INFRASTRUCTURE"},
                }
            ],
        }
        await storage.save_result(
            job_id="job-2",
            jenkins_url="https://jenkins.example.com/job/test/2/",
            status="failed",
            result=failed_result_data,
        )

        yield setup_test_db


class TestReportTotals:
    @pytest.mark.asyncio
    async def test_empty_db(self, setup_test_db: Path):
        with patch.object(storage, "DB_PATH", setup_test_db):
            result = await storage.get_report_totals()
            assert result["total_jobs"] == 0
            assert result["total_failures"] == 0
            assert result["total_reviewed"] == 0
            assert result["jobs"] == []

    @pytest.mark.asyncio
    async def test_with_data(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_totals()
            assert result["total_jobs"] == 1
            assert result["total_failures"] == 1
            assert result["total_reviewed"] == 1
            assert len(result["jobs"]) == 1
            job = result["jobs"][0]
            assert job["job_name"] == "test-job"
            assert job["build_number"] == 42

    @pytest.mark.asyncio
    async def test_date_filter_excludes(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_totals(date_from="2099-01-01")
            assert result["total_jobs"] == 0

    @pytest.mark.asyncio
    async def test_team_filter(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_totals(team="nonexistent")
            assert result["total_jobs"] == 0

    @pytest.mark.asyncio
    async def test_status_filter(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            # Default (completed only)
            result = await storage.get_report_totals()
            assert result["total_jobs"] == 1

            # Explicit completed
            result = await storage.get_report_totals(status=["completed"])
            assert result["total_jobs"] == 1

            # Failed status
            result = await storage.get_report_totals(status=["failed"])
            assert result["total_jobs"] == 1
            assert result["jobs"][0]["job_name"] == "tagged-job"

            # Multi-status
            result = await storage.get_report_totals(status=["completed", "failed"])
            assert result["total_jobs"] == 2

            # Non-existent status
            result = await storage.get_report_totals(status=["running"])
            assert result["total_jobs"] == 0

    @pytest.mark.asyncio
    async def test_tags_filter(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            # Tags filter on failed job
            result = await storage.get_report_totals(
                status=["failed"], tags=["nightly"]
            )
            assert result["total_jobs"] == 1
            assert result["jobs"][0]["job_name"] == "tagged-job"

            # Non-matching tag
            result = await storage.get_report_totals(
                status=["failed"], tags=["nonexistent"]
            )
            assert result["total_jobs"] == 0

    @pytest.mark.asyncio
    async def test_review_status_filter(self, populated_db: Path):
        """review_status filters jobs by whether any test has been reviewed."""
        with patch.object(storage, "DB_PATH", populated_db):
            # 'reviewed' — only jobs with at least one reviewed test
            result = await storage.get_report_totals(review_status="reviewed")
            assert result["total_jobs"] == 1
            assert result["jobs"][0]["job_name"] == "test-job"
            assert result["jobs"][0]["reviewed_count"] > 0

            # 'not_reviewed' — only jobs with zero reviewed tests
            result = await storage.get_report_totals(
                review_status="not_reviewed",
                status=["completed", "failed"],
            )
            for job in result["jobs"]:
                assert job["reviewed_count"] == 0

            # empty/unknown — no filtering (all jobs)
            result = await storage.get_report_totals(review_status="")
            assert result["total_jobs"] == 1  # default status=completed

    @pytest.mark.asyncio
    async def test_review_status_with_multi_status(self, populated_db: Path):
        """review_status works with multi-status filter."""
        with patch.object(storage, "DB_PATH", populated_db):
            # Both statuses, reviewed filter
            result = await storage.get_report_totals(
                status=["completed", "failed"],
                review_status="reviewed",
            )
            assert result["total_jobs"] == 1
            assert result["jobs"][0]["job_name"] == "test-job"

            # Both statuses, not_reviewed filter
            result = await storage.get_report_totals(
                status=["completed", "failed"],
                review_status="not_reviewed",
            )
            # job-2 (tagged-job) has no reviews
            assert result["total_jobs"] == 1
            assert result["jobs"][0]["job_name"] == "tagged-job"

    @pytest.mark.asyncio
    async def test_not_reviewed_excludes_zero_failure_jobs_across_all_reports(
        self, populated_db: Path
    ):
        """Issue #695: review_status='not_reviewed' excludes 0-failure jobs across totals, overrides, and issues."""
        with patch.object(storage, "DB_PATH", populated_db):
            # Add an all-passed + skipped completed job (0 failures) and an issue comment on it
            await storage.save_result(
                job_id="job-zero-fail",
                jenkins_url="https://jenkins.example.com/job/green-job/1/",
                status="completed",
                result={
                    "job_name": "green-job",
                    "build_number": 101,
                    "passed_count": 12,
                    "skipped_count": 3,
                    "failures": [],
                },
            )
            await storage.add_comment(
                job_id="job-zero-fail",
                test_name="green_note",
                comment="GitHub Issue [GH-999]: [Note on green run](https://github.com/org/repo/issues/999)",
                username="creator",
            )
            # Also add an issue comment on job-2 (unreviewed failing job)
            await storage.add_comment(
                job_id="job-2",
                test_name="test_bar",
                comment="GitHub Issue [GH-222]: [Real failure bug](https://github.com/org/repo/issues/222)",
                username="creator",
            )

            # 1. get_report_totals: excludes job-zero-fail (0 failures) and job-1 (reviewed), keeps job-2
            totals = await storage.get_report_totals(
                review_status="not_reviewed",
                status=["completed", "failed"],
            )
            assert totals["total_jobs"] == 1
            assert [j["job_id"] for j in totals["jobs"]] == ["job-2"]
            assert totals["jobs"][0]["job_name"] == "tagged-job"

            # 2. get_report_classification_overrides (optional_inner): joins results cleanly without SQL error
            overrides = await storage.get_report_classification_overrides(
                review_status="not_reviewed"
            )
            assert overrides["total"] == 0
            assert overrides["total_reviewed"] == 0
            assert overrides["details"] == []

            # 3. get_report_issues_created (left_or_inner -> inner JOIN): includes job-2 issue, excludes job-zero-fail
            issues = await storage.get_report_issues_created(
                review_status="not_reviewed"
            )
            assert issues["total"] == 1
            assert [i["job_id"] for i in issues["issues"]] == ["job-2"]
            assert (
                issues["issues"][0]["url"] == "https://github.com/org/repo/issues/222"
            )

    @pytest.mark.asyncio
    async def test_review_status_progress_filters_parity_across_all_reports(
        self, setup_test_db: Path
    ):
        """Issue #746: partially_reviewed, has_unreviewed, and fully_reviewed parity across all 3 report queries."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            jobs: list[tuple[str, dict[str, Any]]] = [
                (
                    "rep-zero",
                    {
                        "job_name": "rep-zero-job",
                        "build_number": 1,
                        "passed_count": 5,
                        "failures": [],
                    },
                ),
                (
                    "rep-unrev",
                    {
                        "job_name": "rep-unrev-job",
                        "build_number": 2,
                        "failures": [
                            {"test_name": "t1"},
                            {"test_name": "t2"},
                            {"test_name": "t3"},
                        ],
                    },
                ),
                (
                    "rep-partial",
                    {
                        "job_name": "rep-partial-job",
                        "build_number": 3,
                        "failures": [
                            {"test_name": "t1"},
                            {"test_name": "t2"},
                            {"test_name": "t3"},
                        ],
                    },
                ),
                (
                    "rep-full",
                    {
                        "job_name": "rep-full-job",
                        "build_number": 4,
                        "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                    },
                ),
            ]
            for jid, payload in jobs:
                await storage.save_result(
                    job_id=jid,
                    jenkins_url=f"https://jenkins.example.com/job/{payload['job_name']}/{payload['build_number']}/",
                    status="completed",
                    result=payload,
                )
                await storage.add_comment(
                    job_id=jid,
                    test_name="t1",
                    comment=(
                        f"GitHub Issue [GH-{payload['build_number']}]: "
                        f"[Bug {jid}](https://github.com/org/repo/issues/{payload['build_number']})"
                    ),
                    username="creator",
                )

            async with storage._connect_db() as conn:
                # Reviews: rep-partial (1/3), rep-full (2/2)
                for jid, tname in (
                    ("rep-partial", "t1"),
                    ("rep-full", "t1"),
                    ("rep-full", "t2"),
                ):
                    await conn.execute(
                        "INSERT INTO failure_reviews (job_id, test_name, reviewed, username)"
                        " VALUES (?, ?, 1, 'reviewer')",
                        (jid, tname),
                    )
                # Populate full failure_history for failing jobs + classification override on every job
                for jid, payload in jobs:
                    for failure in payload.get("failures", []):
                        await conn.execute(
                            "INSERT INTO failure_history"
                            " (job_id, job_name, build_number, test_name, classification)"
                            " VALUES (?, ?, ?, ?, 'CODE ISSUE')",
                            (
                                jid,
                                payload["job_name"],
                                payload["build_number"],
                                failure["test_name"],
                            ),
                        )
                    await conn.execute(
                        "INSERT INTO test_classifications"
                        " (test_name, job_name, classification, original_classification,"
                        " created_by, job_id, visible)"
                        " VALUES ('t1', '', 'PRODUCT BUG', 'CODE ISSUE', 'reviewer', ?, 1)",
                        (jid,),
                    )
                await conn.commit()

            expected_by_status = {
                "partially_reviewed": {"rep-partial"},
                "has_unreviewed": {"rep-unrev", "rep-partial"},
                "fully_reviewed": {"rep-full"},
                "not_reviewed": {"rep-unrev"},
                "reviewed": {"rep-partial", "rep-full"},
            }
            # get_report_classification_overrides only counts reviewed tests (failure_reviews.reviewed = 1),
            # so unreviewed-only jobs (rep-unrev) cannot appear in overrides details.
            expected_overrides_by_status = {
                "partially_reviewed": {"rep-partial"},
                "has_unreviewed": {"rep-partial"},
                "fully_reviewed": {"rep-full"},
                "not_reviewed": set(),
                "reviewed": {"rep-partial", "rep-full"},
            }

            expected_totals_counts = {
                "partially_reviewed": (3, 1),
                "has_unreviewed": (6, 1),
                "fully_reviewed": (2, 2),
                "not_reviewed": (3, 0),
                "reviewed": (5, 3),
            }

            for review_status, expected_ids in expected_by_status.items():
                totals = await storage.get_report_totals(review_status=review_status)
                assert {j["job_id"] for j in totals["jobs"]} == expected_ids, (
                    "totals",
                    review_status,
                )
                assert totals["total_jobs"] == len(expected_ids), review_status
                exp_fails, exp_revs = expected_totals_counts[review_status]
                assert totals["total_failures"] == exp_fails, review_status
                assert totals["total_reviewed"] == exp_revs, review_status

                overrides = await storage.get_report_classification_overrides(
                    review_status=review_status
                )
                expected_override_ids = expected_overrides_by_status[review_status]
                assert {
                    d["job_id"] for d in overrides["details"]
                } == expected_override_ids, ("overrides", review_status)
                assert overrides["total"] == len(expected_override_ids), review_status

                issues = await storage.get_report_issues_created(
                    review_status=review_status
                )
                assert {i["job_id"] for i in issues["issues"]} == expected_ids, (
                    "issues",
                    review_status,
                )
                assert issues["total"] == len(expected_ids), review_status

    @pytest.mark.asyncio
    async def test_report_totals_failure_and_reviewed_counts_without_failure_history(
        self, setup_test_db: Path
    ) -> None:
        """Reports totals match progress filters even when failure_history has no rows."""
        pad = "p" * 2048
        with patch.object(storage, "DB_PATH", setup_test_db):
            # 1. Submitted (ingest-only) v3 compressed BLOB: no failure_history, 2 failed test_entries,
            #    1 matching review (t1) + 1 stale review (t_stale) -> failure_count=2, reviewed_count=1
            submitted_payload = {
                "job_name": "submitted-no-fh",
                "build_number": 1,
                "analysis_state": "submitted",
                "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                "pad": pad,
            }
            await storage.save_result(
                job_id="rep-submitted-te",
                status="completed",
                result=submitted_payload,
            )

            # 2. Inline TEXT run (e.g. history-write failure): no failure_history, 2 failures (top + child),
            #    1 valid child review + 1 stale review -> failure_count=2, reviewed_count=1
            inline_text_payload = {
                "job_name": "text-no-fh",
                "build_number": 2,
                "failures": [{"test_name": "top1"}],
                "child_job_analyses": [
                    {
                        "job_name": "child-x",
                        "build_number": 7,
                        "failures": [{"test_name": "c1"}],
                    }
                ],
            }

            # 3. Pending legacy v2 BLOB: no failure_history, stale failure_count=0, 2 failed test_entries, 0 reviews
            legacy_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "legacy-v2-te",
                        "build_number": 3,
                        "failures": [{"test_name": "l1"}, {"test_name": "l2"}],
                        "pad": pad,
                    }
                )
            )
            assert isinstance(legacy_blob, bytes)

            async with storage._connect_db() as conn:
                await conn.execute(
                    "UPDATE results SET created_at = '2026-03-03T10:00:00'"
                    " WHERE job_id = 'rep-submitted-te'"
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, build_number, status, result_json,"
                    " failure_count, passed_count, denorm_version, created_at)"
                    " VALUES ('rep-text-no-fh', 'text-no-fh', 2, 'completed', ?, 0, 0, 2, '2026-03-02T10:00:00')",
                    (json.dumps(inline_text_payload),),
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, build_number, status, result_json,"
                    " failure_count, passed_count, denorm_version, created_at)"
                    " VALUES ('rep-legacy-v2-te', 'legacy-v2-te', 3, 'completed', ?, 0, 0, 2, '2026-03-01T10:00:00')",
                    (legacy_blob,),
                )
                for jid, tnames in (
                    ("rep-submitted-te", ("t1", "t2")),
                    ("rep-legacy-v2-te", ("l1", "l2")),
                ):
                    for tname in tnames:
                        await conn.execute(
                            "INSERT INTO test_entries (job_id, test_name, status)"
                            " VALUES (?, ?, 'failed')",
                            (jid, tname),
                        )
                await conn.executemany(
                    "INSERT INTO failure_reviews"
                    " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                    " VALUES (?, ?, ?, ?, 1, 'reviewer')",
                    [
                        ("rep-submitted-te", "t1", "", 0),
                        ("rep-submitted-te", "t_stale", "", 0),
                        ("rep-text-no-fh", "c1", "child-x", 7),
                        ("rep-text-no-fh", "t_stale", "", 0),
                    ],
                )
                await conn.commit()

            totals = await storage.get_report_totals(
                review_status="has_unreviewed", limit=0
            )
            assert totals["total_jobs"] == 3
            assert totals["total_failures"] == 6
            assert totals["total_reviewed"] == 2
            by_id = {
                j["job_id"]: (j["failure_count"], j["reviewed_count"])
                for j in totals["jobs"]
            }
            assert by_id == {
                "rep-submitted-te": (2, 1),
                "rep-text-no-fh": (2, 1),
                "rep-legacy-v2-te": (2, 0),
            }

            # Paginated (limit=1, off-page pending legacy v2 BLOB): aggregate total_failures still equals 6
            paged = await storage.get_report_totals(
                review_status="has_unreviewed", limit=1, offset=0
            )
            assert paged["total_jobs"] == 3
            assert paged["total_failures"] == 6
            assert paged["total_reviewed"] == 2
            assert len(paged["jobs"]) == 1
            assert paged["jobs"][0]["job_id"] == "rep-submitted-te"
            assert paged["jobs"][0]["failure_count"] == 2
            assert paged["jobs"][0]["reviewed_count"] == 1

    @pytest.mark.asyncio
    async def test_report_totals_page_independent_for_unfiltered_and_reviewed(
        self, setup_test_db: Path
    ) -> None:
        """Unfiltered and review_status=reviewed totals must never shift across pages (13c7ccf9)."""
        pad = "p" * 2048
        with patch.object(storage, "DB_PATH", setup_test_db):
            submitted_payload = {
                "job_name": "page-submitted",
                "build_number": 1,
                "analysis_state": "submitted",
                "failures": [{"test_name": "s1"}, {"test_name": "s2"}],
                "pad": pad,
            }
            await storage.save_result(
                job_id="page-job-1", status="completed", result=submitted_payload
            )
            inline_text_payload = {
                "job_name": "page-text",
                "build_number": 2,
                "failures": [{"test_name": "tx1"}],
            }
            legacy_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "page-legacy-v2",
                        "build_number": 3,
                        "failures": [{"test_name": "lg1"}, {"test_name": "lg2"}],
                        "pad": pad,
                    }
                )
            )
            assert isinstance(legacy_blob, bytes)

            async with storage._connect_db() as conn:
                await conn.execute(
                    "UPDATE results SET created_at = '2026-03-03T10:00:00'"
                    " WHERE job_id = 'page-job-1'"
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, build_number, status, result_json,"
                    " failure_count, passed_count, denorm_version, created_at)"
                    " VALUES ('page-job-2', 'page-text', 2, 'completed', ?, 0, 0, 2, '2026-03-02T10:00:00')",
                    (json.dumps(inline_text_payload),),
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, build_number, status, result_json,"
                    " failure_count, passed_count, denorm_version, created_at)"
                    " VALUES ('page-job-3', 'page-legacy-v2', 3, 'completed', ?, 0, 0, 2, '2026-03-01T10:00:00')",
                    (legacy_blob,),
                )
                for jid, tnames in (
                    ("page-job-1", ("s1", "s2")),
                    ("page-job-3", ("lg1", "lg2")),
                ):
                    for tname in tnames:
                        await conn.execute(
                            "INSERT INTO test_entries (job_id, test_name, status)"
                            " VALUES (?, ?, 'failed')",
                            (jid, tname),
                        )
                await conn.executemany(
                    "INSERT INTO failure_reviews"
                    " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                    " VALUES (?, ?, '', 0, 1, 'alice')",
                    [
                        ("page-job-1", "s1"),
                        ("page-job-2", "tx1"),
                        ("page-job-3", "lg1"),
                    ],
                )
                await conn.commit()

            for review_status in ("", "reviewed"):
                unpaged = await storage.get_report_totals(
                    review_status=review_status, limit=0
                )
                assert unpaged["total_jobs"] == 3
                assert unpaged["total_failures"] == 5
                assert unpaged["total_reviewed"] == 3

                for offset, expected_job in enumerate(
                    ("page-job-1", "page-job-2", "page-job-3")
                ):
                    page = await storage.get_report_totals(
                        review_status=review_status, limit=1, offset=offset
                    )
                    assert page["total_jobs"] == 3, (review_status, offset)
                    assert page["total_failures"] == 5, (review_status, offset)
                    assert page["total_reviewed"] == 3, (review_status, offset)
                    assert [j["job_id"] for j in page["jobs"]] == [expected_job]

    @pytest.mark.asyncio
    async def test_report_totals_stale_failure_history_does_not_inflate_reviewed_count(
        self, setup_test_db: Path
    ) -> None:
        """Stale failure_history on compressed BLOBs must not hide unreviewed runs (e336ebf2)."""
        pad = "p" * 2048
        with patch.object(storage, "DB_PATH", setup_test_db):
            # 1. Re-analyzed v3 BLOB: reviewed t1 replaced by unreviewed t2, but stale failure_history keeps t1
            replaced_payload = {
                "job_name": "stale-fh-job",
                "build_number": 1,
                "failures": [{"test_name": "t2"}],
                "pad": pad,
            }
            await storage.save_result(
                job_id="rep-stale-fh", status="completed", result=replaced_payload
            )

            # 2. Fresh mixed JUnit + console v3 BLOB: t1 in test_entries, t1 + console_err in failure_history, both reviewed
            mixed_payload = {
                "job_name": "mixed-fresh-fh-job",
                "build_number": 2,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "Console log failure"},
                ],
                "pad": pad,
            }
            await storage.save_result(
                job_id="rep-mixed-fresh-fh", status="completed", result=mixed_payload
            )
            await storage.populate_failure_history("rep-mixed-fresh-fh", mixed_payload)

            async with storage._connect_db() as conn:
                await conn.execute(
                    "INSERT INTO failure_history"
                    " (job_id, job_name, build_number, test_name, error_signature)"
                    " VALUES ('rep-stale-fh', 'stale-fh-job', 1, 't1', 'sig_old')"
                )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status)"
                    " VALUES ('rep-stale-fh', 't2', 'failed')"
                )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status)"
                    " VALUES ('rep-mixed-fresh-fh', 't1', 'failed')"
                )
                await conn.executemany(
                    "INSERT INTO failure_reviews"
                    " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                    " VALUES (?, ?, '', 0, 1, 'alice')",
                    [
                        ("rep-stale-fh", "t1"),
                        ("rep-mixed-fresh-fh", "t1"),
                        ("rep-mixed-fresh-fh", "Console log failure"),
                    ],
                )
                await conn.commit()

            unfiltered = await storage.get_report_totals(limit=0)
            by_id = {
                j["job_id"]: (j["failure_count"], j["reviewed_count"])
                for j in unfiltered["jobs"]
            }
            assert by_id == {
                "rep-stale-fh": (1, 0),
                "rep-mixed-fresh-fh": (2, 2),
            }
            assert unfiltered["total_failures"] == 3
            assert unfiltered["total_reviewed"] == 2

            has_unrev = await storage.get_report_totals(
                review_status="has_unreviewed", limit=0
            )
            assert [j["job_id"] for j in has_unrev["jobs"]] == ["rep-stale-fh"]
            assert has_unrev["total_failures"] == 1
            assert has_unrev["total_reviewed"] == 0

            fully_rev = await storage.get_report_totals(
                review_status="fully_reviewed", limit=0
            )
            assert [j["job_id"] for j in fully_rev["jobs"]] == ["rep-mixed-fresh-fh"]
            assert fully_rev["total_failures"] == 2
            assert fully_rev["total_reviewed"] == 2

    @pytest.mark.asyncio
    async def test_report_totals_nested_pipeline_reviewed_console_descendant(
        self, setup_test_db: Path
    ) -> None:
        """Reviewed console-only leaf in a nested Jenkins pipeline counts as reviewed (8c9eabc7)."""
        pad = "p" * 2048
        with patch.object(storage, "DB_PATH", setup_test_db):
            nested_payload = {
                "job_name": "nested-pipeline",
                "build_number": 42,
                "failures": [],
                "child_job_analyses": [
                    {
                        "job_name": "mid-stage",
                        "build_number": 100,
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "leaf-console",
                                "build_number": 200,
                                "failures": [{"test_name": "leaf-console#200"}],
                            }
                        ],
                    }
                ],
                "pad": pad,
            }
            await storage.save_result(
                job_id="rep-nested-console",
                status="completed",
                result=nested_payload,
            )
            await storage.populate_failure_history("rep-nested-console", nested_payload)
            await storage.replace_job_test_entries(
                "rep-nested-console",
                [],
                [
                    (
                        "mid-stage",
                        100,
                        [
                            {
                                "test_name": "test_mid_junit_fail",
                                "duration": 1.2,
                                "status": "failed",
                            }
                        ],
                    )
                ],
            )
            async with storage._connect_db() as conn:
                await conn.execute(
                    "INSERT INTO failure_reviews"
                    " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                    " VALUES ('rep-nested-console', 'leaf-console#200', 'leaf-console', 200, 1, 'alice')"
                )
                await conn.commit()

            unfiltered = await storage.get_report_totals(limit=0)
            assert unfiltered["total_jobs"] == 1
            assert unfiltered["total_failures"] == 1
            assert unfiltered["total_reviewed"] == 1
            assert unfiltered["jobs"][0]["reviewed_count"] == 1

            fully_rev = await storage.get_report_totals(
                review_status="fully_reviewed", limit=0
            )
            assert [j["job_id"] for j in fully_rev["jobs"]] == ["rep-nested-console"]
            assert fully_rev["total_reviewed"] == 1

            has_unrev = await storage.get_report_totals(
                review_status="has_unreviewed", limit=0
            )
            assert has_unrev["jobs"] == []
            assert has_unrev["total_jobs"] == 0

    @pytest.mark.asyncio
    async def test_reviewed_counts_and_breakdown_group_by_job_without_quadratic_rescan(
        self, setup_test_db: Path
    ) -> None:
        """_count_reviewed_tests and _get_analyzed_reviewed_breakdown filter per job_id once (no quadratic rescan)."""
        from rootcoz.job_filters import JobFilters

        pad = "p" * 2048
        with patch.object(storage, "DB_PATH", setup_test_db):
            # Job 1: fully_reviewed (15 failures, all 15 reviewed: 10 human + 5 auto)
            full_failures = [{"test_name": f"full_t_{i}"} for i in range(15)]
            full_payload = {
                "job_name": "job-full-many",
                "build_number": 10,
                "failures": full_failures,
                "pad": pad,
            }
            await storage.save_result(
                job_id="perf-full", status="completed", result=full_payload
            )
            await storage.populate_failure_history("perf-full", full_payload)

            # Job 2: partially_reviewed (10 failures, 6 reviewed: 4 human + 2 auto, 2 old-date + 4 recent-date)
            part_failures = [{"test_name": f"part_t_{i}"} for i in range(10)]
            part_payload = {
                "job_name": "job-part-many",
                "build_number": 11,
                "failures": part_failures,
                "pad": pad,
            }
            await storage.save_result(
                job_id="perf-part", status="completed", result=part_payload
            )
            await storage.populate_failure_history("perf-part", part_payload)

            async with storage._connect_db() as conn:
                for i in range(15):
                    user = storage.AI_SYSTEM_USERNAME if i < 5 else "alice"
                    await conn.execute(
                        "INSERT INTO failure_reviews"
                        " (job_id, test_name, reviewed, username, updated_at)"
                        " VALUES ('perf-full', ?, 1, ?, '2026-03-10 12:00:00')",
                        (f"full_t_{i}", user),
                    )
                for i in range(6):
                    user = storage.AI_SYSTEM_USERNAME if i < 2 else "bob"
                    ts = "2026-01-05 12:00:00" if i < 2 else "2026-03-10 12:00:00"
                    await conn.execute(
                        "INSERT INTO failure_reviews"
                        " (job_id, test_name, reviewed, username, updated_at)"
                        " VALUES ('perf-part', ?, 1, ?, ?)",
                        (f"part_t_{i}", user, ts),
                    )
                await conn.commit()

            # Verify exact counts & breakdown across review_status and date filters
            async with storage._connect_db() as db:
                full_flt = JobFilters(review_status="fully_reviewed")
                assert await storage._count_reviewed_tests(db, filters=full_flt) == 15
                full_bd = await storage._get_analyzed_reviewed_breakdown(
                    db, filters=full_flt
                )
                assert full_bd["auto_reviewed"] == 5
                assert full_bd["human_reviewed"] == 10

                part_flt = JobFilters(review_status="partially_reviewed")
                assert await storage._count_reviewed_tests(db, filters=part_flt) == 6
                part_bd = await storage._get_analyzed_reviewed_breakdown(
                    db, filters=part_flt
                )
                assert part_bd["auto_reviewed"] == 2
                assert part_bd["human_reviewed"] == 4

                # Date filter narrows counted reviews while preserving job-level progress status
                part_recent_flt = JobFilters(
                    review_status="partially_reviewed",
                    date_from="2026-03-01",
                )
                assert (
                    await storage._count_reviewed_tests(db, filters=part_recent_flt)
                    == 4
                )
                part_recent_bd = await storage._get_analyzed_reviewed_breakdown(
                    db, filters=part_recent_flt
                )
                assert part_recent_bd["auto_reviewed"] == 0
                assert part_recent_bd["human_reviewed"] == 4

                # Verify EXPLAIN QUERY PLAN groups/materializes by job_id before correlated review_status evaluation
                captured: list[tuple[str, Any]] = []
                orig_execute = db.execute

                async def _spy_execute(sql: str, parameters: Any = ()):
                    if "FROM failure_reviews" in sql and "GROUP BY fr.job_id" in sql:
                        captured.append((sql, parameters))
                    return await orig_execute(sql, parameters)

                db.execute = _spy_execute  # type: ignore[method-assign]
                try:
                    assert (
                        await storage._count_reviewed_tests(db, filters=full_flt) == 15
                    )
                    bd = await storage._get_analyzed_reviewed_breakdown(
                        db, filters=full_flt
                    )
                    assert bd["human_reviewed"] == 10
                finally:
                    db.execute = orig_execute  # type: ignore[method-assign]

                # Expect 3 queries: _count_reviewed_tests, breakdown counts_cursor, breakdown human_cursor
                assert len(captured) == 3, len(captured)
                for idx, (sql, params) in enumerate(captured):
                    plan_rows = await (
                        await db.execute(f"EXPLAIN QUERY PLAN {sql}", params)
                    ).fetchall()
                    plan_text = "\n".join(row["detail"] for row in plan_rows)
                    assert (
                        "CO-ROUTINE per_job" in plan_text
                        or "MATERIALIZE per_job" in plan_text
                    ), (idx, plan_text)
                    assert "SCAN per_job" in plan_text, (idx, plan_text)
                    if idx == 2:
                        assert "MATERIALIZE matching_jobs" in plan_text, plan_text

    @pytest.mark.asyncio
    async def test_report_totals_new_child_scope_failure_and_large_pipeline_perf(
        self, setup_test_db: Path
    ) -> None:
        """Reports catch stale child-scope history and stay fast on off-page large pipelines (1b1b3474, c984cea9)."""
        pad = "p" * 2048
        with patch.object(storage, "DB_PATH", setup_test_db):
            # 1. Re-analyzed job: reviewed child-a#10 replaced by unreviewed child-b#20,
            #    stale failure_history still holds child-a#10 (equal failure_count=1).
            swapped_payload = {
                "job_name": "rep-child-swap",
                "build_number": 1,
                "failures": [],
                "child_job_analyses": [
                    {
                        "job_name": "child-b",
                        "build_number": 20,
                        "failures": [{"test_name": "t_new_b"}],
                    }
                ],
                "pad": pad,
            }
            await storage.save_result(
                job_id="rep-child-swap", status="completed", result=swapped_payload
            )

            # 2. Five large healthy nested pipelines (each 500 intermediate failed
            #    test_entries absent from failure_history + 500 reviewed leaf failures).
            for idx in range(5):
                jid = f"rep-large-pipe-{idx}"
                payload = {
                    "job_name": f"rep-top-pipe-{idx}",
                    "build_number": 10 + idx,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "mid-stage",
                            "build_number": 100 + idx,
                            "failures": [],
                            "failed_children": [
                                {
                                    "job_name": "leaf-console",
                                    "build_number": 200 + idx,
                                    "failures": [
                                        {"test_name": f"leaf_f_{k}"} for k in range(500)
                                    ],
                                }
                            ],
                        }
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    job_id=jid, status="completed", result=payload
                )
                await storage.populate_failure_history(jid, payload)
                await storage.replace_job_test_entries(
                    jid,
                    [],
                    [
                        (
                            "mid-stage",
                            100 + idx,
                            [
                                {
                                    "test_name": f"mid_f_{k}",
                                    "duration": 0.1,
                                    "status": "failed",
                                }
                                for k in range(500)
                            ],
                        )
                    ],
                )

            async with storage._connect_db() as conn:
                await conn.execute(
                    "INSERT INTO failure_history"
                    " (job_id, job_name, build_number, test_name,"
                    " child_job_name, child_build_number, error_signature)"
                    " VALUES ('rep-child-swap', 'rep-child-swap', 1, 't_old_a', 'child-a', 10, 'sig_old')"
                )
                await conn.execute(
                    "INSERT INTO test_entries"
                    " (job_id, child_job_name, child_build_number, test_name, status)"
                    " VALUES ('rep-child-swap', 'child-b', 20, 't_new_b', 'failed')"
                )
                reviews = [("rep-child-swap", "t_old_a", "child-a", 10)] + [
                    (f"rep-large-pipe-{idx}", f"leaf_f_{k}", "leaf-console", 200 + idx)
                    for idx in range(5)
                    for k in range(500)
                ]
                await conn.executemany(
                    "INSERT INTO failure_reviews"
                    " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                    " VALUES (?, ?, ?, ?, 1, 'alice')",
                    reviews,
                )
                await conn.commit()

            # Paginated request (4 of the 5 large pipelines are off-page) must stay fast & exact
            t0 = time.perf_counter()
            paged = await storage.get_report_totals(limit=1, offset=0)
            elapsed = time.perf_counter() - t0
            assert paged["total_jobs"] == 6
            assert paged["total_failures"] == 2501
            assert paged["total_reviewed"] == 2500
            assert elapsed < 1.0, (
                f"Expected sub-second report totals, got {elapsed:.3f}s"
            )

            has_unrev = await storage.get_report_totals(
                review_status="has_unreviewed", limit=0
            )
            assert [j["job_id"] for j in has_unrev["jobs"]] == ["rep-child-swap"]
            assert has_unrev["total_failures"] == 1
            assert has_unrev["total_reviewed"] == 0

            fully_rev = await storage.get_report_totals(
                review_status="fully_reviewed", limit=0
            )
            assert {j["job_id"] for j in fully_rev["jobs"]} == {
                f"rep-large-pipe-{idx}" for idx in range(5)
            }
            assert fully_rev["total_failures"] == 2500
            assert fully_rev["total_reviewed"] == 2500

    @pytest.mark.asyncio
    async def test_reprocessed_compressed_mixed_run_keeps_console_and_junit_reviews_in_reports(
        self, setup_test_db: Path
    ):
        """Reprocessing a compressed BLOB run with both a reviewed console failure
        and a reviewed JUnit failure keeps 2/2 reviewed in Reports even if the
        pre-save failure_history rewrite fails (88d5d121)."""
        from rootcoz import main as main_mod

        pad = "z" * 2048
        with patch.object(storage, "DB_PATH", setup_test_db):
            mixed_payload = {
                "job_name": "rep-mixed-reprocess",
                "build_number": 9,
                "failures": [
                    {"test_name": "t_junit"},
                    {"test_name": "Console log failure"},
                ],
                "pad": pad,
            }
            await storage.save_result(
                job_id="rep-mixed-reprocess",
                status="completed",
                result=mixed_payload,
            )
            await storage.populate_failure_history("rep-mixed-reprocess", mixed_payload)
            await storage.replace_job_test_entries(
                "rep-mixed-reprocess",
                [{"test_name": "t_junit", "duration": 1.0, "status": "failed"}],
                [],
            )
            async with storage._connect_db() as conn:
                await conn.executemany(
                    "INSERT INTO failure_reviews"
                    " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                    " VALUES ('rep-mixed-reprocess', ?, '', 0, 1, 'alice')",
                    [("t_junit",), ("Console log failure",)],
                )
                await conn.commit()

            with patch.object(
                main_mod,
                "populate_failure_history",
                side_effect=RuntimeError("simulated rewrite failure"),
            ):
                fh_synced = await main_mod._try_populate_failure_history(
                    "rep-mixed-reprocess", mixed_payload
                )
            assert fh_synced is False
            await storage.update_status(
                "rep-mixed-reprocess",
                "completed",
                mixed_payload,
                sync_failure_history=not fh_synced,
            )

            unfiltered = await storage.get_report_totals(limit=0)
            assert unfiltered["total_failures"] == 2
            assert unfiltered["total_reviewed"] == 2
            assert [(j["job_id"], j["reviewed_count"]) for j in unfiltered["jobs"]] == [
                ("rep-mixed-reprocess", 2)
            ]

            fully_rev = await storage.get_report_totals(
                review_status="fully_reviewed", limit=0
            )
            assert [j["job_id"] for j in fully_rev["jobs"]] == ["rep-mixed-reprocess"]

            has_unrev = await storage.get_report_totals(
                review_status="has_unreviewed", limit=0
            )
            assert has_unrev["jobs"] == []


class TestReportOverrides:
    @pytest.mark.asyncio
    async def test_empty_db(self, setup_test_db: Path):
        with patch.object(storage, "DB_PATH", setup_test_db):
            result = await storage.get_report_classification_overrides()
            assert result["total"] == 0
            assert result["groups"] == []
            assert result["details"] == []
            assert result["human_reviewed"] == 0
            assert result["auto_reviewed"] == 0
            assert result["human_ai_accuracy_pct"] == 0
            assert result["reviewed_groups"] == 0
            assert result["overridden_groups"] == 0
            assert result["group_accuracy_pct"] == 0

    @pytest.mark.asyncio
    async def test_with_data(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_classification_overrides()
            assert result["total"] >= 1
            assert len(result["groups"]) >= 1
            detail = result["details"][0]
            assert detail["test_name"] == "test_foo"
            assert detail["from_classification"] == "CODE ISSUE"
            assert detail["to_classification"] == "PRODUCT BUG"
            assert detail["overridden_by"] == "reviewer"

    @pytest.mark.asyncio
    async def test_ai_accuracy(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_classification_overrides()
            # 1 reviewed test, 1 override → ai_correct = 0
            assert "total_reviewed" in result
            assert result["total_reviewed"] >= 1
            assert "ai_correct" in result
            assert "ai_accuracy_pct" in result
            assert result["ai_accuracy_pct"] >= 0
            assert result["ai_accuracy_pct"] <= 100

    @pytest.mark.asyncio
    async def test_accuracy_denominator_honours_submitters(self, populated_db: Path):
        """The reviewed-test count uses the same job filters as the details.

        Otherwise a submitter filter narrows the overrides but leaves
        ``ai_accuracy_pct`` dividing by reviewed tests from every job.
        """
        with patch.object(storage, "DB_PATH", populated_db):
            baseline = await storage.get_report_classification_overrides()
            assert baseline["total_reviewed"] >= 1

            filtered = await storage.get_report_classification_overrides(
                submitters={"nobody-by-that-name"}
            )
            assert filtered["total"] == 0
            assert filtered["total_reviewed"] == 0

    @pytest.mark.asyncio
    async def test_same_classification_excluded(self, populated_db: Path):
        """Overrides where AI classification == user classification are excluded."""
        with patch.object(storage, "DB_PATH", populated_db):
            # Add a same→same classification (user confirms AI's choice)
            async with storage._connect_db() as conn:
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        created_by, job_id, visible)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        "test_foo",
                        "",
                        "CODE ISSUE",
                        "CODE ISSUE",
                        "confirmer",
                        "job-1",
                        1,
                    ),
                )
                await conn.commit()
            result = await storage.get_report_classification_overrides()
            # Only the real override (CODE ISSUE → PRODUCT BUG) should appear,
            # not the same→same (CODE ISSUE → CODE ISSUE)
            for detail in result["details"]:
                assert detail["from_classification"] != detail["to_classification"], (
                    f"Same→same override should be excluded: {detail['from_classification']} → {detail['to_classification']}"
                )

    @pytest.mark.asyncio
    async def test_multiple_overrides_keeps_latest(self, populated_db: Path):
        """When multiple overrides exist for the same test, only the latest appears."""
        with patch.object(storage, "DB_PATH", populated_db):
            # populated_db already has CODE ISSUE → PRODUCT BUG for test_foo.
            # Add a second override: PRODUCT BUG → INFRASTRUCTURE.
            async with storage._connect_db() as conn:
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        created_by, job_id, visible, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now', '+1 minute'))""",
                    (
                        "test_foo",
                        "",
                        "INFRASTRUCTURE",
                        "PRODUCT BUG",
                        "reviewer2",
                        "job-1",
                        1,
                    ),
                )
                await conn.commit()
            result = await storage.get_report_classification_overrides()
            # Only the latest override (→ INFRASTRUCTURE) should appear for test_foo
            test_foo_details = [
                d for d in result["details"] if d["test_name"] == "test_foo"
            ]
            assert len(test_foo_details) == 1, (
                f"Expected 1 override for test_foo, got {len(test_foo_details)}"
            )
            assert test_foo_details[0]["to_classification"] == "INFRASTRUCTURE"
            assert test_foo_details[0]["overridden_by"] == "reviewer2"

    @pytest.mark.asyncio
    async def test_date_filter_excludes(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_classification_overrides(
                date_from="2099-01-01"
            )
            assert result["total"] == 0

    @pytest.mark.asyncio
    async def test_exclude_tags_preserves_empty_job_name(self, populated_db: Path):
        """exclude_tags must not drop overrides with empty job_name (top-level)."""
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_classification_overrides(
                exclude_tags=["nonexistent-tag"]
            )
            # The populated_db has a top-level override (job_name="") for test_foo.
            # exclude_tags must not silently drop it.
            assert result["total"] >= 1
            test_foo = [d for d in result["details"] if d["test_name"] == "test_foo"]
            assert len(test_foo) >= 1, (
                "Top-level override (empty job_name) was dropped by exclude_tags"
            )

    @pytest.mark.asyncio
    async def test_auto_review_excluded_from_human_accuracy(self, setup_test_db: Path):
        """Auto-reviewed rows (rootcoz-ai) are excluded from human accuracy and group counts."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-auto-1",
                jenkins_url="https://jenkins.example.com/job/auto-job/1/",
                status="completed",
                result={
                    "job_name": "auto-job",
                    "build_number": 1,
                    "failures": [
                        {"test_name": "test_auto", "error": "err1"},
                        {"test_name": "test_human", "error": "err2"},
                    ],
                },
            )
            async with storage._connect_db() as conn:
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, classification)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        "job-auto-1",
                        "auto-job",
                        1,
                        "test_auto",
                        "err1",
                        "sig_auto",
                        "CODE ISSUE",
                    ),
                )
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, classification)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        "job-auto-1",
                        "auto-job",
                        1,
                        "test_human",
                        "err2",
                        "sig_human",
                        "CODE ISSUE",
                    ),
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username)
                       VALUES (?, ?, 1, ?)""",
                    ("job-auto-1", "test_auto", storage.AI_SYSTEM_USERNAME),
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username)
                       VALUES (?, ?, 1, ?)""",
                    ("job-auto-1", "test_human", "alice"),
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        created_by, job_id, visible, is_carried_forward)
                       VALUES (?, '', ?, ?, ?, ?, 1, 0)""",
                    (
                        "test_human",
                        "PRODUCT BUG",
                        "CODE ISSUE",
                        "alice",
                        "job-auto-1",
                    ),
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["total_reviewed"] == 2
            assert result["ai_accuracy_pct"] == 50.0
            assert result["human_reviewed"] == 1
            assert result["auto_reviewed"] == 1
            assert result["human_ai_accuracy_pct"] == 0.0
            assert result["reviewed_groups"] == 1
            assert result["overridden_groups"] == 1
            assert result["group_accuracy_pct"] == 0.0

    @pytest.mark.asyncio
    async def test_submitted_runs_excluded_from_human_and_group_accuracy(
        self, setup_test_db: Path
    ):
        """Unanalyzed submitted jobs do not inflate human or error-group accuracy."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-analyzed",
                jenkins_url="https://jenkins.example.com/job/an-job/1/",
                status="completed",
                result={
                    "job_name": "an-job",
                    "build_number": 1,
                    "analysis_state": "analyzed",
                    "failures": [{"test_name": "test_a1", "error": "err"}],
                },
            )
            await storage.save_result(
                job_id="job-submitted",
                jenkins_url="https://jenkins.example.com/job/sub-job/1/",
                status="completed",
                result={
                    "job_name": "sub-job",
                    "build_number": 1,
                    "analysis_state": "submitted",
                    "failures": [
                        {"test_name": "test_s1", "error": "err1"},
                        {"test_name": "test_s2", "error": "err2"},
                    ],
                },
            )
            async with storage._connect_db() as conn:
                for job_id, jname, tname, sig in (
                    ("job-analyzed", "an-job", "test_a1", "sig_a1"),
                    ("job-submitted", "sub-job", "test_s1", "sig_s1"),
                    ("job-submitted", "sub-job", "test_s2", "sig_s2"),
                ):
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, classification)
                           VALUES (?, ?, 1, ?, 'err', ?, 'CODE ISSUE')""",
                        (job_id, jname, tname, sig),
                    )
                    await conn.execute(
                        """INSERT INTO failure_reviews
                           (job_id, test_name, reviewed, username)
                           VALUES (?, ?, 1, 'alice')""",
                        (job_id, tname),
                    )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_s1', '', 'PRODUCT BUG', 'CODE ISSUE',
                               'alice', 'job-submitted', 1, 0)"""
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["total_reviewed"] == 3
            assert result["human_reviewed"] == 1
            assert result["auto_reviewed"] == 0
            assert result["human_ai_accuracy_pct"] == 100.0
            assert result["reviewed_groups"] == 1
            assert result["overridden_groups"] == 0
            assert result["group_accuracy_pct"] == 100.0

            sub_only = await storage.get_report_classification_overrides(
                analysis_state="submitted"
            )
            assert sub_only["human_reviewed"] == 0
            assert sub_only["auto_reviewed"] == 0
            assert sub_only["human_ai_accuracy_pct"] == 0
            assert sub_only["reviewed_groups"] == 0
            assert sub_only["overridden_groups"] == 0
            assert sub_only["group_accuracy_pct"] == 0
            assert [d["job_id"] for d in sub_only["details"]] == ["job-submitted"]

    @pytest.mark.asyncio
    async def test_pattern_override_separated_from_classification_accuracy(
        self, setup_test_db: Path
    ):
        """Pattern-only overrides (e.g. NEW -> FLAKY) do not penalise root-cause accuracy."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-pat",
                jenkins_url="https://jenkins.example.com/job/pat-job/1/",
                status="completed",
                result={
                    "job_name": "pat-job",
                    "build_number": 1,
                    "failures": [
                        {"test_name": "test_1", "error": "err1"},
                        {"test_name": "test_2", "error": "err2"},
                    ],
                },
            )
            async with storage._connect_db() as conn:
                for tname, sig in (("test_1", "sig_1"), ("test_2", "sig_2")):
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, classification, pattern)
                           VALUES ('job-pat', 'pat-job', 1, ?, 'err', ?, 'CODE ISSUE', 'NEW')""",
                        (tname, sig),
                    )
                    await conn.execute(
                        """INSERT INTO failure_reviews
                           (job_id, test_name, reviewed, username)
                           VALUES ('job-pat', ?, 1, 'alice')""",
                        (tname,),
                    )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, pattern,
                        original_classification, original_pattern,
                        created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_1', '', '', 'FLAKY', '', 'NEW',
                               'alice', 'job-pat', 1, 0)"""
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["total"] == 1
            assert result["ai_accuracy_pct"] == 50.0
            assert result["human_reviewed"] == 2
            assert result["human_ai_accuracy_pct"] == 100.0
            assert result["reviewed_groups"] == 2
            assert result["overridden_groups"] == 0
            assert result["group_accuracy_pct"] == 100.0

    @pytest.mark.asyncio
    async def test_error_group_deduplication_and_v2_signature_resolution(
        self, setup_test_db: Path
    ):
        """Error groups deduplicate via resolve_signature (v2 > v1) and fall back per-test when empty."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-grp",
                jenkins_url="https://jenkins.example.com/job/grp-job/1/",
                status="completed",
                result={
                    "job_name": "grp-job",
                    "build_number": 1,
                    "failures": [],
                },
            )
            async with storage._connect_db() as conn:
                # 4 tests sharing error_signature_v2='v2_shared' with distinct v1 anchors
                for idx, v1 in enumerate(("v1_a", "v1_b", "v1_c", "v1_d"), start=1):
                    tname = f"test_v2_{idx}"
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, error_signature_v2, classification)
                           VALUES ('job-grp', 'grp-job', 1, ?, 'err', ?, 'v2_shared', 'CODE ISSUE')""",
                        (tname, v1),
                    )
                    await conn.execute(
                        """INSERT INTO failure_reviews
                           (job_id, test_name, reviewed, username)
                           VALUES ('job-grp', ?, 1, 'alice')""",
                        (tname,),
                    )
                    await conn.execute(
                        """INSERT INTO test_classifications
                           (test_name, job_name, classification, original_classification,
                            created_by, job_id, visible, is_carried_forward)
                           VALUES (?, '', 'PRODUCT BUG', 'CODE ISSUE',
                                   'alice', 'job-grp', 1, 0)""",
                        (tname,),
                    )

                # 1 legacy v1-only test (not overridden; blank-username legacy review)
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, error_signature_v2, classification)
                       VALUES ('job-grp', 'grp-job', 1, 'test_v1_only', 'err', 'v1_other', NULL, 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username)
                       VALUES ('job-grp', 'test_v1_only', 1, '')"""
                )
                # Carried-forward row on test_v1_only must NOT count as human override
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_v1_only', '', 'PRODUCT BUG', 'CODE ISSUE',
                               'alice', 'job-grp', 1, 1)"""
                )

                # 2 signatureless tests (neither overridden) — must stay 2 distinct groups
                for tname in ("test_nosig_1", "test_nosig_2"):
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, error_signature_v2, classification)
                           VALUES ('job-grp', 'grp-job', 1, ?, 'err', '', NULL, 'CODE ISSUE')""",
                        (tname,),
                    )
                    await conn.execute(
                        """INSERT INTO failure_reviews
                           (job_id, test_name, reviewed, username)
                           VALUES ('job-grp', ?, 1, 'bob')""",
                        (tname,),
                    )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["human_reviewed"] == 7
            assert result["human_ai_accuracy_pct"] == round(3 / 7 * 100, 1)
            assert result["reviewed_groups"] == 4
            assert result["overridden_groups"] == 1
            assert result["group_accuracy_pct"] == 75.0

    @pytest.mark.asyncio
    async def test_same_signature_across_different_jobs_counts_as_separate_groups(
        self, setup_test_db: Path
    ):
        """Identical signatures across different jobs are distinct error groups."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            for job_id, jname in (
                ("job-s1", "same-sig-job"),
                ("job-s2", "same-sig-job"),
            ):
                await storage.save_result(
                    job_id=job_id,
                    jenkins_url=f"https://jenkins.example.com/job/{jname}/{job_id}/",
                    status="completed",
                    result={"job_name": jname, "build_number": 1, "failures": []},
                )
            async with storage._connect_db() as conn:
                for job_id in ("job-s1", "job-s2"):
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, classification)
                           VALUES (?, 'same-sig-job', 1, 'test_x', 'err', 'sig_same', 'CODE ISSUE')""",
                        (job_id,),
                    )
                    await conn.execute(
                        """INSERT INTO failure_reviews
                           (job_id, test_name, reviewed, username)
                           VALUES (?, 'test_x', 1, 'alice')""",
                        (job_id,),
                    )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_x', '', 'PRODUCT BUG', 'CODE ISSUE',
                               'alice', 'job-s1', 1, 0)"""
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["reviewed_groups"] == 2
            assert result["overridden_groups"] == 1
            assert result["group_accuracy_pct"] == 50.0

    @pytest.mark.asyncio
    async def test_filters_narrow_human_and_group_breakdown(self, setup_test_db: Path):
        """Filters (team, tags, cross-day dates, submitters, test_name) preserve true overrides."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.set_job_metadata(
                "my-top-level-job", team="platform", labels=["nightly", "critical"]
            )
            await storage.set_job_metadata(
                "other-team-job", team="storage", labels=["smoke"]
            )
            await storage.save_result(
                job_id="job-filt-1",
                jenkins_url="https://jenkins.example.com/job/my-top-level-job/1/",
                status="completed",
                result={
                    "job_name": "my-top-level-job",
                    "build_number": 1,
                    "request_params": {"submitted_by": "alice"},
                    "failures": [],
                },
            )
            await storage.save_result(
                job_id="job-filt-2",
                jenkins_url="https://jenkins.example.com/job/other-team-job/1/",
                status="completed",
                result={
                    "job_name": "other-team-job",
                    "build_number": 1,
                    "request_params": {"submitted_by": "bob"},
                    "failures": [],
                },
            )
            async with storage._connect_db() as conn:
                # job-filt-1: 2 human-reviewed (test_alpha overridden on 2025-05-01, reviewed 2025-06-10;
                # test_beta unoverridden) + 1 auto-reviewed (test_gamma)
                for tname, sig in (
                    ("test_alpha", "sig_alpha"),
                    ("test_beta", "sig_beta"),
                    ("test_gamma", "sig_gamma"),
                ):
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, classification)
                           VALUES ('job-filt-1', 'my-top-level-job', 1, ?, 'err', ?, 'CODE ISSUE')""",
                        (tname, sig),
                    )
                    await conn.execute(
                        """INSERT INTO test_entries (job_id, test_name, status)
                           VALUES ('job-filt-1', ?, 'failed')""",
                        (tname,),
                    )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username, updated_at)
                       VALUES ('job-filt-1', 'test_alpha', 1, 'alice', '2025-06-10T12:00:00')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username, updated_at)
                       VALUES ('job-filt-1', 'test_beta', 1, 'alice', '2025-06-10T12:00:00')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username, updated_at)
                       VALUES ('job-filt-1', 'test_gamma', 1, ?, '2025-06-10T12:00:00')""",
                    (storage.AI_SYSTEM_USERNAME,),
                )
                # Top-level override: tc.job_name == '' and created_at BEFORE date_from
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        created_by, job_id, visible, is_carried_forward, created_at)
                       VALUES ('test_alpha', '', 'PRODUCT BUG', 'CODE ISSUE',
                               'alice', 'job-filt-1', 1, 0, '2025-05-01T08:00:00')"""
                )

                # job-filt-2: 1 human-reviewed unoverridden on other team/submitter
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, classification)
                       VALUES ('job-filt-2', 'other-team-job', 1, 'test_other', 'err', 'sig_other', 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO test_entries (job_id, test_name, status)
                       VALUES ('job-filt-2', 'test_other', 'failed')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username, updated_at)
                       VALUES ('job-filt-2', 'test_other', 1, 'bob', '2025-06-10T12:00:00')"""
                )
                await conn.commit()

            # (a) team and tags filter on top-level job where tc.job_name == ""
            by_team = await storage.get_report_classification_overrides(team="platform")
            assert by_team["human_reviewed"] == 2
            assert by_team["auto_reviewed"] == 1
            assert by_team["reviewed_groups"] == 2
            assert by_team["overridden_groups"] == 1
            assert by_team["human_ai_accuracy_pct"] == 50.0
            assert by_team["group_accuracy_pct"] == 50.0

            by_tags = await storage.get_report_classification_overrides(
                tags=["nightly"]
            )
            assert by_tags["human_reviewed"] == 2
            assert by_tags["auto_reviewed"] == 1
            assert by_tags["overridden_groups"] == 1
            assert by_tags["human_ai_accuracy_pct"] == 50.0
            assert by_tags["group_accuracy_pct"] == 50.0

            # (b) cross-day override-before-review timestamps: tc.created_at < date_from <= fr.updated_at
            by_date = await storage.get_report_classification_overrides(
                team="platform", date_from="2025-06-01", date_to="2025-06-30"
            )
            assert by_date["human_reviewed"] == 2
            assert by_date["overridden_groups"] == 1
            assert by_date["human_ai_accuracy_pct"] == 50.0
            assert by_date["group_accuracy_pct"] == 50.0

            # (c) submitters and test_name filtering
            by_sub = await storage.get_report_classification_overrides(
                submitters={"bob"}
            )
            assert by_sub["human_reviewed"] == 1
            assert by_sub["auto_reviewed"] == 0
            assert by_sub["reviewed_groups"] == 1
            assert by_sub["overridden_groups"] == 0
            assert by_sub["human_ai_accuracy_pct"] == 100.0

            by_test = await storage.get_report_classification_overrides(
                test_name="test_alpha"
            )
            assert by_test["human_reviewed"] == 2
            assert by_test["auto_reviewed"] == 1
            assert by_test["reviewed_groups"] == 2
            assert by_test["overridden_groups"] == 1
            assert by_test["overridden_groups"] <= by_test["reviewed_groups"]

            by_missing_test = await storage.get_report_classification_overrides(
                test_name="no_such_test"
            )
            assert by_missing_test["human_reviewed"] == 0
            assert by_missing_test["auto_reviewed"] == 0
            assert by_missing_test["reviewed_groups"] == 0
            assert by_missing_test["overridden_groups"] == 0

    @pytest.mark.asyncio
    async def test_child_job_wildcard_review_matching(self, setup_test_db: Path):
        """Wildcard failure_reviews (child_build_number=0) matches child build history and overrides."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-pipe-1",
                jenkins_url="https://jenkins.example.com/job/parent-pipe/1/",
                status="completed",
                result={"job_name": "parent-pipe", "build_number": 1, "failures": []},
            )
            async with storage._connect_db() as conn:
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        child_job_name, child_build_number,
                        error_message, error_signature, classification)
                       VALUES ('job-pipe-1', 'parent-pipe', 1, 'test_child_1',
                               'child-suite', 7, 'err', 'sig_child', 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        child_job_name, child_build_number,
                        error_message, error_signature, classification)
                       VALUES ('job-pipe-1', 'parent-pipe', 1, 'test_child_2',
                               'child-suite', 7, 'err', 'sig_child', 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, child_job_name, child_build_number,
                        reviewed, username)
                       VALUES ('job-pipe-1', 'test_child_1', 'child-suite', 0, 1, 'alice')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, child_job_name, child_build_number,
                        reviewed, username)
                       VALUES ('job-pipe-1', 'test_child_2', 'child-suite', 0, 1, 'alice')"""
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, child_build_number,
                        classification, original_classification,
                        created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_child_1', 'child-suite', 7,
                               'PRODUCT BUG', 'CODE ISSUE',
                               'alice', 'job-pipe-1', 1, 0)"""
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["human_reviewed"] == 2
            assert result["auto_reviewed"] == 0
            assert result["human_ai_accuracy_pct"] == 50.0
            assert result["reviewed_groups"] == 1
            assert result["overridden_groups"] == 1
            assert result["group_accuracy_pct"] == 0.0

    @pytest.mark.asyncio
    async def test_unsigned_exact_failure_does_not_inherit_other_child_build_signature(
        self, setup_test_db: Path
    ):
        """Exact unsigned build-0 failure never borrows another child build's signature,
        while a true wildcard build-0 review keeps both signed and unsigned child groups."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            # Case 1: exact unsigned build-0 row + signed build-7 row in same job
            await storage.save_result(
                job_id="job-unsig-1",
                jenkins_url="https://jenkins.example.com/job/parent-u1/1/",
                status="completed",
                result={"job_name": "parent-u1", "build_number": 1, "failures": []},
            )
            async with storage._connect_db() as conn:
                # Exact unsigned build-0 history row for test_dup
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        child_job_name, child_build_number,
                        error_message, error_signature, classification)
                       VALUES ('job-unsig-1', 'parent-u1', 1, 'test_dup',
                               'child-suite', 0, 'err0', '', 'CODE ISSUE')"""
                )
                # Signed build-7 history row for same test_dup and a peer test
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        child_job_name, child_build_number,
                        error_message, error_signature, classification)
                       VALUES ('job-unsig-1', 'parent-u1', 1, 'test_dup',
                               'child-suite', 7, 'err7', 'sig_b7', 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        child_job_name, child_build_number,
                        error_message, error_signature, classification)
                       VALUES ('job-unsig-1', 'parent-u1', 1, 'test_b7_peer',
                               'child-suite', 7, 'err7', 'sig_b7', 'CODE ISSUE')"""
                )
                # Review exact build-0 test_dup (unsigned) and build-7 test_b7_peer (signed)
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, child_job_name, child_build_number,
                        reviewed, username)
                       VALUES ('job-unsig-1', 'test_dup', 'child-suite', 0, 1, 'alice')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, child_job_name, child_build_number,
                        reviewed, username)
                       VALUES ('job-unsig-1', 'test_b7_peer', 'child-suite', 7, 1, 'alice')"""
                )
                # Override only test_b7_peer on build 7 with sig_b7
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, child_build_number,
                        classification, original_classification,
                        error_signature, created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_b7_peer', 'child-suite', 7,
                               'PRODUCT BUG', 'CODE ISSUE',
                               'sig_b7', 'alice', 'job-unsig-1', 1, 0)"""
                )
                await conn.commit()

            exact_res = await storage.get_report_classification_overrides()
            assert exact_res["human_reviewed"] == 2
            assert exact_res["reviewed_groups"] == 2
            assert exact_res["overridden_groups"] == 1
            assert exact_res["human_ai_accuracy_pct"] == 50.0
            assert exact_res["group_accuracy_pct"] == 50.0

            # Case 2: wildcard build-0 review (NO build-0 failure_history row) with
            # both signed build-7 and unsigned build-8 history rows keeps both groups.
            await storage.save_result(
                job_id="job-unsig-2",
                jenkins_url="https://jenkins.example.com/job/parent-u2/1/",
                status="completed",
                result={"job_name": "parent-u2", "build_number": 1, "failures": []},
            )
            await storage.set_job_metadata("parent-u2", team="wildcard-team")
            async with storage._connect_db() as conn:
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        child_job_name, child_build_number,
                        error_message, error_signature, classification)
                       VALUES ('job-unsig-2', 'parent-u2', 1, 'test_wild',
                               'child-suite', 7, 'err7', 'sig_w7', 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        child_job_name, child_build_number,
                        error_message, error_signature, classification)
                       VALUES ('job-unsig-2', 'parent-u2', 1, 'test_wild',
                               'child-suite', 8, 'err8', '', 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, child_job_name, child_build_number,
                        reviewed, username)
                       VALUES ('job-unsig-2', 'test_wild', 'child-suite', 0, 1, 'alice')"""
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, child_build_number,
                        classification, original_classification,
                        error_signature, created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_wild', 'child-suite', 7,
                               'PRODUCT BUG', 'CODE ISSUE',
                               'sig_w7', 'alice', 'job-unsig-2', 1, 0)"""
                )
                await conn.commit()

            wild_res = await storage.get_report_classification_overrides(
                team="wildcard-team"
            )
            assert wild_res["human_reviewed"] == 1
            assert wild_res["reviewed_groups"] == 2
            assert wild_res["overridden_groups"] == 1
            assert wild_res["group_accuracy_pct"] == 50.0

    @pytest.mark.asyncio
    async def test_repeated_test_with_multiple_signatures_matches_override_by_signature(
        self, setup_test_db: Path
    ):
        """A repeated test with multiple distinct signatures registers all groups and
        attributes overrides only to the matching signature."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-multi-sig",
                jenkins_url="https://jenkins.example.com/job/multi-sig/1/",
                status="completed",
                result={"job_name": "multi-sig", "build_number": 1, "failures": []},
            )
            async with storage._connect_db() as conn:
                for sig in ("sig_a", "sig_b"):
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, classification)
                           VALUES ('job-multi-sig', 'multi-sig', 1, 'test_repeat',
                                   'err', ?, 'CODE ISSUE')""",
                        (sig,),
                    )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username)
                       VALUES ('job-multi-sig', 'test_repeat', 1, 'alice')"""
                )
                # Override only sig_a (and add an unrelated signature that must not match sig_b)
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        error_signature, created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_repeat', '', 'PRODUCT BUG', 'CODE ISSUE',
                               'sig_a', 'alice', 'job-multi-sig', 1, 0)"""
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        error_signature, created_by, job_id, visible, is_carried_forward)
                       VALUES ('test_repeat', '', 'INFRASTRUCTURE', 'CODE ISSUE',
                               'sig_unrelated', 'alice', 'job-multi-sig', 1, 0)"""
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["human_reviewed"] == 1
            assert result["human_ai_accuracy_pct"] == 0.0
            assert result["reviewed_groups"] == 2
            assert result["overridden_groups"] == 1
            assert result["group_accuracy_pct"] == 50.0

    @pytest.mark.asyncio
    async def test_legacy_v1_override_matches_dual_written_failure_history(
        self, setup_test_db: Path
    ):
        """Legacy v1-only test_classifications row matches dual-written failure_history
        via shared v1 anchor without affecting a sibling signature group."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-dual-hash",
                jenkins_url="https://jenkins.example.com/job/dual-hash/1/",
                status="completed",
                result={"job_name": "dual-hash", "build_number": 1, "failures": []},
            )
            async with storage._connect_db() as conn:
                for v1, v2 in (("v1_a", "v2_a"), ("v1_b", "v2_b")):
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, error_signature_v2,
                            classification)
                           VALUES ('job-dual-hash', 'dual-hash', 1, 'test_dual',
                                   'err', ?, ?, 'CODE ISSUE')""",
                        (v1, v2),
                    )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username)
                       VALUES ('job-dual-hash', 'test_dual', 1, 'alice')"""
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        error_signature, error_signature_v2, created_by, job_id,
                        visible, is_carried_forward)
                       VALUES ('test_dual', '', 'PRODUCT BUG', 'CODE ISSUE',
                               'v1_a', NULL, 'alice', 'job-dual-hash', 1, 0)"""
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["human_reviewed"] == 1
            assert result["human_ai_accuracy_pct"] == 0.0
            assert result["reviewed_groups"] == 2
            assert result["overridden_groups"] == 1
            assert result["group_accuracy_pct"] == 50.0

    @pytest.mark.asyncio
    async def test_reverted_override_restores_human_and_group_accuracy(
        self, setup_test_db: Path
    ):
        """Reverting an override back to the initial AI classification clears the AI miss,
        while changing to a third classification keeps it counted as overridden."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.set_job_metadata("revert-job", team="revert-team")
            await storage.set_job_metadata("double-job", team="double-team")
            await storage.save_result(
                job_id="job-revert",
                jenkins_url="https://jenkins.example.com/job/revert-job/1/",
                status="completed",
                result={"job_name": "revert-job", "build_number": 1, "failures": []},
            )
            await storage.save_result(
                job_id="job-double",
                jenkins_url="https://jenkins.example.com/job/double-job/1/",
                status="completed",
                result={"job_name": "double-job", "build_number": 1, "failures": []},
            )
            async with storage._connect_db() as conn:
                # Reverted override: CODE ISSUE -> PRODUCT BUG -> CODE ISSUE
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, classification)
                       VALUES ('job-revert', 'revert-job', 1, 'test_rev',
                               'err', 'sig_rev', 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username)
                       VALUES ('job-revert', 'test_rev', 1, 'alice')"""
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        error_signature, created_by, job_id, visible,
                        is_carried_forward, created_at)
                       VALUES ('test_rev', '', 'PRODUCT BUG', 'CODE ISSUE',
                               'sig_rev', 'alice', 'job-revert', 1, 0,
                               '2025-06-01T10:00:00')"""
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        error_signature, created_by, job_id, visible,
                        is_carried_forward, created_at)
                       VALUES ('test_rev', '', 'CODE ISSUE', 'PRODUCT BUG',
                               'sig_rev', 'alice', 'job-revert', 1, 0,
                               '2025-06-01T11:00:00')"""
                )

                # Double-change: CODE ISSUE -> PRODUCT BUG -> INFRASTRUCTURE
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, classification)
                       VALUES ('job-double', 'double-job', 1, 'test_dbl',
                               'err', 'sig_dbl', 'CODE ISSUE')"""
                )
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, reviewed, username)
                       VALUES ('job-double', 'test_dbl', 1, 'alice')"""
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        error_signature, created_by, job_id, visible,
                        is_carried_forward, created_at)
                       VALUES ('test_dbl', '', 'PRODUCT BUG', 'CODE ISSUE',
                               'sig_dbl', 'alice', 'job-double', 1, 0,
                               '2025-06-01T10:00:00')"""
                )
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, original_classification,
                        error_signature, created_by, job_id, visible,
                        is_carried_forward, created_at)
                       VALUES ('test_dbl', '', 'INFRASTRUCTURE', 'PRODUCT BUG',
                               'sig_dbl', 'alice', 'job-double', 1, 0,
                               '2025-06-01T11:00:00')"""
                )
                await conn.commit()

            rev_res = await storage.get_report_classification_overrides(
                team="revert-team"
            )
            assert rev_res["human_reviewed"] == 1
            assert rev_res["human_ai_accuracy_pct"] == 100.0
            assert rev_res["reviewed_groups"] == 1
            assert rev_res["overridden_groups"] == 0
            assert rev_res["group_accuracy_pct"] == 100.0

            dbl_res = await storage.get_report_classification_overrides(
                team="double-team"
            )
            assert dbl_res["human_reviewed"] == 1
            assert dbl_res["human_ai_accuracy_pct"] == 0.0
            assert dbl_res["reviewed_groups"] == 1
            assert dbl_res["overridden_groups"] == 1
            assert dbl_res["group_accuracy_pct"] == 0.0

    @pytest.mark.asyncio
    async def test_large_multi_batch_breakdown_aggregates_accurately(
        self, setup_test_db: Path
    ):
        """Multi-batch streaming aggregates exact counts across disjoint job_id batches
        and skips follow-up queries completely when human_reviewed == 0."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.set_job_metadata("auto-only-job", team="auto-only")
            # Seed 7 jobs with human reviews (spanning 4 batches when batch size = 2):
            # - Even jobs (0, 2, 4, 6): 2 human-reviewed tests sharing 1 sig (1 overridden)
            #   + 1 auto-reviewed test -> per job: 2 human (1 overridden), 1 auto, 1 group (1 overridden)
            # - Odd jobs (1, 3, 5): 2 human-reviewed tests with distinct sigs (0 overridden)
            #   -> per job: 2 human (0 overridden), 0 auto, 2 groups (0 overridden)
            # Totals across the 7 human jobs:
            #   human_reviewed = 4*2 + 3*2 = 14
            #   human_overridden = 4*1 = 4 -> human_correct = 10 -> 71.4%
            #   auto_reviewed = 4*1 = 4 (+ 2 from auto-only-job = 6 overall)
            #   reviewed_groups = 4*1 + 3*2 = 10
            #   overridden_groups = 4*1 = 4 -> group_correct = 6 -> 60.0%
            for idx in range(7):
                job_id = f"job-batch-{idx}"
                jname = f"batch-job-{idx}"
                await storage.save_result(
                    job_id=job_id,
                    jenkins_url=f"https://jenkins.example.com/job/{jname}/1/",
                    status="completed",
                    result={"job_name": jname, "build_number": 1, "failures": []},
                )
            await storage.save_result(
                job_id="job-auto-only",
                jenkins_url="https://jenkins.example.com/job/auto-only-job/1/",
                status="completed",
                result={"job_name": "auto-only-job", "build_number": 1, "failures": []},
            )

            async with storage._connect_db() as conn:
                for idx in range(7):
                    job_id = f"job-batch-{idx}"
                    jname = f"batch-job-{idx}"
                    if idx % 2 == 0:
                        for tname in ("t_shared_1", "t_shared_2"):
                            await conn.execute(
                                """INSERT INTO failure_history
                                   (job_id, job_name, build_number, test_name,
                                    error_message, error_signature, classification)
                                   VALUES (?, ?, 1, ?, 'err', 'sig_shared', 'CODE ISSUE')""",
                                (job_id, jname, tname),
                            )
                            await conn.execute(
                                """INSERT INTO failure_reviews
                                   (job_id, test_name, reviewed, username)
                                   VALUES (?, ?, 1, 'alice')""",
                                (job_id, tname),
                            )
                        await conn.execute(
                            """INSERT INTO test_classifications
                               (test_name, job_name, classification, original_classification,
                                error_signature, created_by, job_id, visible, is_carried_forward)
                               VALUES ('t_shared_1', '', 'PRODUCT BUG', 'CODE ISSUE',
                                       'sig_shared', 'alice', ?, 1, 0)""",
                            (job_id,),
                        )
                        await conn.execute(
                            """INSERT INTO failure_reviews
                               (job_id, test_name, reviewed, username)
                               VALUES (?, 't_auto', 1, ?)""",
                            (job_id, storage.AI_SYSTEM_USERNAME),
                        )
                    else:
                        for tname, sig in (("t_a", "sig_1"), ("t_b", "sig_2")):
                            await conn.execute(
                                """INSERT INTO failure_history
                                   (job_id, job_name, build_number, test_name,
                                    error_message, error_signature, classification)
                                   VALUES (?, ?, 1, ?, 'err', ?, 'CODE ISSUE')""",
                                (job_id, jname, tname, sig),
                            )
                            await conn.execute(
                                """INSERT INTO failure_reviews
                                   (job_id, test_name, reviewed, username)
                                   VALUES (?, ?, 1, 'bob')""",
                                (job_id, tname),
                            )

                for tname in ("t_auto_1", "t_auto_2"):
                    await conn.execute(
                        """INSERT INTO failure_reviews
                           (job_id, test_name, reviewed, username)
                           VALUES ('job-auto-only', ?, 1, ?)""",
                        (tname, storage.AI_SYSTEM_USERNAME),
                    )
                await conn.commit()

            batch_sizes: list[int] = []
            orig_batch_fn = storage._accumulate_breakdown_batch

            async def _spy_batch(db, batch_job_ids, batch_human_rows):
                batch_sizes.append(len(batch_job_ids))
                return await orig_batch_fn(db, batch_job_ids, batch_human_rows)

            with (
                patch.object(storage, "_REPORT_BREAKDOWN_JOB_BATCH_SIZE", 2),
                patch.object(storage, "_accumulate_breakdown_batch", _spy_batch),
            ):
                result = await storage.get_report_classification_overrides()

            assert batch_sizes == [2, 2, 2, 1]
            assert result["human_reviewed"] == 14
            assert result["auto_reviewed"] == 6
            assert result["human_ai_accuracy_pct"] == round(10 / 14 * 100, 1)
            assert result["reviewed_groups"] == 10
            assert result["overridden_groups"] == 4
            assert result["group_accuracy_pct"] == 60.0

            # When human_reviewed == 0, _get_analyzed_reviewed_breakdown returns
            # immediately after the 1-row aggregate query with zero follow-up queries.
            batch_sizes.clear()
            traced_sql: list[str] = []
            async with storage._connect_db() as db:
                await db.set_trace_callback(traced_sql.append)
                with patch.object(storage, "_accumulate_breakdown_batch", _spy_batch):
                    zero_res = await storage._get_analyzed_reviewed_breakdown(
                        db, filters=storage.JobFilters(team=["auto-only"])
                    )

            assert zero_res == {
                "human_reviewed": 0,
                "auto_reviewed": 2,
                "human_ai_accuracy_pct": 0,
                "reviewed_groups": 0,
                "overridden_groups": 0,
                "group_accuracy_pct": 0,
            }
            assert batch_sizes == []
            assert len(traced_sql) == 1
            assert not any("failure_history" in s for s in traced_sql)
            assert not any("test_classifications" in s for s in traced_sql)

    @pytest.mark.asyncio
    async def test_wildcard_review_preserves_distinct_unsigned_child_builds(
        self, setup_test_db: Path
    ):
        """A build-0 wildcard review covering two unsigned child builds counts two groups.

        Overriding only one unsigned child build must mark only that build's
        fallback group as overridden without collapsing both builds together.
        """
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-wild-unsigned",
                jenkins_url="https://jenkins.example.com/job/pipe/1/",
                status="completed",
                result={"job_name": "pipe-job", "build_number": 1, "failures": []},
            )
            async with storage._connect_db() as conn:
                for child_build in (7, 8):
                    await conn.execute(
                        """INSERT INTO failure_history
                           (job_id, job_name, build_number, test_name,
                            error_message, error_signature, classification,
                            child_job_name, child_build_number)
                           VALUES ('job-wild-unsigned', 'pipe-job', 1, 'test_dup',
                                   'err', '', 'CODE ISSUE', 'child-a', ?)""",
                        (child_build,),
                    )
                # Wildcard build-0 human review covering both child builds 7 and 8
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, child_job_name, child_build_number,
                        reviewed, username)
                       VALUES ('job-wild-unsigned', 'test_dup', 'child-a', 0, 1, 'alice')"""
                )
                # Override only child build 7 (unsigned)
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, parent_job_name, classification,
                        original_classification, created_by, job_id,
                        child_build_number, visible, is_carried_forward)
                       VALUES ('test_dup', 'child-a', 'pipe-job', 'PRODUCT BUG',
                               'CODE ISSUE', 'alice', 'job-wild-unsigned', 7, 1, 0)"""
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["human_reviewed"] == 1
            assert result["reviewed_groups"] == 2
            assert result["overridden_groups"] == 1
            assert result["group_accuracy_pct"] == 50.0

    @pytest.mark.asyncio
    async def test_wildcard_review_counts_both_build_zero_and_nonzero_child_builds(
        self, setup_test_db: Path
    ):
        """A build-0 wildcard review covers both a build-0 unsigned history row and
        a nonzero child-build history row for the same test, counting both groups."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-wild-overlap",
                jenkins_url="https://jenkins.example.com/job/pipe/2/",
                status="completed",
                result={"job_name": "pipe-overlap", "build_number": 2, "failures": []},
            )
            async with storage._connect_db() as conn:
                # Unsigned build-0 history row
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, classification,
                        child_job_name, child_build_number)
                       VALUES ('job-wild-overlap', 'pipe-overlap', 2, 'test_ov',
                               'err0', '', 'CODE ISSUE', 'child-a', 0)"""
                )
                # Signed build-9 history row for the same test
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, classification,
                        child_job_name, child_build_number)
                       VALUES ('job-wild-overlap', 'pipe-overlap', 2, 'test_ov',
                               'err9', 'sig_b9', 'CODE ISSUE', 'child-a', 9)"""
                )
                # Single build-0 wildcard human review
                await conn.execute(
                    """INSERT INTO failure_reviews
                       (job_id, test_name, child_job_name, child_build_number,
                        reviewed, username)
                       VALUES ('job-wild-overlap', 'test_ov', 'child-a', 0, 1, 'alice')"""
                )
                # Override only the nonzero build-9 failure
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, parent_job_name, classification,
                        original_classification, error_signature, created_by,
                        job_id, child_build_number, visible, is_carried_forward)
                       VALUES ('test_ov', 'child-a', 'pipe-overlap', 'PRODUCT BUG',
                               'CODE ISSUE', 'sig_b9', 'alice',
                               'job-wild-overlap', 9, 1, 0)"""
                )
                await conn.commit()

            result = await storage.get_report_classification_overrides()
            assert result["human_reviewed"] == 1
            assert result["reviewed_groups"] == 2
            assert result["overridden_groups"] == 1
            assert result["group_accuracy_pct"] == 50.0


class TestReportIssues:
    @pytest.mark.asyncio
    async def test_empty_db(self, setup_test_db: Path):
        with patch.object(storage, "DB_PATH", setup_test_db):
            result = await storage.get_report_issues_created()
            assert result["total"] == 0
            assert result["issues"] == []

    @pytest.mark.asyncio
    async def test_with_data(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_issues_created()
            assert result["total"] == 1
            assert result["github_total"] == 1
            assert result["jira_total"] == 0
            issue = result["issues"][0]
            assert issue["issue_type"] == "GitHub Issue"
            assert issue["title"] == "Fix the bug"
            assert issue["url"] == "https://github.com/org/repo/issues/123"
            assert issue["test_name"] == "test_foo"
            assert issue["created_by"] == "creator"

    @pytest.mark.asyncio
    async def test_date_filter_excludes(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_issues_created(date_from="2099-01-01")
            assert result["total"] == 0

    @pytest.mark.asyncio
    async def test_status_filter(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            # Issues only exist for completed jobs
            result = await storage.get_report_issues_created(status=["completed"])
            assert result["total"] == 1

            # No issues for failed jobs
            result = await storage.get_report_issues_created(status=["failed"])
            assert result["total"] == 0

    @pytest.mark.asyncio
    async def test_xss_javascript_url_rejected(self, setup_test_db: Path):
        """Verify javascript: URLs are filtered out to prevent XSS."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-xss",
                jenkins_url="https://jenkins.example.com/job/test/3/",
                status="completed",
                result={"job_name": "xss-job", "build_number": 1, "failures": []},
            )
            await storage.add_comment(
                job_id="job-xss",
                test_name="test_xss",
                comment="GitHub Issue [GH-1]: [Click me](javascript:alert(document.cookie))",
                username="attacker",
            )
            result = await storage.get_report_issues_created()
            assert result["total"] == 0
            assert result["issues"] == []

    @pytest.mark.asyncio
    async def test_jira_bug_pattern(self, setup_test_db: Path):
        """Test that Jira Bug comments are also detected."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            result_data = {
                "job_name": "jira-job",
                "build_number": 10,
                "failures": [],
            }
            await storage.save_result(
                job_id="job-jira",
                jenkins_url="https://jenkins.example.com/job/test/2/",
                status="completed",
                result=result_data,
            )
            await storage.add_comment(
                job_id="job-jira",
                test_name="test_bar",
                comment="Jira Bug [PROJ-456]: [Login fails](https://jira.example.com/browse/PROJ-456)",
                username="jira_user",
            )
            result = await storage.get_report_issues_created()
            assert result["total"] == 1
            assert result["github_total"] == 0
            assert result["jira_total"] == 1
            issue = result["issues"][0]
            assert issue["issue_type"] == "Jira Bug"
            assert issue["title"] == "Login fails"


class TestDateFilterHelper:
    def test_build_date_filter(self):
        conditions: list[str] = []
        params: list = []
        storage._build_date_filter(
            "col", "2025-01-01", "2025-12-31", conditions, params
        )
        assert len(conditions) == 2
        assert conditions[0] == "col >= ?"
        assert conditions[1] == "col <= ?"
        assert params[0] == "2025-01-01"
        assert params[1] == "2025-12-31 23:59:59"

    def test_build_date_filter_empty(self):
        conditions: list[str] = []
        params: list = []
        storage._build_date_filter("col", "", "", conditions, params)
        assert conditions == []
        assert params == []

    def test_build_date_filter_iso_datetime_normalized(self):
        """ISO datetimes are normalized to 'YYYY-MM-DD HH:MM:SS' for SQLite."""
        from rootcoz.storage import _build_date_filter

        conditions: list[str] = []
        params: list = []
        _build_date_filter("col", "", "2025-12-31T12:00:00Z", conditions, params)
        assert conditions == ["col <= ?"]
        assert params == ["2025-12-31 12:00:00"]  # normalized from ISO

    def test_build_date_filter_strips_timezone_offset(self):
        """Timezone offsets are converted to UTC for ISO datetimes."""
        from rootcoz.storage import _build_date_filter

        conditions: list[str] = []
        params: list = []
        _build_date_filter(
            "col",
            "2025-01-01T00:00:00+00:00",
            "2025-12-31T23:59:59+05:30",
            conditions,
            params,
        )
        assert conditions == ["col >= ?", "col <= ?"]
        assert params == ["2025-01-01 00:00:00", "2025-12-31 18:29:59"]

    def test_normalize_report_datetime(self):
        """Unit tests for _normalize_report_datetime helper."""
        from rootcoz.storage import _normalize_report_datetime

        assert (
            _normalize_report_datetime("2025-12-31T12:00:00Z") == "2025-12-31 12:00:00"
        )
        assert (
            _normalize_report_datetime("2025-12-31T12:00:00+05:30")
            == "2025-12-31 06:30:00"
        )
        assert (
            _normalize_report_datetime("2025-12-31T12:00:00-08:00")
            == "2025-12-31 20:00:00"
        )
        assert (
            _normalize_report_datetime("2025-12-31 12:00:00") == "2025-12-31 12:00:00"
        )
        assert (
            _normalize_report_datetime("2025-12-31T12:00:00.123Z")
            == "2025-12-31 12:00:00"
        )
        assert (
            _normalize_report_datetime("2025-12-31T12:00:00.123456+05:30")
            == "2025-12-31 06:30:00"
        )

    def test_build_date_filter_datetime_with_space_as_is(self):
        """Datetimes with a space separator must not get end-of-day appended."""
        from rootcoz.storage import _build_date_filter

        conditions: list[str] = []
        params: list = []
        _build_date_filter("col", "", "2025-12-31 12:00:00", conditions, params)
        assert conditions == ["col <= ?"]
        assert params == ["2025-12-31 12:00:00"]

    def test_build_metadata_join_empty(self):
        conditions: list[str] = []
        params: list = []
        result = storage._build_metadata_join(
            None, None, None, "t.job_name", conditions, params
        )
        assert result == ""
        assert conditions == []

    def test_build_metadata_join_with_filters(self):
        conditions: list[str] = []
        params: list = []
        result = storage._build_metadata_join(
            ["teamA"], ["1"], None, "t.job_name", conditions, params
        )
        assert "JOIN" in result
        assert len(conditions) == 2
        assert params == ["teamA", "1"]

    def test_build_metadata_join_multi_value(self):
        conditions: list[str] = []
        params: list = []
        result = storage._build_metadata_join(
            ["storage", "core"], ["1", "2"], None, "t.job_name", conditions, params
        )
        assert "JOIN" in result
        assert len(conditions) == 2
        assert "IN" in conditions[0]
        assert "IN" in conditions[1]
        assert params == ["storage", "core", "1", "2"]


class TestReportPagination:
    @pytest.mark.asyncio
    async def test_totals_pagination(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            # Without pagination — all results
            result = await storage.get_report_totals()
            assert len(result["jobs"]) == 1
            assert result["total_details"] == 1

            # With limit=1, offset=0 — first page
            result = await storage.get_report_totals(limit=1, offset=0)
            assert len(result["jobs"]) == 1
            assert result["total_details"] == 1

            # With offset beyond data
            result = await storage.get_report_totals(limit=1, offset=10)
            assert len(result["jobs"]) == 0
            assert result["total_jobs"] == 1  # totals are unaffected

    @pytest.mark.asyncio
    async def test_issues_pagination(self, populated_db: Path):
        with patch.object(storage, "DB_PATH", populated_db):
            result = await storage.get_report_issues_created(limit=10, offset=0)
            assert result["total"] == 1
            assert len(result["issues"]) == 1

            result = await storage.get_report_issues_created(limit=10, offset=10)
            assert result["total"] == 1  # total unaffected
            assert len(result["issues"]) == 0  # but page is empty


class TestDateFilterBoundary:
    @pytest.mark.asyncio
    async def test_same_day_boundary_included(self, populated_db: Path):
        """Records on the exact from-date should be included."""
        with patch.object(storage, "DB_PATH", populated_db):
            # Get today's date from the DB record
            all_results = await storage.get_report_totals()
            assert all_results["total_jobs"] == 1
            created = all_results["jobs"][0]["created_at"]
            today = created[:10]  # YYYY-MM-DD

            # Filtering with from=today should include the record
            result = await storage.get_report_totals(date_from=today)
            assert result["total_jobs"] == 1


class TestHistoryDateFilter:
    @pytest.mark.asyncio
    async def test_get_all_failures_with_dates(self, populated_db: Path):
        """Verify date filtering in get_all_failures."""
        with patch.object(storage, "DB_PATH", populated_db):
            # Without date filter — should find results
            result = await storage.get_all_failures()
            assert result["total"] >= 1

            # With future date filter — should find nothing
            result = await storage.get_all_failures(date_from="2099-01-01")
            assert result["total"] == 0


class TestEffectiveClassification:
    @pytest.mark.asyncio
    async def test_get_all_failures_uses_effective_classification(
        self, setup_test_db: Path
    ):
        """Classification filter uses effective (user override), not AI original."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            # Insert a failure_history row with AI classification
            async with storage._connect_db() as conn:
                await conn.execute(
                    """INSERT INTO failure_history
                       (job_id, job_name, build_number, test_name,
                        error_message, error_signature, classification,
                        child_job_name, child_build_number)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        "job-eff",
                        "test-job",
                        1,
                        "test_eff",
                        "AssertionError",
                        "sig-eff",
                        "CODE ISSUE",
                        "",
                        0,
                    ),
                )
                # Insert a user override to FLAKY
                # (job_name='' for top-level, matching fh.child_job_name='')
                await conn.execute(
                    """INSERT INTO test_classifications
                       (test_name, job_name, classification, created_by, job_id,
                        child_build_number, visible)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    ("test_eff", "", "FLAKY", "user1", "job-eff", 0, 1),
                )
                await conn.commit()

            # Filtering by the user override should find the row
            result = await storage.get_all_failures(classification="FLAKY")
            assert result["total"] >= 1
            assert any(f["test_name"] == "test_eff" for f in result["failures"])

            # Filtering by the AI original should NOT find the row
            result = await storage.get_all_failures(classification="CODE ISSUE")
            test_eff_rows = [
                f for f in result["failures"] if f["test_name"] == "test_eff"
            ]
            assert len(test_eff_rows) == 0


class TestReportTotalsPassedCount:
    @pytest.mark.asyncio
    async def test_passed_count_across_all_five_row_shapes(
        self, setup_test_db: Path
    ) -> None:
        """get_report_totals projects passed_count accurately for every row shape."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            blob_payload = storage._encode_result_text(
                json.dumps({"job_name": "blob-job", "failures": [], "pad": "x" * 2048})
            )
            assert isinstance(blob_payload, bytes)

            async with storage._connect_db() as conn:
                # 1. Current-version compressed BLOB (denorm_version=3, passed_count=4) -> 4
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-v3-blob', 'j1', 'completed', ?, 0, 4, ?)",
                    (blob_payload, storage._RESULTS_DENORM_VERSION),
                )

                # 2. Pending legacy BLOB (denorm_version=2, passed_count=0, 3 passed test_entries) -> 3
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-v2-blob-entries', 'j2', 'completed', ?, 0, 0, 2)",
                    (blob_payload,),
                )
                for idx in range(3):
                    await conn.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('shape-v2-blob-entries', ?, 'passed')",
                        (f"t_pass_{idx}",),
                    )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status)"
                    " VALUES ('shape-v2-blob-entries', 't_skip', 'skipped')"
                )

                # 3. Pending legacy BLOB (denorm_version=2, passed_count=5, 0 test_entries) -> 5
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-v2-blob-col', 'j3', 'completed', ?, 0, 5, 2)",
                    (blob_payload,),
                )

                # 4a. Valid inline-TEXT result_json (denorm_version=2, {"passed_count": 7}) -> 7
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-v2-text', 'j4', 'completed', ?, 0, 0, 2)",
                    (json.dumps({"passed_count": 7}),),
                )
                # 4b. Valid inline-TEXT with trimmed digit-only string -> 9
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-v2-text-str', 'j4b', 'completed', ?, 0, 0, 2)",
                    (json.dumps({"passed_count": " 9 "}),),
                )
                # 4c. Valid inline-TEXT with bool passed_count -> 0 (not int in JSON)
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-bool-text', 'j4c', 'completed', ?, 0, 6, 2)",
                    (json.dumps({"passed_count": True}),),
                )

                # 5a. Invalid TEXT "{bad" -> falls back to r.passed_count (0 / 6)
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-bad-text', 'j5a', 'completed', '{bad', 0, 0, 2)"
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-bad-text-col', 'j5a2', 'completed', '{bad', 0, 6, 2)"
                )
                # 5b. Non-object TEXT "[1,2]" -> falls back to r.passed_count
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-array-text', 'j5b', 'completed', '[1,2]', 0, 0, 2)"
                )
                # 5c. Negative passed_count in TEXT -> 0 (valid object wins over column)
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-neg-text', 'j5c', 'completed', ?, 0, 8, 2)",
                    (json.dumps({"passed_count": -3}),),
                )
                # 5d. NULL result_json (denorm_version=2, passed_count=0) with stale test_entries -> 0
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('shape-null-stale', 'j5d', 'completed', NULL, 0, 0, 2)"
                )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status)"
                    " VALUES ('shape-null-stale', 't_stale', 'passed')"
                )
                await conn.commit()

            totals = await storage.get_report_totals(limit=0)
            by_id = {job["job_id"]: job["passed_count"] for job in totals["jobs"]}
            assert by_id == {
                "shape-v3-blob": 4,
                "shape-v2-blob-entries": 3,
                "shape-v2-blob-col": 5,
                "shape-v2-text": 7,
                "shape-v2-text-str": 9,
                "shape-bool-text": 0,
                "shape-bad-text": 0,
                "shape-bad-text-col": 6,
                "shape-array-text": 0,
                "shape-neg-text": 0,
                "shape-null-stale": 0,
            }
            # shape-v2-blob-entries also has 1 skipped test_entry
            skipped_by_id = {
                job["job_id"]: job["skipped_count"] for job in totals["jobs"]
            }
            assert skipped_by_id["shape-v2-blob-entries"] == 1
            assert skipped_by_id["shape-null-stale"] == 0

    @pytest.mark.asyncio
    async def test_skipped_count_for_skipped_only_and_edge_rows(
        self, setup_test_db: Path
    ) -> None:
        """get_report_totals returns skipped_count from JSON or test_entries without leaking stale rows."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            blob_with_skipped = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "skip-blob-json",
                        "failures": [],
                        "skipped_count": 4,
                        "pad": "x" * 2048,
                    }
                )
            )
            blob_without_skipped = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "skip-blob-te",
                        "failures": [],
                        "pad": "x" * 2048,
                    }
                )
            )
            assert isinstance(blob_with_skipped, bytes)
            assert isinstance(blob_without_skipped, bytes)

            async with storage._connect_db() as conn:
                # 1. Skipped-only BLOB with skipped_count in result_json -> 4
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('skip-blob-json', 'j1', 'completed', ?, 0, 0, ?)",
                    (blob_with_skipped, storage._RESULTS_DENORM_VERSION),
                )
                # 2. Skipped-only BLOB missing skipped_count -> falls back to test_entries (3)
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('skip-blob-te', 'j2', 'completed', ?, 0, 0, ?)",
                    (blob_without_skipped, storage._RESULTS_DENORM_VERSION),
                )
                for idx in range(3):
                    await conn.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('skip-blob-te', ?, 'skipped')",
                        (f"t_skip_{idx}",),
                    )
                # 3. Skipped-only TEXT with int skipped_count -> 5
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('skip-text-int', 'j3', 'completed', ?, 0, 0, 2)",
                    (json.dumps({"skipped_count": 5}),),
                )
                # 4. Skipped-only TEXT with trimmed digit string -> 2
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('skip-text-str', 'j4', 'completed', ?, 0, 0, 2)",
                    (json.dumps({"skipped_count": " 2 "}),),
                )
                # 5. NULL result_json with stale skipped test_entries -> 0
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('skip-null-stale', 'j5', 'completed', NULL, 0, 0, 2)"
                )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status)"
                    " VALUES ('skip-null-stale', 'stale_skip', 'skipped')"
                )
                # 6. Malformed BLOB with stale skipped test_entries -> 0
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('skip-bad-blob', 'j6', 'completed', ?, 0, 0, ?)",
                    (b"{not-valid-json", storage._RESULTS_DENORM_VERSION),
                )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status)"
                    " VALUES ('skip-bad-blob', 'stale_skip', 'skipped')"
                )
                # 7. Malformed TEXT with stale skipped test_entries -> 0
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('skip-bad-text', 'j7', 'completed', '{bad', 0, 0, 2)"
                )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status)"
                    " VALUES ('skip-bad-text', 'stale_skip', 'skipped')"
                )
                await conn.commit()

            totals = await storage.get_report_totals(limit=0)
            by_id = {
                job["job_id"]: (
                    job["failure_count"],
                    job["passed_count"],
                    job["skipped_count"],
                )
                for job in totals["jobs"]
            }
            assert by_id == {
                "skip-blob-json": (0, 0, 4),
                "skip-blob-te": (0, 0, 3),
                "skip-text-int": (0, 0, 5),
                "skip-text-str": (0, 0, 2),
                "skip-null-stale": (0, 0, 0),
                "skip-bad-blob": (0, 0, 0),
                "skip-bad-text": (0, 0, 0),
            }

    @pytest.mark.asyncio
    async def test_get_report_totals_paginates_before_test_entries_and_payloads(
        self, setup_test_db: Path
    ) -> None:
        """Main SELECT never touches test_entries; batched fallback runs ONLY for page rows."""
        main_queries: list[tuple[str, Any]] = []
        traced_sql: list[str] = []
        orig_connect = storage._connect_db

        @asynccontextmanager
        async def _capturing_connect():
            async with orig_connect() as db:
                await db.set_trace_callback(traced_sql.append)
                orig_execute = db.execute

                async def _spy_execute(sql: str, parameters: Any = ()):
                    if "FROM results r" in sql and "result_json_type" in sql:
                        main_queries.append((sql, parameters))
                    return await orig_execute(sql, parameters)

                db.execute = _spy_execute  # type: ignore[method-assign]
                yield db

        with patch.object(storage, "DB_PATH", setup_test_db):
            blob_payload = storage._encode_result_text(
                json.dumps({"job_name": "legacy", "failures": [], "pad": "x" * 2048})
            )
            assert isinstance(blob_payload, bytes)

            async with orig_connect() as conn:
                for idx, (job_id, created_at) in enumerate(
                    [
                        ("legacy-newest", "2026-03-03T10:00:00"),
                        ("legacy-middle", "2026-03-02T10:00:00"),
                        ("legacy-oldest", "2026-03-01T10:00:00"),
                    ]
                ):
                    await conn.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version, created_at)"
                        " VALUES (?, ?, 'completed', ?, 0, 0, 2, ?)",
                        (job_id, f"job-{idx}", blob_payload, created_at),
                    )
                    for t_idx in range(idx + 2):
                        await conn.execute(
                            "INSERT INTO test_entries (job_id, test_name, status)"
                            " VALUES (?, ?, 'passed')",
                            (job_id, f"t_pass_{t_idx}"),
                        )
                    await conn.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES (?, 't_skip_0', 'skipped')",
                        (job_id,),
                    )
                await conn.commit()

            with patch.object(storage, "_connect_db", _capturing_connect):
                result = await storage.get_report_totals(limit=1, offset=0)

            assert result["total_jobs"] == 3
            assert result["total_details"] == 3
            assert len(result["jobs"]) == 1
            assert result["jobs"][0]["job_id"] == "legacy-newest"
            assert result["jobs"][0]["passed_count"] == 2
            assert result["jobs"][0]["skipped_count"] == 1

            # Main SELECT EXPLAIN QUERY PLAN must never reference test_entries
            assert len(main_queries) == 1
            sql, params = main_queries[0]
            assert "test_entries" not in sql
            async with orig_connect() as db:
                plan_rows = await (
                    await db.execute(f"EXPLAIN QUERY PLAN {sql}", params)
                ).fetchall()
            plan = "\n".join(row["detail"] for row in plan_rows)
            assert "test_entries" not in plan, plan

            # Per-page passed/skipped test_entries fallback and result_json fetches
            # must ONLY reference the 1 page job; any off-page pending v2 BLOB lookup
            # is strictly scoped to status = 'failed' for page-independent total_failures.
            te_traces = [s for s in traced_sql if "FROM test_entries" in s]
            page_te_traces = [
                s for s in te_traces if "'passed'" in s or "'skipped'" in s
            ]
            assert len(page_te_traces) == 1, page_te_traces
            assert "legacy-newest" in page_te_traces[0]
            assert "legacy-middle" not in page_te_traces[0]
            assert "legacy-oldest" not in page_te_traces[0]
            offpage_te_traces = [s for s in te_traces if s not in page_te_traces]
            assert len(offpage_te_traces) == 1, offpage_te_traces
            assert "status = 'failed'" in offpage_te_traces[0]
            assert "'passed'" not in offpage_te_traces[0]
            assert "'skipped'" not in offpage_te_traces[0]

            payload_traces = [
                s for s in traced_sql if "SELECT job_id, result_json FROM results" in s
            ]
            assert len(payload_traces) == 1, payload_traces
            assert "legacy-newest" in payload_traces[0]
            assert "legacy-middle" not in payload_traces[0]
            assert "legacy-oldest" not in payload_traces[0]

    @pytest.mark.asyncio
    async def test_get_report_totals_zero_test_entries_queries_when_no_fallback_needed(
        self, setup_test_db: Path
    ) -> None:
        """Normal v3 BLOBs avoid result_json fetches; text/null-only pages skip test_entries."""
        traced_sql: list[str] = []
        orig_connect = storage._connect_db

        @asynccontextmanager
        async def _capturing_connect():
            async with orig_connect() as db:
                await db.set_trace_callback(traced_sql.append)
                yield db

        with patch.object(storage, "DB_PATH", setup_test_db):
            normal_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "v3-normal",
                        "failures": [],
                        "skipped_count": 0,
                        "pad": "x" * 2048,
                    }
                )
            )
            assert isinstance(normal_blob, bytes)
            async with orig_connect() as conn:
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version, created_at)"
                    " VALUES ('v3-pass', 'j1', 'completed', ?, 0, 5, ?, '2026-03-05T10:00:00')",
                    (normal_blob, storage._RESULTS_DENORM_VERSION),
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version, created_at)"
                    " VALUES ('v3-fail', 'j2', 'completed', ?, 1, 0, ?, '2026-03-04T10:00:00')",
                    (normal_blob, storage._RESULTS_DENORM_VERSION),
                )
                await conn.execute(
                    "INSERT INTO failure_history"
                    " (job_id, job_name, build_number, test_name, error_signature)"
                    " VALUES ('v3-fail', 'j2', 1, 'test_a', 'sig_a')"
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version, created_at)"
                    " VALUES ('text-row', 'j3', 'completed', ?, 0, 0, 2, '2026-03-03T10:00:00')",
                    (json.dumps({"passed_count": 3, "skipped_count": 1}),),
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version, created_at)"
                    " VALUES ('null-row', 'j4', 'completed', NULL, 0, 0, 2, '2026-03-02T10:00:00')"
                )
                # Off-page BLOB must never appear in test_entries or payload queries
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version, created_at)"
                    " VALUES ('v3-offpage', 'j5', 'completed', ?, 0, 9, ?, '2026-03-01T10:00:00')",
                    (normal_blob, storage._RESULTS_DENORM_VERSION),
                )
                await conn.commit()

            with patch.object(storage, "_connect_db", _capturing_connect):
                totals = await storage.get_report_totals(limit=4, offset=0)

            assert {
                j["job_id"]: (j["failure_count"], j["passed_count"], j["skipped_count"])
                for j in totals["jobs"]
            } == {
                "v3-pass": (0, 5, 0),
                "v3-fail": (1, 0, 0),
                "text-row": (0, 3, 1),
                "null-row": (0, 0, 0),
            }
            # Zero result_json payload queries for normal passing/failing BLOBs or off-page rows
            payload_traces = [
                s for s in traced_sql if "SELECT job_id, result_json FROM results" in s
            ]
            assert len(payload_traces) == 1, payload_traces
            assert "text-row" in payload_traces[0]
            assert "v3-pass" not in payload_traces[0]
            assert "v3-fail" not in payload_traces[0]
            assert "null-row" not in payload_traces[0]
            assert "v3-offpage" not in payload_traces[0]

            # One covering-index test_entries check for on-page BLOBs only (zero off-page rows)
            te_traces = [s for s in traced_sql if "FROM test_entries" in s]
            assert len(te_traces) == 1, te_traces
            assert "status = 'skipped'" in te_traces[0]
            assert "v3-pass" in te_traces[0]
            assert "v3-fail" in te_traces[0]
            assert "v3-offpage" not in te_traces[0]
            assert "text-row" not in te_traces[0]
            assert "null-row" not in te_traces[0]

            # A page with only TEXT/NULL rows runs ZERO test_entries queries
            traced_sql.clear()
            with patch.object(storage, "_connect_db", _capturing_connect):
                text_only = await storage.get_report_totals(limit=2, offset=2)
            assert [j["job_id"] for j in text_only["jobs"]] == ["text-row", "null-row"]
            assert [s for s in traced_sql if "test_entries" in s] == []

    @pytest.mark.asyncio
    async def test_oversized_digit_strings_in_counts_return_zero(
        self, setup_test_db: Path
    ) -> None:
        """Oversized digit strings (> sys int_max_str_digits) return 0 without ValueError."""
        huge = "9" * 10000
        assert (
            storage._extract_positive_count({"passed_count": huge}, "passed_count") == 0
        )
        assert (
            storage._extract_positive_count({"skipped_count": huge}, "skipped_count")
            == 0
        )
        assert (
            storage._extract_positive_count(
                {"passed_count": "123456789012345678"}, "passed_count"
            )
            == 123456789012345678
        )

        with patch.object(storage, "DB_PATH", setup_test_db):
            huge_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "huge-blob",
                        "failures": [],
                        "skipped_count": huge,
                        "pad": "x" * 2048,
                    }
                )
            )
            assert isinstance(huge_blob, bytes)
            async with storage._connect_db() as conn:
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('huge-text', 'j1', 'completed', ?, 0, 0, 2)",
                    (json.dumps({"passed_count": huge, "skipped_count": huge}),),
                )
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('huge-blob', 'j2', 'completed', ?, 0, 0, ?)",
                    (huge_blob, storage._RESULTS_DENORM_VERSION),
                )
                await conn.commit()

            totals = await storage.get_report_totals(limit=0)
            assert {
                j["job_id"]: (j["passed_count"], j["skipped_count"])
                for j in totals["jobs"]
            } == {
                "huge-text": (0, 0),
                "huge-blob": (0, 0),
            }

    @pytest.mark.asyncio
    async def test_explicit_zero_skipped_count_in_blob_does_not_fallback_to_stale_test_entries(
        self, setup_test_db: Path
    ) -> None:
        """Explicit skipped_count=0 in BLOB wins over stale test_entries; omitted key still falls back."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            explicit_zero_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "explicit-zero",
                        "failures": [],
                        "skipped_count": 0,
                        "pad": "x" * 2048,
                    }
                )
            )
            legacy_omitted_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "legacy-omitted",
                        "failures": [],
                        "pad": "x" * 2048,
                    }
                )
            )
            null_key_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "null-key",
                        "failures": [],
                        "skipped_count": None,
                        "pad": "x" * 2048,
                    }
                )
            )
            assert isinstance(explicit_zero_blob, bytes)
            assert isinstance(legacy_omitted_blob, bytes)
            assert isinstance(null_key_blob, bytes)

            async with storage._connect_db() as conn:
                for job_id, payload in [
                    ("explicit-zero", explicit_zero_blob),
                    ("legacy-omitted", legacy_omitted_blob),
                    ("null-key", null_key_blob),
                ]:
                    await conn.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES (?, ?, 'completed', ?, 0, 5, ?)",
                        (job_id, job_id, payload, storage._RESULTS_DENORM_VERSION),
                    )
                    for idx in range(3):
                        await conn.execute(
                            "INSERT INTO test_entries (job_id, test_name, status)"
                            " VALUES (?, ?, 'skipped')",
                            (job_id, f"stale_skip_{idx}"),
                        )
                await conn.commit()

            totals = await storage.get_report_totals(limit=0)
            assert {j["job_id"]: j["skipped_count"] for j in totals["jobs"]} == {
                "explicit-zero": 0,
                "legacy-omitted": 3,
                "null-key": 3,
            }

    @pytest.mark.asyncio
    async def test_minimal_blob_fetching_and_off_event_loop_parsing(
        self, setup_test_db: Path
    ) -> None:
        """Only skipped-only and skipped-entry BLOBs fetch result_json, parsed via asyncio.to_thread."""
        traced_sql: list[str] = []
        orig_connect = storage._connect_db

        @asynccontextmanager
        async def _capturing_connect():
            async with orig_connect() as db:
                await db.set_trace_callback(traced_sql.append)
                yield db

        with patch.object(storage, "DB_PATH", setup_test_db):
            normal_blob = storage._encode_result_text(
                json.dumps({"job_name": "normal", "failures": [], "pad": "x" * 2048})
            )
            skipped_only_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "skip-only",
                        "failures": [],
                        "skipped_count": 4,
                        "pad": "x" * 2048,
                    }
                )
            )
            with_skip_entries_blob = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "with-skip-te",
                        "failures": [],
                        "skipped_count": 2,
                        "pad": "x" * 2048,
                    }
                )
            )
            assert isinstance(normal_blob, bytes)
            assert isinstance(skipped_only_blob, bytes)
            assert isinstance(with_skip_entries_blob, bytes)

            async with orig_connect() as conn:
                # Normal passing v3 BLOB (no skipped test_entries) -> NO result_json fetch
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('v3-pass-only', 'j1', 'completed', ?, 0, 8, ?)",
                    (normal_blob, storage._RESULTS_DENORM_VERSION),
                )
                # Normal failing v3 BLOB (no skipped test_entries) -> NO result_json fetch
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('v3-fail-only', 'j2', 'completed', ?, 1, 0, ?)",
                    (normal_blob, storage._RESULTS_DENORM_VERSION),
                )
                await conn.execute(
                    "INSERT INTO failure_history"
                    " (job_id, job_name, build_number, test_name, error_signature)"
                    " VALUES ('v3-fail-only', 'j2', 1, 'test_x', 'sig_x')"
                )
                # Skipped-only BLOB (0 failures, 0 passed, no test_entries) -> MUST fetch
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('v3-skip-only', 'j3', 'completed', ?, 0, 0, ?)",
                    (skipped_only_blob, storage._RESULTS_DENORM_VERSION),
                )
                # Passing BLOB with skipped test_entries -> MUST fetch
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('v3-has-skip-te', 'j4', 'completed', ?, 0, 5, ?)",
                    (with_skip_entries_blob, storage._RESULTS_DENORM_VERSION),
                )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status)"
                    " VALUES ('v3-has-skip-te', 't_skip', 'skipped')"
                )
                await conn.commit()

            to_thread_calls: list[Any] = []
            orig_to_thread = asyncio.to_thread

            async def _spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
                to_thread_calls.append(func)
                return await orig_to_thread(func, *args, **kwargs)

            with (
                patch.object(storage, "_connect_db", _capturing_connect),
                patch.object(storage.asyncio, "to_thread", _spy_to_thread),
            ):
                totals = await storage.get_report_totals(limit=0)

            assert {
                j["job_id"]: (j["failure_count"], j["passed_count"], j["skipped_count"])
                for j in totals["jobs"]
            } == {
                "v3-pass-only": (0, 8, 0),
                "v3-fail-only": (1, 0, 0),
                "v3-skip-only": (0, 0, 4),
                "v3-has-skip-te": (0, 5, 2),
            }

            payload_traces = [
                s for s in traced_sql if "SELECT job_id, result_json FROM results" in s
            ]
            assert len(payload_traces) == 1, payload_traces
            assert "v3-pass-only" not in payload_traces[0]
            assert "v3-fail-only" not in payload_traces[0]
            assert "v3-skip-only" in payload_traces[0]
            assert "v3-has-skip-te" in payload_traces[0]

            assert to_thread_calls == [storage._parse_report_page_counts]

            # When page has ONLY normal v3 passing/failing BLOBs, ZERO result_json queries
            traced_sql.clear()
            to_thread_calls.clear()
            with (
                patch.object(storage, "_connect_db", _capturing_connect),
                patch.object(storage.asyncio, "to_thread", _spy_to_thread),
            ):
                normal_only = await storage.get_report_totals(
                    test_result="has_failures", limit=0
                )
            assert [j["job_id"] for j in normal_only["jobs"]] == ["v3-fail-only"]
            assert [
                s for s in traced_sql if "SELECT job_id, result_json FROM results" in s
            ] == []
            assert to_thread_calls == []

    @pytest.mark.asyncio
    async def test_get_report_totals_uses_read_snapshot_transaction(
        self, setup_test_db: Path
    ) -> None:
        """get_report_totals wraps all reads in BEGIN DEFERRED + ROLLBACK with no data_version bump."""
        traced_sql: list[str] = []
        in_tx_after: list[bool] = []
        orig_connect = storage._connect_db

        @asynccontextmanager
        async def _capturing_connect():
            async with orig_connect() as db:
                await db.set_trace_callback(traced_sql.append)
                try:
                    yield db
                finally:
                    in_tx_after.append(db.in_transaction)

        with patch.object(storage, "DB_PATH", setup_test_db):
            blob_payload = storage._encode_result_text(
                json.dumps(
                    {
                        "job_name": "snap-job",
                        "failures": [],
                        "skipped_count": 1,
                        "pad": "x" * 2048,
                    }
                )
            )
            assert isinstance(blob_payload, bytes)
            async with orig_connect() as conn:
                await conn.execute(
                    "INSERT INTO results"
                    " (job_id, job_name, status, result_json, failure_count,"
                    " passed_count, denorm_version)"
                    " VALUES ('snap-job', 'j1', 'completed', ?, 0, 0, ?)",
                    (blob_payload, storage._RESULTS_DENORM_VERSION),
                )
                await conn.commit()

            async with orig_connect() as observer:
                dv_before = (
                    await (await observer.execute("PRAGMA data_version")).fetchone()
                )[0]

                with patch.object(storage, "_connect_db", _capturing_connect):
                    totals = await storage.get_report_totals(limit=0)

                dv_after = (
                    await (await observer.execute("PRAGMA data_version")).fetchone()
                )[0]

            assert totals["total_jobs"] == 1
            assert totals["jobs"][0]["skipped_count"] == 1
            assert dv_after == dv_before
            assert in_tx_after == [False]

            begin_idx = next(
                i for i, s in enumerate(traced_sql) if s.strip() == "BEGIN DEFERRED"
            )
            rollback_idx = next(
                i for i, s in enumerate(traced_sql) if s.strip() == "ROLLBACK"
            )
            main_idx = next(
                i
                for i, s in enumerate(traced_sql)
                if "FROM results r" in s and "result_json_type" in s
            )
            te_idx = next(
                i for i, s in enumerate(traced_sql) if "FROM test_entries" in s
            )
            payload_idx = next(
                i
                for i, s in enumerate(traced_sql)
                if "SELECT job_id, result_json FROM results" in s
            )
            assert begin_idx < main_idx < te_idx < payload_idx < rollback_idx
