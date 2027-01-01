"""Tests for reports storage queries and HTTP endpoints."""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import storage

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN_KEY}"}
_REPORT_ENDPOINTS = (
    "/api/reports/totals",
    "/api/reports/classification-overrides",
    "/api/reports/issues-created",
)


def _make_blob(payload: dict[str, Any]) -> bytes:
    """Encode a dict into a compressed zstd BLOB (pads to ensure BLOB encoding)."""
    blob = storage._encode_result_text(json.dumps({"pad": "x" * 2048, **payload}))
    assert isinstance(blob, bytes)
    return blob


def _fh(
    tname: str,
    sig: str = "",
    *,
    sig_v2: str | None = None,
    cls: str = "CODE ISSUE",
    pat: str = "",
    cjob: str = "",
    cbn: int = 0,
) -> tuple:
    return (tname, sig, sig_v2, cls, pat, cjob, cbn)


def _rev(
    tname: str,
    user: str = "alice",
    *,
    cjob: str = "",
    cbn: int = 0,
    updated_at: str | None = None,
) -> tuple:
    return (tname, user, cjob, cbn, updated_at)


def _ov(
    tname: str,
    cls: str = "PRODUCT BUG",
    orig_cls: str = "CODE ISSUE",
    *,
    cjob: str = "",
    cbn: int = 0,
    pat: str = "",
    orig_pat: str = "",
    sig: str = "",
    sig_v2: str | None = None,
    created_by: str = "alice",
    is_cf: int = 0,
    created_at: str | None = None,
) -> tuple:
    return (
        tname,
        cjob,
        cbn,
        cls,
        orig_cls,
        pat,
        orig_pat,
        sig,
        sig_v2,
        created_by,
        is_cf,
        created_at,
    )


async def _insert_raw_result(
    conn,
    job_id: str,
    job_name: str,
    result_json: Any,
    *,
    status: str = "completed",
    failure_count: int = 0,
    passed_count: int = 0,
    denorm_version: int = 2,
    created_at: str | None = None,
) -> None:
    cols = "job_id, job_name, status, result_json, failure_count, passed_count, denorm_version"
    vals: list[Any] = [
        job_id,
        job_name,
        status,
        result_json,
        failure_count,
        passed_count,
        denorm_version,
    ]
    if created_at is not None:
        cols += ", created_at"
        vals.append(created_at)
    placeholders = ", ".join("?" for _ in vals)
    await conn.execute(f"INSERT INTO results ({cols}) VALUES ({placeholders})", vals)


async def _seed_override_job(
    job_id: str,
    job_name: str,
    *,
    build_number: int = 1,
    analysis_state: str | None = None,
    submitted_by: str | None = None,
    team: str | None = None,
    labels: list[str] | None = None,
    fh_rows: list[tuple] = (),
    reviews: list[tuple] = (),
    overrides: list[tuple] = (),
    test_entries: list[tuple[str, str]] = (),
) -> None:
    payload: dict[str, Any] = {
        "job_name": job_name,
        "build_number": build_number,
        "failures": [],
    }
    if analysis_state is not None:
        payload["analysis_state"] = analysis_state
    if submitted_by is not None:
        payload["request_params"] = {"submitted_by": submitted_by}
    await storage.save_result(
        job_id=job_id,
        jenkins_url=f"https://jenkins.example.com/job/{job_name}/{build_number}/",
        status="completed",
        result=payload,
    )
    if team is not None or labels is not None:
        await storage.set_job_metadata(job_name, team=team, labels=labels)
    async with storage._connect_db() as conn:
        for tname, sig, sig_v2, cls, pat, cjob, cbn in fh_rows:
            await conn.execute(
                "INSERT INTO failure_history"
                " (job_id, job_name, build_number, test_name, error_message,"
                "  error_signature, error_signature_v2, classification, pattern,"
                "  child_job_name, child_build_number)"
                " VALUES (?, ?, ?, ?, 'err', ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    job_name,
                    build_number,
                    tname,
                    sig,
                    sig_v2,
                    cls,
                    pat,
                    cjob,
                    cbn,
                ),
            )
        for tname, user, cjob, cbn, updated_at in reviews:
            cols = "job_id, test_name, child_job_name, child_build_number, reviewed, username"
            vals: list[Any] = [job_id, tname, cjob, cbn, 1, user]
            if updated_at:
                cols += ", updated_at"
                vals.append(updated_at)
            await conn.execute(
                f"INSERT INTO failure_reviews ({cols}) VALUES ({', '.join('?' for _ in vals)})",
                vals,
            )
        for (
            tname,
            cjob,
            cbn,
            cls,
            orig_cls,
            pat,
            orig_pat,
            sig,
            sig_v2,
            created_by,
            is_cf,
            created_at,
        ) in overrides:
            cols = (
                "test_name, job_name, child_build_number, classification, original_classification,"
                " pattern, original_pattern, error_signature, error_signature_v2, created_by,"
                " job_id, visible, is_carried_forward"
            )
            vals = [
                tname,
                cjob,
                cbn,
                cls,
                orig_cls,
                pat,
                orig_pat,
                sig,
                sig_v2,
                created_by,
                job_id,
                1,
                is_cf,
            ]
            if created_at:
                cols += ", created_at"
                vals.append(created_at)
            await conn.execute(
                f"INSERT INTO test_classifications ({cols}) VALUES ({', '.join('?' for _ in vals)})",
                vals,
            )
        for tname, status in test_entries:
            await conn.execute(
                "INSERT INTO test_entries (job_id, test_name, status) VALUES (?, ?, ?)",
                (job_id, tname, status),
            )
        await conn.commit()


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


@pytest.fixture
async def populated_db(setup_test_db: Path):
    """DB with sample completed+failed jobs, review, override, issue comment, and tags."""
    with patch.object(storage, "DB_PATH", setup_test_db):
        await storage.save_result(
            job_id="job-1",
            jenkins_url="https://jenkins.example.com/job/test/1/",
            status="completed",
            result={
                "job_name": "test-job",
                "build_number": 42,
                "failures": [
                    {
                        "test_name": "test_foo",
                        "error": "AssertionError",
                        "analysis": {"classification": "CODE ISSUE"},
                    }
                ],
            },
        )
        async with storage._connect_db() as conn:
            await conn.execute(
                "INSERT INTO failure_history (job_id, job_name, build_number, test_name, error_message, error_signature, classification)"
                " VALUES ('job-1', 'test-job', 42, 'test_foo', 'AssertionError', 'sig1', 'CODE ISSUE')"
            )
            await conn.execute(
                "INSERT INTO failure_reviews (job_id, test_name, reviewed, username) VALUES ('job-1', 'test_foo', 1, 'tester')"
            )
            await conn.execute(
                "INSERT INTO test_classifications (test_name, job_name, classification, original_classification, created_by, job_id, visible)"
                " VALUES ('test_foo', '', 'PRODUCT BUG', 'CODE ISSUE', 'reviewer', 'job-1', 1)"
            )
            await conn.commit()

        await storage.add_comment(
            job_id="job-1",
            test_name="test_foo",
            comment="GitHub Issue [GH-123]: [Fix the bug](https://github.com/org/repo/issues/123)",
            username="creator",
        )
        await storage.set_job_metadata("tagged-job", labels=["nightly", "smoke"])
        await storage.save_result(
            job_id="job-2",
            jenkins_url="https://jenkins.example.com/job/test/2/",
            status="failed",
            result={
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
            },
        )
        yield setup_test_db


class TestReportTotals:
    @pytest.mark.asyncio
    async def test_empty_db_all_reports(self, setup_test_db: Path) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            totals = await storage.get_report_totals()
            assert (
                totals["total_jobs"],
                totals["total_failures"],
                totals["total_reviewed"],
                totals["jobs"],
            ) == (0, 0, 0, [])

            ov = await storage.get_report_classification_overrides()
            assert (
                ov["total"],
                ov["groups"],
                ov["details"],
                ov["human_reviewed"],
                ov["auto_reviewed"],
                ov["human_ai_accuracy_pct"],
                ov["reviewed_groups"],
                ov["overridden_groups"],
                ov["group_accuracy_pct"],
            ) == (0, [], [], 0, 0, 0, 0, 0, 0)

            issues = await storage.get_report_issues_created()
            assert (issues["total"], issues["issues"]) == (0, [])

    @pytest.mark.asyncio
    async def test_totals_filters_boundary_and_pagination(
        self, populated_db: Path
    ) -> None:
        with patch.object(storage, "DB_PATH", populated_db):
            cases = [
                ({}, 1, {"test-job"}),
                ({"date_from": "2099-01-01"}, 0, set()),
                ({"team": "nonexistent"}, 0, set()),
                ({"status": ["completed"]}, 1, {"test-job"}),
                ({"status": ["failed"]}, 1, {"tagged-job"}),
                ({"status": ["completed", "failed"]}, 2, {"test-job", "tagged-job"}),
                ({"status": ["running"]}, 0, set()),
                ({"status": ["failed"], "tags": ["nightly"]}, 1, {"tagged-job"}),
                ({"status": ["failed"], "tags": ["nonexistent"]}, 0, set()),
                ({"review_status": "reviewed"}, 1, {"test-job"}),
                ({"review_status": ""}, 1, {"test-job"}),
                (
                    {"status": ["completed", "failed"], "review_status": "reviewed"},
                    1,
                    {"test-job"},
                ),
                (
                    {
                        "status": ["completed", "failed"],
                        "review_status": "not_reviewed",
                    },
                    1,
                    {"tagged-job"},
                ),
            ]
            for kwargs, exp_total, exp_names in cases:
                res = await storage.get_report_totals(**kwargs)
                assert res["total_jobs"] == exp_total, kwargs
                assert {j["job_name"] for j in res["jobs"]} == exp_names, kwargs

            base = await storage.get_report_totals()
            assert (
                base["total_failures"],
                base["total_reviewed"],
                base["jobs"][0]["build_number"],
            ) == (1, 1, 42)
            # Same-day from boundary includes the record
            assert (
                await storage.get_report_totals(
                    date_from=base["jobs"][0]["created_at"][:10]
                )
            )["total_jobs"] == 1
            # Pagination preserves totals even when offset is beyond page
            p0 = await storage.get_report_totals(limit=1, offset=0)
            p_empty = await storage.get_report_totals(limit=1, offset=10)
            assert len(p0["jobs"]) == 1 and p0["total_details"] == 1
            assert p_empty["jobs"] == [] and p_empty["total_jobs"] == 1

    @pytest.mark.asyncio
    async def test_report_totals_page_independent_without_failure_history(
        self, setup_test_db: Path
    ) -> None:
        """Totals & reviewed counts match across pages for submitted/text/legacy-v2 rows without failure_history."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="rep-submitted-te",
                status="completed",
                result={
                    "job_name": "submitted-no-fh",
                    "build_number": 1,
                    "analysis_state": "submitted",
                    "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                    "pad": "p" * 2048,
                },
            )
            inline_text = {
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
            legacy_blob = _make_blob(
                {
                    "job_name": "legacy-v2-te",
                    "build_number": 3,
                    "failures": [{"test_name": "l1"}, {"test_name": "l2"}],
                }
            )
            async with storage._connect_db() as conn:
                await conn.execute(
                    "UPDATE results SET created_at = '2026-03-03T10:00:00' WHERE job_id = 'rep-submitted-te'"
                )
                await _insert_raw_result(
                    conn,
                    "rep-text-no-fh",
                    "text-no-fh",
                    json.dumps(inline_text),
                    created_at="2026-03-02T10:00:00",
                )
                await _insert_raw_result(
                    conn,
                    "rep-legacy-v2-te",
                    "legacy-v2-te",
                    legacy_blob,
                    created_at="2026-03-01T10:00:00",
                )
                await conn.executemany(
                    "INSERT INTO test_entries (job_id, test_name, status) VALUES (?, ?, 'failed')",
                    [
                        ("rep-submitted-te", "t1"),
                        ("rep-submitted-te", "t2"),
                        ("rep-legacy-v2-te", "l1"),
                        ("rep-legacy-v2-te", "l2"),
                    ],
                )
                await conn.executemany(
                    "INSERT INTO failure_reviews (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                    " VALUES (?, ?, ?, ?, 1, 'reviewer')",
                    [
                        ("rep-submitted-te", "t1", "", 0),
                        ("rep-submitted-te", "t_stale", "", 0),
                        ("rep-text-no-fh", "c1", "child-x", 7),
                        ("rep-text-no-fh", "t_stale", "", 0),
                    ],
                )
                await conn.commit()

            for rs, exp_jobs, exp_fails, exp_revs in (
                ("", 3, 6, 2),
                ("has_unreviewed", 3, 6, 2),
                ("reviewed", 2, 4, 2),
            ):
                unpaged = await storage.get_report_totals(review_status=rs, limit=0)
                assert (
                    unpaged["total_jobs"],
                    unpaged["total_failures"],
                    unpaged["total_reviewed"],
                ) == (exp_jobs, exp_fails, exp_revs), rs
                for offset in range(exp_jobs):
                    page = await storage.get_report_totals(
                        review_status=rs, limit=1, offset=offset
                    )
                    assert (
                        page["total_jobs"],
                        page["total_failures"],
                        page["total_reviewed"],
                    ) == (exp_jobs, exp_fails, exp_revs), (rs, offset)
                    assert len(page["jobs"]) == 1

            unfiltered = await storage.get_report_totals(limit=0)
            assert {
                j["job_id"]: (j["failure_count"], j["reviewed_count"])
                for j in unfiltered["jobs"]
            } == {
                "rep-submitted-te": (2, 1),
                "rep-text-no-fh": (2, 1),
                "rep-legacy-v2-te": (2, 0),
            }

    @pytest.mark.asyncio
    async def test_reviewed_counts_and_breakdown_group_by_job_without_quadratic_rescan(
        self, setup_test_db: Path
    ) -> None:
        """_count_reviewed_tests and _get_analyzed_reviewed_breakdown group by job_id once (EXPLAIN QUERY PLAN)."""
        from rootcoz.job_filters import JobFilters

        with patch.object(storage, "DB_PATH", setup_test_db):
            for jid, jname, bn, count in (
                ("perf-full", "job-full-many", 10, 15),
                ("perf-part", "job-part-many", 11, 10),
            ):
                payload = {
                    "job_name": jname,
                    "build_number": bn,
                    "failures": [{"test_name": f"{jid}_t_{i}"} for i in range(count)],
                    "pad": "p" * 2048,
                }
                await storage.save_result(
                    job_id=jid, status="completed", result=payload
                )
                await storage.populate_failure_history(jid, payload)

            async with storage._connect_db() as conn:
                await conn.executemany(
                    "INSERT INTO failure_reviews (job_id, test_name, reviewed, username, updated_at) VALUES (?, ?, 1, ?, ?)",
                    [
                        *[
                            (
                                "perf-full",
                                f"perf-full_t_{i}",
                                storage.AI_SYSTEM_USERNAME if i < 5 else "alice",
                                "2026-03-10 12:00:00",
                            )
                            for i in range(15)
                        ],
                        *[
                            (
                                "perf-part",
                                f"perf-part_t_{i}",
                                storage.AI_SYSTEM_USERNAME if i < 2 else "bob",
                                "2026-01-05 12:00:00"
                                if i < 2
                                else "2026-03-10 12:00:00",
                            )
                            for i in range(6)
                        ],
                    ],
                )
                await conn.commit()

            async with storage._connect_db() as db:
                for flt, exp_total, exp_auto, exp_human in (
                    (JobFilters(review_status="fully_reviewed"), 15, 5, 10),
                    (JobFilters(review_status="partially_reviewed"), 6, 2, 4),
                    (
                        JobFilters(
                            review_status="partially_reviewed", date_from="2026-03-01"
                        ),
                        4,
                        0,
                        4,
                    ),
                ):
                    assert (
                        await storage._count_reviewed_tests(db, filters=flt)
                        == exp_total
                    )
                    bd = await storage._get_analyzed_reviewed_breakdown(db, filters=flt)
                    assert (bd["auto_reviewed"], bd["human_reviewed"]) == (
                        exp_auto,
                        exp_human,
                    )

                captured: list[tuple[str, Any]] = []
                orig_execute = db.execute

                async def _spy_execute(sql: str, parameters: Any = ()):
                    if "FROM failure_reviews" in sql and "GROUP BY fr.job_id" in sql:
                        captured.append((sql, parameters))
                    return await orig_execute(sql, parameters)

                db.execute = _spy_execute  # type: ignore[method-assign]
                try:
                    full_flt = JobFilters(review_status="fully_reviewed")
                    assert (
                        await storage._count_reviewed_tests(db, filters=full_flt) == 15
                    )
                    assert (
                        await storage._get_analyzed_reviewed_breakdown(
                            db, filters=full_flt
                        )
                    )["human_reviewed"] == 10
                finally:
                    db.execute = orig_execute  # type: ignore[method-assign]

                assert len(captured) == 3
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


class TestReportOverrides:
    @pytest.mark.asyncio
    async def test_populated_filters(self, populated_db: Path) -> None:
        with patch.object(storage, "DB_PATH", populated_db):
            res = await storage.get_report_classification_overrides()
            assert res["total"] >= 1 and len(res["groups"]) >= 1
            d = res["details"][0]
            assert (
                d["test_name"],
                d["from_classification"],
                d["to_classification"],
                d["overridden_by"],
            ) == (
                "test_foo",
                "CODE ISSUE",
                "PRODUCT BUG",
                "reviewer",
            )
            assert res["total_reviewed"] >= 1 and 0 <= res["ai_accuracy_pct"] <= 100
            no_sub = await storage.get_report_classification_overrides(
                submitters={"nobody-by-that-name"}
            )
            assert (no_sub["total"], no_sub["total_reviewed"]) == (0, 0)
            assert (
                await storage.get_report_classification_overrides(
                    date_from="2099-01-01"
                )
            )["total"] == 0
            exc = await storage.get_report_classification_overrides(
                exclude_tags=["nonexistent-tag"]
            )
            assert any(row["test_name"] == "test_foo" for row in exc["details"])

    @pytest.mark.asyncio
    async def test_same_classification_excluded_and_latest_override_wins(
        self, populated_db: Path
    ) -> None:
        with patch.object(storage, "DB_PATH", populated_db):
            async with storage._connect_db() as conn:
                await conn.execute(
                    "INSERT INTO test_classifications (test_name, job_name, classification, original_classification, created_by, job_id, visible)"
                    " VALUES ('test_foo', '', 'CODE ISSUE', 'CODE ISSUE', 'confirmer', 'job-1', 1)"
                )
                await conn.execute(
                    "INSERT INTO test_classifications (test_name, job_name, classification, original_classification, created_by, job_id, visible, created_at)"
                    " VALUES ('test_foo', '', 'INFRASTRUCTURE', 'PRODUCT BUG', 'reviewer2', 'job-1', 1, datetime('now', '+1 minute'))"
                )
                await conn.commit()

            res = await storage.get_report_classification_overrides()
            assert all(
                d["from_classification"] != d["to_classification"]
                for d in res["details"]
            )
            foo = [d for d in res["details"] if d["test_name"] == "test_foo"]
            assert len(foo) == 1 and (
                foo[0]["to_classification"],
                foo[0]["overridden_by"],
            ) == ("INFRASTRUCTURE", "reviewer2")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["auto_review", "submitted", "pattern_only"])
    async def test_auto_review_submitted_and_pattern_override_accuracy_separation(
        self, setup_test_db: Path, case: str
    ) -> None:
        """Auto-reviews, submitted runs, and pattern-only overrides do not skew human/group accuracy."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            if case == "auto_review":
                await _seed_override_job(
                    "job-auto",
                    "auto-job",
                    fh_rows=[
                        _fh("test_auto", "sig_auto"),
                        _fh("test_human", "sig_human"),
                    ],
                    reviews=[
                        _rev("test_auto", storage.AI_SYSTEM_USERNAME),
                        _rev("test_human"),
                    ],
                    overrides=[_ov("test_human")],
                )
                r = await storage.get_report_classification_overrides()
                assert (
                    r["total_reviewed"],
                    r["ai_accuracy_pct"],
                    r["human_reviewed"],
                    r["auto_reviewed"],
                    r["human_ai_accuracy_pct"],
                    r["reviewed_groups"],
                    r["overridden_groups"],
                    r["group_accuracy_pct"],
                ) == (2, 50.0, 1, 1, 0.0, 1, 1, 0.0)
            elif case == "submitted":
                await _seed_override_job(
                    "job-an",
                    "an-job",
                    analysis_state="analyzed",
                    fh_rows=[_fh("test_a1", "sig_a1")],
                    reviews=[_rev("test_a1")],
                )
                await _seed_override_job(
                    "job-sub",
                    "sub-job",
                    analysis_state="submitted",
                    fh_rows=[_fh("test_s1", "sig_s1"), _fh("test_s2", "sig_s2")],
                    reviews=[_rev("test_s1"), _rev("test_s2")],
                    overrides=[_ov("test_s1")],
                )
                r = await storage.get_report_classification_overrides()
                assert (
                    r["total_reviewed"],
                    r["human_reviewed"],
                    r["human_ai_accuracy_pct"],
                    r["reviewed_groups"],
                    r["overridden_groups"],
                    r["group_accuracy_pct"],
                ) == (3, 1, 100.0, 1, 0, 100.0)
                sub = await storage.get_report_classification_overrides(
                    analysis_state="submitted"
                )
                assert (
                    sub["human_reviewed"],
                    sub["reviewed_groups"],
                    sub["group_accuracy_pct"],
                ) == (0, 0, 0)
                assert [d["job_id"] for d in sub["details"]] == ["job-sub"]
            else:
                await _seed_override_job(
                    "job-pat",
                    "pat-job",
                    fh_rows=[
                        _fh("test_1", "sig_1", pat="NEW"),
                        _fh("test_2", "sig_2", pat="NEW"),
                    ],
                    reviews=[_rev("test_1"), _rev("test_2")],
                    overrides=[_ov("test_1", "", "", pat="FLAKY", orig_pat="NEW")],
                )
                r = await storage.get_report_classification_overrides()
                assert (
                    r["total"],
                    r["ai_accuracy_pct"],
                    r["human_reviewed"],
                    r["human_ai_accuracy_pct"],
                    r["reviewed_groups"],
                    r["overridden_groups"],
                    r["group_accuracy_pct"],
                ) == (1, 50.0, 2, 100.0, 2, 0, 100.0)

    @pytest.mark.asyncio
    async def test_reverted_vs_double_changed_override_accuracy(
        self, setup_test_db: Path
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await _seed_override_job(
                "job-revert",
                "revert-job",
                team="revert-team",
                fh_rows=[_fh("test_rev", "sig_rev")],
                reviews=[_rev("test_rev")],
                overrides=[
                    _ov(
                        "test_rev",
                        "PRODUCT BUG",
                        "CODE ISSUE",
                        sig="sig_rev",
                        created_at="2025-06-01T10:00:00",
                    ),
                    _ov(
                        "test_rev",
                        "CODE ISSUE",
                        "PRODUCT BUG",
                        sig="sig_rev",
                        created_at="2025-06-01T11:00:00",
                    ),
                ],
            )
            await _seed_override_job(
                "job-double",
                "double-job",
                team="double-team",
                fh_rows=[_fh("test_dbl", "sig_dbl")],
                reviews=[_rev("test_dbl")],
                overrides=[
                    _ov(
                        "test_dbl",
                        "PRODUCT BUG",
                        "CODE ISSUE",
                        sig="sig_dbl",
                        created_at="2025-06-01T10:00:00",
                    ),
                    _ov(
                        "test_dbl",
                        "INFRASTRUCTURE",
                        "PRODUCT BUG",
                        sig="sig_dbl",
                        created_at="2025-06-01T11:00:00",
                    ),
                ],
            )
            rev = await storage.get_report_classification_overrides(team="revert-team")
            dbl = await storage.get_report_classification_overrides(team="double-team")
            assert (
                rev["human_ai_accuracy_pct"],
                rev["overridden_groups"],
                rev["group_accuracy_pct"],
            ) == (100.0, 0, 100.0)
            assert (
                dbl["human_ai_accuracy_pct"],
                dbl["overridden_groups"],
                dbl["group_accuracy_pct"],
            ) == (0.0, 1, 0.0)

    @pytest.mark.asyncio
    async def test_error_group_dedup_v2_carried_forward_and_cross_job_isolation(
        self, setup_test_db: Path
    ) -> None:
        """Error groups deduplicate via v2 > v1, ignore carried-forward, and stay distinct across jobs."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await _seed_override_job(
                "job-grp",
                "grp-job",
                team="t-grp",
                fh_rows=[
                    *[
                        _fh(f"test_v2_{i}", v1, sig_v2="v2_shared")
                        for i, v1 in enumerate(("v1_a", "v1_b", "v1_c", "v1_d"), 1)
                    ],
                    _fh("test_v1_only", "v1_other"),
                    _fh("test_nosig_1", ""),
                    _fh("test_nosig_2", ""),
                ],
                reviews=[
                    *[_rev(f"test_v2_{i}") for i in range(1, 5)],
                    _rev("test_v1_only", ""),
                    _rev("test_nosig_1", "bob"),
                    _rev("test_nosig_2", "bob"),
                ],
                overrides=[
                    *[_ov(f"test_v2_{i}") for i in range(1, 5)],
                    _ov(
                        "test_v1_only", is_cf=1
                    ),  # carried-forward must NOT count as human override
                ],
            )
            r_grp = await storage.get_report_classification_overrides(team="t-grp")
            assert (
                r_grp["human_reviewed"],
                r_grp["human_ai_accuracy_pct"],
                r_grp["reviewed_groups"],
                r_grp["overridden_groups"],
                r_grp["group_accuracy_pct"],
            ) == (
                7,
                round(3 / 7 * 100, 1),
                4,
                1,
                75.0,
            )

            for jid, add_ov in (("job-s1", True), ("job-s2", False)):
                await _seed_override_job(
                    jid,
                    "same-sig-job",
                    team="t-same",
                    fh_rows=[_fh("test_x", "sig_same")],
                    reviews=[_rev("test_x")],
                    overrides=[_ov("test_x")] if add_ov else [],
                )
            r_same = await storage.get_report_classification_overrides(team="t-same")
            assert (
                r_same["reviewed_groups"],
                r_same["overridden_groups"],
                r_same["group_accuracy_pct"],
            ) == (2, 1, 50.0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("job_id", "fh_sigs", "ov_specs"),
        [
            (
                "job-multi-sig",
                [("sig_a", None), ("sig_b", None)],
                [("PRODUCT BUG", "sig_a"), ("INFRASTRUCTURE", "sig_unrelated")],
            ),
            (
                "job-dual-hash",
                [("v1_a", "v2_a"), ("v1_b", "v2_b")],
                [("PRODUCT BUG", "v1_a")],
            ),
        ],
    )
    async def test_multi_signature_and_legacy_v1_override_matching(
        self, setup_test_db: Path, job_id: str, fh_sigs: list, ov_specs: list
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await _seed_override_job(
                job_id,
                job_id,
                fh_rows=[_fh("test_rep", v1, sig_v2=v2) for v1, v2 in fh_sigs],
                reviews=[_rev("test_rep")],
                overrides=[_ov("test_rep", cls, sig=v1) for cls, v1 in ov_specs],
            )
            r = await storage.get_report_classification_overrides()
            assert (
                r["human_reviewed"],
                r["human_ai_accuracy_pct"],
                r["reviewed_groups"],
                r["overridden_groups"],
                r["group_accuracy_pct"],
            ) == (
                1,
                0.0,
                2,
                1,
                50.0,
            )

    @pytest.mark.asyncio
    async def test_filters_narrow_human_and_group_breakdown(
        self, setup_test_db: Path
    ) -> None:
        """Filters (team, tags, cross-day dates, submitters, test_name) preserve true overrides."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await _seed_override_job(
                "job-filt-1",
                "my-top-level-job",
                team="platform",
                labels=["nightly", "critical"],
                submitted_by="alice",
                fh_rows=[
                    _fh("test_alpha", "sig_alpha"),
                    _fh("test_beta", "sig_beta"),
                    _fh("test_gamma", "sig_gamma"),
                ],
                reviews=[
                    _rev("test_alpha", "alice", updated_at="2025-06-10T12:00:00"),
                    _rev("test_beta", "alice", updated_at="2025-06-10T12:00:00"),
                    _rev(
                        "test_gamma",
                        storage.AI_SYSTEM_USERNAME,
                        updated_at="2025-06-10T12:00:00",
                    ),
                ],
                overrides=[_ov("test_alpha", created_at="2025-05-01T08:00:00")],
                test_entries=[
                    ("test_alpha", "failed"),
                    ("test_beta", "failed"),
                    ("test_gamma", "failed"),
                ],
            )
            await _seed_override_job(
                "job-filt-2",
                "other-team-job",
                team="storage",
                labels=["smoke"],
                submitted_by="bob",
                fh_rows=[_fh("test_other", "sig_other")],
                reviews=[_rev("test_other", "bob", updated_at="2025-06-10T12:00:00")],
                test_entries=[("test_other", "failed")],
            )

            for kwargs in (
                {"team": "platform"},
                {"tags": ["nightly"]},
                {
                    "team": "platform",
                    "date_from": "2025-06-01",
                    "date_to": "2025-06-30",
                },
                {"test_name": "test_alpha"},
            ):
                r = await storage.get_report_classification_overrides(**kwargs)
                assert (
                    r["human_reviewed"],
                    r["auto_reviewed"],
                    r["reviewed_groups"],
                    r["overridden_groups"],
                    r["human_ai_accuracy_pct"],
                    r["group_accuracy_pct"],
                ) == (2, 1, 2, 1, 50.0, 50.0), kwargs

            by_sub = await storage.get_report_classification_overrides(
                submitters={"bob"}
            )
            assert (
                by_sub["human_reviewed"],
                by_sub["auto_reviewed"],
                by_sub["reviewed_groups"],
                by_sub["overridden_groups"],
                by_sub["human_ai_accuracy_pct"],
            ) == (1, 0, 1, 0, 100.0)
            missing = await storage.get_report_classification_overrides(
                test_name="no_such_test"
            )
            assert (
                missing["human_reviewed"],
                missing["auto_reviewed"],
                missing["reviewed_groups"],
                missing["overridden_groups"],
            ) == (0, 0, 0, 0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("job_id", "fh_rows", "reviews", "overrides", "expected"),
        [
            # Wildcard review matches signed child build failures & override
            (
                "job-pipe-1",
                [
                    _fh("test_c1", "sig_c", cjob="child-suite", cbn=7),
                    _fh("test_c2", "sig_c", cjob="child-suite", cbn=7),
                ],
                [
                    _rev("test_c1", cjob="child-suite", cbn=0),
                    _rev("test_c2", cjob="child-suite", cbn=0),
                ],
                [_ov("test_c1", cjob="child-suite", cbn=7)],
                (2, 1, 1, 50.0, 0.0),
            ),
            # Exact unsigned build-0 does NOT borrow signed build-7 signature
            (
                "job-unsig-exact",
                [
                    _fh("test_dup", "", cjob="child-suite", cbn=0),
                    _fh("test_dup", "sig_b7", cjob="child-suite", cbn=7),
                    _fh("test_peer", "sig_b7", cjob="child-suite", cbn=7),
                ],
                [
                    _rev("test_dup", cjob="child-suite", cbn=0),
                    _rev("test_peer", cjob="child-suite", cbn=7),
                ],
                [_ov("test_peer", cjob="child-suite", cbn=7, sig="sig_b7")],
                (2, 2, 1, 50.0, 50.0),
            ),
            # Wildcard review over signed + unsigned child builds keeps both groups
            (
                "job-wild-mixed",
                [
                    _fh("test_w", "sig_w7", cjob="child-suite", cbn=7),
                    _fh("test_w", "", cjob="child-suite", cbn=8),
                ],
                [_rev("test_w", cjob="child-suite", cbn=0)],
                [_ov("test_w", cjob="child-suite", cbn=7, sig="sig_w7")],
                (1, 2, 1, 0.0, 50.0),
            ),
            # Wildcard review over two unsigned child builds keeps them distinct
            (
                "job-wild-unsigned",
                [
                    _fh("test_dup", "", cjob="child-a", cbn=7),
                    _fh("test_dup", "", cjob="child-a", cbn=8),
                ],
                [_rev("test_dup", cjob="child-a", cbn=0)],
                [_ov("test_dup", cjob="child-a", cbn=7)],
                (1, 2, 1, 0.0, 50.0),
            ),
            # Wildcard review covers both build-0 unsigned and nonzero signed child build
            (
                "job-wild-overlap",
                [
                    _fh("test_ov", "", cjob="child-a", cbn=0),
                    _fh("test_ov", "sig_b9", cjob="child-a", cbn=9),
                ],
                [_rev("test_ov", cjob="child-a", cbn=0)],
                [_ov("test_ov", cjob="child-a", cbn=9, sig="sig_b9")],
                (1, 2, 1, 0.0, 50.0),
            ),
        ],
    )
    async def test_child_job_wildcard_and_unsigned_build_groups(
        self,
        setup_test_db: Path,
        job_id: str,
        fh_rows: list,
        reviews: list,
        overrides: list,
        expected: tuple,
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await _seed_override_job(
                job_id, job_id, fh_rows=fh_rows, reviews=reviews, overrides=overrides
            )
            r = await storage.get_report_classification_overrides()
            assert (
                r["human_reviewed"],
                r["reviewed_groups"],
                r["overridden_groups"],
                r["human_ai_accuracy_pct"],
                r["group_accuracy_pct"],
            ) == expected

    @pytest.mark.asyncio
    async def test_large_multi_batch_breakdown_aggregates_accurately(
        self, setup_test_db: Path
    ) -> None:
        """Multi-batch streaming aggregates exact counts and skips follow-ups when human_reviewed == 0."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            for idx in range(7):
                if idx % 2 == 0:
                    await _seed_override_job(
                        f"job-batch-{idx}",
                        f"batch-job-{idx}",
                        fh_rows=[
                            _fh("t_shared_1", "sig_shared"),
                            _fh("t_shared_2", "sig_shared"),
                        ],
                        reviews=[
                            _rev("t_shared_1"),
                            _rev("t_shared_2"),
                            _rev("t_auto", storage.AI_SYSTEM_USERNAME),
                        ],
                        overrides=[_ov("t_shared_1", sig="sig_shared")],
                    )
                else:
                    await _seed_override_job(
                        f"job-batch-{idx}",
                        f"batch-job-{idx}",
                        fh_rows=[_fh("t_a", "sig_1"), _fh("t_b", "sig_2")],
                        reviews=[_rev("t_a", "bob"), _rev("t_b", "bob")],
                    )
            await _seed_override_job(
                "job-auto-only",
                "auto-only-job",
                team="auto-only",
                reviews=[
                    _rev("t_auto_1", storage.AI_SYSTEM_USERNAME),
                    _rev("t_auto_2", storage.AI_SYSTEM_USERNAME),
                ],
            )

            batch_sizes: list[int] = []
            orig_batch_fn = storage._accumulate_breakdown_batch

            async def _spy_batch(db, batch_job_ids, batch_human_rows):
                batch_sizes.append(len(batch_job_ids))
                return await orig_batch_fn(db, batch_job_ids, batch_human_rows)

            with (
                patch.object(storage, "_REPORT_BREAKDOWN_JOB_BATCH_SIZE", 2),
                patch.object(storage, "_accumulate_breakdown_batch", _spy_batch),
            ):
                r = await storage.get_report_classification_overrides()

            assert batch_sizes == [2, 2, 2, 1]
            assert (
                r["human_reviewed"],
                r["auto_reviewed"],
                r["human_ai_accuracy_pct"],
                r["reviewed_groups"],
                r["overridden_groups"],
                r["group_accuracy_pct"],
            ) == (
                14,
                6,
                round(10 / 14 * 100, 1),
                10,
                4,
                60.0,
            )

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
            assert batch_sizes == [] and len(traced_sql) == 1
            assert not any(
                "failure_history" in s or "test_classifications" in s
                for s in traced_sql
            )


class TestReportIssues:
    @pytest.mark.asyncio
    async def test_populated_filters_and_pagination(self, populated_db: Path) -> None:
        with patch.object(storage, "DB_PATH", populated_db):
            res = await storage.get_report_issues_created()
            assert (res["total"], res["github_total"], res["jira_total"]) == (1, 1, 0)
            i = res["issues"][0]
            assert (
                i["issue_type"],
                i["title"],
                i["url"],
                i["test_name"],
                i["created_by"],
            ) == (
                "GitHub Issue",
                "Fix the bug",
                "https://github.com/org/repo/issues/123",
                "test_foo",
                "creator",
            )
            assert (await storage.get_report_issues_created(date_from="2099-01-01"))[
                "total"
            ] == 0
            assert (await storage.get_report_issues_created(status=["completed"]))[
                "total"
            ] == 1
            assert (await storage.get_report_issues_created(status=["failed"]))[
                "total"
            ] == 0
            paged = await storage.get_report_issues_created(limit=10, offset=10)
            assert (paged["total"], paged["issues"]) == (1, [])

    @pytest.mark.asyncio
    async def test_xss_javascript_url_rejected(self, setup_test_db: Path) -> None:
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
            res = await storage.get_report_issues_created()
            assert (res["total"], res["issues"]) == (0, [])

    @pytest.mark.asyncio
    async def test_jira_bug_pattern(self, setup_test_db: Path) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                job_id="job-jira",
                jenkins_url="https://jenkins.example.com/job/test/2/",
                status="completed",
                result={"job_name": "jira-job", "build_number": 10, "failures": []},
            )
            await storage.add_comment(
                job_id="job-jira",
                test_name="test_bar",
                comment="Jira Bug [PROJ-456]: [Login fails](https://jira.example.com/browse/PROJ-456)",
                username="jira_user",
            )
            res = await storage.get_report_issues_created()
            assert (
                res["total"],
                res["github_total"],
                res["gitlab_total"],
                res["jira_total"],
            ) == (1, 0, 0, 1)
            assert (res["issues"][0]["issue_type"], res["issues"][0]["title"]) == (
                "Jira Bug",
                "Login fails",
            )

    @staticmethod
    async def _seed_comment(comment: str) -> None:
        await storage.save_result(
            job_id="job-issue-link",
            jenkins_url="https://jenkins.example.com/job/test/1/",
            status="completed",
            result={"job_name": "issue-job", "build_number": 1, "failures": []},
        )
        await storage.add_comment(
            job_id="job-issue-link",
            test_name="test_issue_link",
            comment=comment,
            username="tester",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "comment,expected_type,expected_title,expected_url,expected_gh,expected_gl,expected_jira",
        [
            (
                "GitHub Issue: [Test failure: test_create_storage_pool[fast-tier]](https://github.com/org/repo/issues/10)",
                "GitHub Issue",
                "Test failure: test_create_storage_pool[fast-tier]",
                "https://github.com/org/repo/issues/10",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue [GH-42]: [test_worker[0]](https://github.com/org/repo/issues/42)",
                "GitHub Issue",
                "test_worker[0]",
                "https://github.com/org/repo/issues/42",
                1,
                0,
                0,
            ),
            (
                "GitLab Issue: [Test failure: test_create_storage_pool[fast-tier]](https://gitlab.example.com/group/project/-/issues/42)",
                "GitLab Issue",
                "Test failure: test_create_storage_pool[fast-tier]",
                "https://gitlab.example.com/group/project/-/issues/42",
                0,
                1,
                0,
            ),
            (
                "GitLab Issue [GL-42]: [Failure [docs](https://attacker.example/path) [](https://gitlab.example.com/group/project/-/issues/42)",
                "GitLab Issue",
                "Failure [docs](https://attacker.example/path) [",
                "https://gitlab.example.com/group/project/-/issues/42",
                0,
                1,
                0,
            ),
            (
                "Jira Bug [PROJ-99]: [Outer [mid [0]] failure](https://jira.example.com/browse/PROJ-99)",
                "Jira Bug",
                "Outer [mid [0]] failure",
                "https://jira.example.com/browse/PROJ-99",
                0,
                0,
                1,
            ),
            (
                "GitHub Issue: [[CI] test_a[0] and test_b[fast-tier]](https://github.com/org/repo/issues/11)",
                "GitHub Issue",
                "[CI] test_a[0] and test_b[fast-tier]",
                "https://github.com/org/repo/issues/11",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue: [Error: arr[0](x) failed](https://github.com/org/repo/issues/12)",
                "GitHub Issue",
                "Error: arr[0](x) failed",
                "https://github.com/org/repo/issues/12",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue: [test_foo[fast-tier]](https://github.com/org/repo/issues/13) (verified)",
                "GitHub Issue",
                "test_foo[fast-tier]",
                "https://github.com/org/repo/issues/13",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue [GH-123]: [Unexpected ] token [docs](https://attacker.example/path)](https://github.com/org/repo/issues/123)",
                "GitHub Issue",
                "Unexpected ] token [docs](https://attacker.example/path)",
                "https://github.com/org/repo/issues/123",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue [GH-123]: [Failure [docs](https://attacker.example/path) [](https://github.com/org/repo/issues/123)",
                "GitHub Issue",
                "Failure [docs](https://attacker.example/path) [",
                "https://github.com/org/repo/issues/123",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue [GH-125]: [Fix login\ntimeout](https://github.com/org/repo/issues/125)",
                "GitHub Issue",
                "Fix login\ntimeout",
                "https://github.com/org/repo/issues/125",
                1,
                0,
                0,
            ),
            (
                "Jira Bug [PROJ-456]:\n[Login fails[fast-tier]](https://jira.example.com/browse/PROJ-456)",
                "Jira Bug",
                "Login fails[fast-tier]",
                "https://jira.example.com/browse/PROJ-456",
                0,
                0,
                1,
            ),
            (
                "Jira Bug\n[PROJ-457]: [test_bar[0]](https://jira.example.com/browse/PROJ-457)",
                "Jira Bug",
                "test_bar[0]",
                "https://jira.example.com/browse/PROJ-457",
                0,
                0,
                1,
            ),
            (
                "Jira Bug: [Unexpected ] token in output](http://jira.internal/browse/PROJ-5)",
                "Jira Bug",
                "Unexpected ] token in output",
                "http://jira.internal/browse/PROJ-5",
                0,
                0,
                1,
            ),
            (
                "GitHub Issue: [Unclosed [ in output](https://github.com/org/repo/issues/14)",
                "GitHub Issue",
                "Unclosed [ in output",
                "https://github.com/org/repo/issues/14",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue: [Unclosed [ in output](https://github.com/org/repo/issues/14) see [docs](https://docs.example.com)",
                "GitHub Issue",
                "Unclosed [ in output",
                "https://github.com/org/repo/issues/14",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue: [title [](https://tracker.example/issue/1) [docs](https://docs.example/)",
                "GitHub Issue",
                "title [",
                "https://tracker.example/issue/1",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue: [test_empty[]](https://github.com/org/repo/issues/15)",
                "GitHub Issue",
                "test_empty[]",
                "https://github.com/org/repo/issues/15",
                1,
                0,
                0,
            ),
            (
                "Created GitHub Issue: [test_foo[1]](https://github.com/org/repo/issues/16)",
                "GitHub Issue",
                "test_foo[1]",
                "https://github.com/org/repo/issues/16",
                1,
                0,
                0,
            ),
            (
                "GitHub Issue: [test_foo[fast-tier]](https://github.com/org/repo/issues/13) see [docs](https://docs.example.com)",
                "GitHub Issue",
                "test_foo[fast-tier]",
                "https://github.com/org/repo/issues/13",
                1,
                0,
                0,
            ),
        ],
    )
    async def test_issue_link_titles_and_formats(
        self,
        setup_test_db: Path,
        comment: str,
        expected_type: str,
        expected_title: str,
        expected_url: str,
        expected_gh: int,
        expected_gl: int,
        expected_jira: int,
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await self._seed_comment(comment)
            res = await storage.get_report_issues_created()
            assert (
                res["total"],
                res["github_total"],
                res["gitlab_total"],
                res["jira_total"],
            ) == (
                1,
                expected_gh,
                expected_gl,
                expected_jira,
            )
            issue = res["issues"][0]
            assert (issue["issue_type"], issue["title"], issue["url"]) == (
                expected_type,
                expected_title,
                expected_url,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "comment",
        [
            "GitHub Issue: [test[fast-tier]](javascript:alert(1))",
            "GitLab Issue: [test[fast-tier]](javascript:alert(1))",
            "Jira Bug [PROJ-1]: [Payload](data:text/html,<script>alert(1)</script>)",
            "GitHub Issue: [File](ftp://example.com/file)",
            "GitHub Issue: [Click me](javascript:alert(1)) see [doc](https://example.com)",
            "GitHub Issue: [File](ftp://example.com/file) see [safe](https://example.com)",
            "GitHub Issue: [](https://github.com/org/repo/issues/1)",
            "GitHub Issue: [   ](https://github.com/org/repo/issues/1)",
            "GitHub Issue: [test[0]](https://github.com/org/repo/issues/1",
            "GitHub Issue: [test[0]]()",
            "GitHub Issue: [test[0]](https://example.com/a b)",
            "GitHub Issue: [test[0]](https://example.com/a\nb)",
            "GitHub Issue: [test[0]]( https://example.com/path)",
            "GitHub Issue: [test[0]](https://example.com/path )",
            "GitHub Issue: [test[0]](https://)",
            "GitHub Issue: [test[0]] (https://github.com/org/repo/issues/1)",
        ],
    )
    async def test_invalid_and_unsafe_issue_links_rejected(
        self, setup_test_db: Path, comment: str
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await self._seed_comment(comment)
            res = await storage.get_report_issues_created()
            assert (res["total"], res["issues"]) == (0, [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "comment",
        [
            "GitHub Issue: [" + "[" * 50_000,
            "GitHub Issue: [" + "]" * 50_000,
            "GitHub Issue: [" + "a](" * 20_000,
            "GitHub Issue: [" * 5_000,
            "GitHub Issue [" * 5_000,
            "GitHub Issue: [" + "[" * 10_000 + "](https://a " * 10_000 + ")",
            "GitHub Issue: [" + "](https://:badport" * 10_000 + ")",
            "GitHub Issue: [" + "](https://)" * 10_000,
            "GitHub Issue: [x](bad) " * 5_000,
        ],
    )
    async def test_issue_link_parsing_linear_time_on_malformed_inputs(
        self, setup_test_db: Path, comment: str
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await self._seed_comment(comment)
            start = time.perf_counter()
            res = await storage.get_report_issues_created()
            elapsed = time.perf_counter() - start
            assert (res["total"], res["issues"]) == (0, [])
            assert elapsed < 1.0

    def test_gitlab_issue_reported_in_api_with_separate_total(
        self, reports_api_client: TestClient, temp_db_path: Path
    ) -> None:
        """GitLab Issue comments appear in GET /api/reports/issues-created with gitlab_total and do not inflate jira_total or github_total."""

        async def _seed_gitlab_only() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.save_result(
                    job_id="job-gitlab",
                    jenkins_url="https://jenkins.example.com/job/test/4/",
                    status="completed",
                    result={
                        "job_name": "gitlab-job",
                        "build_number": 4,
                        "failures": [],
                    },
                )
                await storage.add_comment(
                    job_id="job-gitlab",
                    test_name="test_gl",
                    comment="GitLab Issue: [Runner timeout](https://gitlab.example.com/group/project/-/issues/42)",
                    username="gitlab_user",
                )
                await storage.add_comment(
                    job_id="job-gitlab",
                    test_name="test_gl_xss",
                    comment="GitLab Issue: [Bad link](javascript:alert(1))",
                    username="attacker",
                )

        asyncio.run(_seed_gitlab_only())
        resp = reports_api_client.get("/api/reports/issues-created")
        assert resp.status_code == 200
        body = resp.json()
        assert (
            body["total"],
            body["github_total"],
            body["gitlab_total"],
            body["jira_total"],
        ) == (1, 0, 1, 0)
        assert len(body["issues"]) == 1
        item = body["issues"][0]
        assert (
            item["issue_type"],
            item["title"],
            item["url"],
            item["created_by"],
        ) == (
            "GitLab Issue",
            "Runner timeout",
            "https://gitlab.example.com/group/project/-/issues/42",
            "gitlab_user",
        )

        async def _seed_github_and_jira() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.add_comment(
                    job_id="job-gitlab",
                    test_name="test_gh",
                    comment="GitHub Issue: [GH bug](https://github.com/org/repo/issues/7)",
                    username="gh_user",
                )
                await storage.add_comment(
                    job_id="job-gitlab",
                    test_name="test_jira",
                    comment="Jira Bug [PROJ-9]: [Jira bug](https://jira.example.com/browse/PROJ-9)",
                    username="jira_user",
                )

        asyncio.run(_seed_github_and_jira())
        mixed = reports_api_client.get("/api/reports/issues-created").json()
        assert (
            mixed["total"],
            mixed["github_total"],
            mixed["gitlab_total"],
            mixed["jira_total"],
        ) == (3, 1, 1, 1)
        assert {i["issue_type"] for i in mixed["issues"]} == {
            "GitHub Issue",
            "GitLab Issue",
            "Jira Bug",
        }


class TestHistoryAndEffectiveClassification:
    @pytest.mark.asyncio
    async def test_get_all_failures_with_dates(self, populated_db: Path) -> None:
        with patch.object(storage, "DB_PATH", populated_db):
            assert (await storage.get_all_failures())["total"] >= 1
            assert (await storage.get_all_failures(date_from="2099-01-01"))[
                "total"
            ] == 0

    @pytest.mark.asyncio
    async def test_get_all_failures_uses_effective_classification(
        self, setup_test_db: Path
    ) -> None:
        """Classification filter uses effective (user override), not AI original."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            async with storage._connect_db() as conn:
                await conn.execute(
                    "INSERT INTO failure_history (job_id, job_name, build_number, test_name, error_message, error_signature, classification, child_job_name, child_build_number)"
                    " VALUES ('job-eff', 'test-job', 1, 'test_eff', 'AssertionError', 'sig-eff', 'CODE ISSUE', '', 0)"
                )
                await conn.execute(
                    "INSERT INTO test_classifications (test_name, job_name, classification, created_by, job_id, child_build_number, visible)"
                    " VALUES ('test_eff', '', 'FLAKY', 'user1', 'job-eff', 0, 1)"
                )
                await conn.commit()

            assert any(
                f["test_name"] == "test_eff"
                for f in (await storage.get_all_failures(classification="FLAKY"))[
                    "failures"
                ]
            )
            assert not any(
                f["test_name"] == "test_eff"
                for f in (await storage.get_all_failures(classification="CODE ISSUE"))[
                    "failures"
                ]
            )


class TestReportTotalsPassedCount:
    @pytest.mark.asyncio
    async def test_passed_and_skipped_counts_across_row_shapes(
        self, setup_test_db: Path
    ) -> None:
        """get_report_totals projects passed_count and skipped_count accurately across all row shapes."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            plain_blob = _make_blob({"job_name": "blob-job", "failures": []})
            skip_blob = _make_blob(
                {"job_name": "skip-blob", "failures": [], "skipped_count": 4}
            )
            v3 = storage._RESULTS_DENORM_VERSION

            async with storage._connect_db() as conn:
                for jid, payload, pc, dv in (
                    ("shape-v3-blob", plain_blob, 4, v3),
                    ("shape-v2-blob-entries", plain_blob, 0, 2),
                    ("shape-v2-blob-col", plain_blob, 5, 2),
                    ("shape-v2-text", json.dumps({"passed_count": 7}), 0, 2),
                    ("shape-v2-text-str", json.dumps({"passed_count": " 9 "}), 0, 2),
                    ("shape-bool-text", json.dumps({"passed_count": True}), 6, 2),
                    ("shape-bad-text", "{bad", 0, 2),
                    ("shape-bad-text-col", "{bad", 6, 2),
                    ("shape-array-text", "[1,2]", 0, 2),
                    ("shape-neg-text", json.dumps({"passed_count": -3}), 8, 2),
                    ("shape-null-stale", None, 0, 2),
                    ("skip-blob-json", skip_blob, 0, v3),
                    ("skip-blob-te", plain_blob, 0, v3),
                    ("skip-text-int", json.dumps({"skipped_count": 5}), 0, 2),
                    ("skip-text-str", json.dumps({"skipped_count": " 2 "}), 0, 2),
                    ("skip-bad-blob", b"{not-valid-json", 0, v3),
                ):
                    await _insert_raw_result(
                        conn, jid, jid, payload, passed_count=pc, denorm_version=dv
                    )
                await conn.executemany(
                    "INSERT INTO test_entries (job_id, test_name, status) VALUES (?, ?, ?)",
                    [
                        *[
                            ("shape-v2-blob-entries", f"p{i}", "passed")
                            for i in range(3)
                        ],
                        ("shape-v2-blob-entries", "s0", "skipped"),
                        ("shape-null-stale", "t_stale", "passed"),
                        ("shape-null-stale", "t_stale_skip", "skipped"),
                        *[("skip-blob-te", f"sk{i}", "skipped") for i in range(3)],
                        ("skip-bad-blob", "stale_skip", "skipped"),
                        ("shape-bad-text", "stale_skip", "skipped"),
                    ],
                )
                await conn.commit()

            totals = await storage.get_report_totals(limit=0)
            assert {
                j["job_id"]: (j["passed_count"], j["skipped_count"])
                for j in totals["jobs"]
            } == {
                "shape-v3-blob": (4, 0),
                "shape-v2-blob-entries": (3, 1),
                "shape-v2-blob-col": (5, 0),
                "shape-v2-text": (7, 0),
                "shape-v2-text-str": (9, 0),
                "shape-bool-text": (0, 0),
                "shape-bad-text": (0, 0),
                "shape-bad-text-col": (6, 0),
                "shape-array-text": (0, 0),
                "shape-neg-text": (0, 0),
                "shape-null-stale": (0, 0),
                "skip-blob-json": (0, 4),
                "skip-blob-te": (0, 3),
                "skip-text-int": (0, 5),
                "skip-text-str": (0, 2),
                "skip-bad-blob": (0, 0),
            }

    @pytest.mark.asyncio
    async def test_oversized_digit_strings_and_explicit_zero_skipped_count(
        self, setup_test_db: Path
    ) -> None:
        """Oversized digit strings return 0 without ValueError; explicit skipped_count=0 wins over stale entries."""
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
            v3 = storage._RESULTS_DENORM_VERSION
            async with storage._connect_db() as conn:
                await _insert_raw_result(
                    conn,
                    "huge-text",
                    "j1",
                    json.dumps({"passed_count": huge, "skipped_count": huge}),
                    denorm_version=2,
                )
                await _insert_raw_result(
                    conn,
                    "huge-blob",
                    "j2",
                    _make_blob(
                        {"job_name": "huge-blob", "failures": [], "skipped_count": huge}
                    ),
                    denorm_version=v3,
                )
                for jid, payload in (
                    (
                        "explicit-zero",
                        {
                            "job_name": "explicit-zero",
                            "failures": [],
                            "skipped_count": 0,
                        },
                    ),
                    ("legacy-omitted", {"job_name": "legacy-omitted", "failures": []}),
                    (
                        "null-key",
                        {"job_name": "null-key", "failures": [], "skipped_count": None},
                    ),
                ):
                    await _insert_raw_result(
                        conn,
                        jid,
                        jid,
                        _make_blob(payload),
                        passed_count=5,
                        denorm_version=v3,
                    )
                    await conn.executemany(
                        "INSERT INTO test_entries (job_id, test_name, status) VALUES (?, ?, 'skipped')",
                        [(jid, f"stale_skip_{i}") for i in range(3)],
                    )
                await conn.commit()

            totals = await storage.get_report_totals(limit=0)
            assert {
                j["job_id"]: (j["passed_count"], j["skipped_count"])
                for j in totals["jobs"]
            } == {
                "huge-text": (0, 0),
                "huge-blob": (0, 0),
                "explicit-zero": (5, 0),
                "legacy-omitted": (5, 3),
                "null-key": (5, 3),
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
            blob = _make_blob({"job_name": "legacy", "failures": []})
            async with orig_connect() as conn:
                for idx, (jid, created_at) in enumerate(
                    [
                        ("legacy-newest", "2026-03-03T10:00:00"),
                        ("legacy-middle", "2026-03-02T10:00:00"),
                        ("legacy-oldest", "2026-03-01T10:00:00"),
                    ]
                ):
                    await _insert_raw_result(
                        conn,
                        jid,
                        f"job-{idx}",
                        blob,
                        denorm_version=2,
                        created_at=created_at,
                    )
                    await conn.executemany(
                        "INSERT INTO test_entries (job_id, test_name, status) VALUES (?, ?, ?)",
                        [
                            *[(jid, f"t_pass_{t}", "passed") for t in range(idx + 2)],
                            (jid, "t_skip_0", "skipped"),
                        ],
                    )
                await conn.commit()

            with patch.object(storage, "_connect_db", _capturing_connect):
                result = await storage.get_report_totals(limit=1, offset=0)

            assert (result["total_jobs"], result["total_details"]) == (3, 3)
            assert [
                (j["job_id"], j["passed_count"], j["skipped_count"])
                for j in result["jobs"]
            ] == [("legacy-newest", 2, 1)]
            assert len(main_queries) == 1
            sql, params = main_queries[0]
            assert "test_entries" not in sql
            async with orig_connect() as db:
                plan_rows = await (
                    await db.execute(f"EXPLAIN QUERY PLAN {sql}", params)
                ).fetchall()
            assert "test_entries" not in "\n".join(row["detail"] for row in plan_rows)

            te_traces = [s for s in traced_sql if "FROM test_entries" in s]
            page_te = [s for s in te_traces if "'passed'" in s or "'skipped'" in s]
            assert (
                len(page_te) == 1
                and "legacy-newest" in page_te[0]
                and "legacy-middle" not in page_te[0]
            )
            offpage_te = [s for s in te_traces if s not in page_te]
            assert len(offpage_te) == 1 and "status = 'failed'" in offpage_te[0]
            payload_traces = [
                s for s in traced_sql if "SELECT job_id, result_json FROM results" in s
            ]
            assert (
                len(payload_traces) == 1
                and "legacy-newest" in payload_traces[0]
                and "legacy-middle" not in payload_traces[0]
            )

    @pytest.mark.asyncio
    async def test_minimal_blob_fetching_zero_fallback_and_off_event_loop_parsing(
        self, setup_test_db: Path
    ) -> None:
        """Normal v3 BLOBs avoid result_json fetches; skipped BLOBs parse via asyncio.to_thread; text-only skips test_entries."""
        traced_sql: list[str] = []
        orig_connect = storage._connect_db

        @asynccontextmanager
        async def _capturing_connect():
            async with orig_connect() as db:
                await db.set_trace_callback(traced_sql.append)
                yield db

        with patch.object(storage, "DB_PATH", setup_test_db):
            normal_blob = _make_blob(
                {"job_name": "normal", "failures": [], "skipped_count": 0}
            )
            skip_only_blob = _make_blob(
                {"job_name": "skip-only", "failures": [], "skipped_count": 4}
            )
            with_skip_te_blob = _make_blob(
                {"job_name": "with-skip-te", "failures": [], "skipped_count": 2}
            )
            v3 = storage._RESULTS_DENORM_VERSION

            async with orig_connect() as conn:
                await _insert_raw_result(
                    conn,
                    "v3-pass",
                    "j1",
                    normal_blob,
                    passed_count=8,
                    denorm_version=v3,
                    created_at="2026-03-06T10:00:00",
                )
                await _insert_raw_result(
                    conn,
                    "v3-fail",
                    "j2",
                    normal_blob,
                    failure_count=1,
                    denorm_version=v3,
                    created_at="2026-03-05T10:00:00",
                )
                await conn.execute(
                    "INSERT INTO failure_history (job_id, job_name, build_number, test_name, error_signature) VALUES ('v3-fail', 'j2', 1, 'test_x', 'sig_x')"
                )
                await _insert_raw_result(
                    conn,
                    "v3-skip-only",
                    "j3",
                    skip_only_blob,
                    denorm_version=v3,
                    created_at="2026-03-04T10:00:00",
                )
                await _insert_raw_result(
                    conn,
                    "v3-has-skip-te",
                    "j4",
                    with_skip_te_blob,
                    passed_count=5,
                    denorm_version=v3,
                    created_at="2026-03-03T10:00:00",
                )
                await conn.execute(
                    "INSERT INTO test_entries (job_id, test_name, status) VALUES ('v3-has-skip-te', 't_skip', 'skipped')"
                )
                await _insert_raw_result(
                    conn,
                    "text-row",
                    "j5",
                    json.dumps({"passed_count": 3, "skipped_count": 1}),
                    denorm_version=2,
                    created_at="2026-03-02T10:00:00",
                )
                await _insert_raw_result(
                    conn,
                    "null-row",
                    "j6",
                    None,
                    denorm_version=2,
                    created_at="2026-03-01T10:00:00",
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
                totals = await storage.get_report_totals(limit=4, offset=0)

            assert {
                j["job_id"]: (j["failure_count"], j["passed_count"], j["skipped_count"])
                for j in totals["jobs"]
            } == {
                "v3-pass": (0, 8, 0),
                "v3-fail": (1, 0, 0),
                "v3-skip-only": (0, 0, 4),
                "v3-has-skip-te": (0, 5, 2),
            }
            payload_traces = [
                s for s in traced_sql if "SELECT job_id, result_json FROM results" in s
            ]
            assert len(payload_traces) == 1
            assert (
                "v3-pass" not in payload_traces[0]
                and "v3-fail" not in payload_traces[0]
            )
            assert (
                "v3-skip-only" in payload_traces[0]
                and "v3-has-skip-te" in payload_traces[0]
            )
            assert to_thread_calls == [storage._parse_report_page_counts]

            traced_sql.clear()
            with patch.object(storage, "_connect_db", _capturing_connect):
                text_only = await storage.get_report_totals(limit=2, offset=4)
            assert [j["job_id"] for j in text_only["jobs"]] == ["text-row", "null-row"]
            assert [s for s in traced_sql if "test_entries" in s] == []

            traced_sql.clear()
            to_thread_calls.clear()
            with (
                patch.object(storage, "_connect_db", _capturing_connect),
                patch.object(storage.asyncio, "to_thread", _spy_to_thread),
            ):
                normal_only = await storage.get_report_totals(
                    test_result="has_failures", limit=0
                )
            assert [j["job_id"] for j in normal_only["jobs"]] == ["v3-fail"]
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
            blob = _make_blob(
                {"job_name": "snap-job", "failures": [], "skipped_count": 1}
            )
            async with orig_connect() as conn:
                await _insert_raw_result(
                    conn,
                    "snap-job",
                    "j1",
                    blob,
                    denorm_version=storage._RESULTS_DENORM_VERSION,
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

            assert totals["total_jobs"] == 1 and totals["jobs"][0]["skipped_count"] == 1
            assert dv_after == dv_before and in_tx_after == [False]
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


# ---------------------------------------------------------------------------
# HTTP-level endpoint wiring, filter validation, and RBAC gates (folded from test_reports_api.py)
# ---------------------------------------------------------------------------


@pytest.fixture
def reports_api_client(temp_db_path: Path):
    from rootcoz.config import clear_db_settings_cache

    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "ADMIN_KEY": _ADMIN_KEY,
        "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
        "SECURE_COOKIES": "false",
        "DB_PATH": str(temp_db_path),
        "REQUIRE_APPROVAL": "false",
    }
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(storage, "DB_PATH", temp_db_path),
    ):
        clear_db_settings_cache()
        from rootcoz.main import app

        with TestClient(app, headers=_ADMIN_HEADERS) as client:
            yield client
    clear_db_settings_cache()


@pytest.fixture
def seeded_reports_api(reports_api_client: TestClient, temp_db_path: Path):
    async def _seed() -> None:
        with patch.object(storage, "DB_PATH", temp_db_path):
            for jid, name, created, submitter, state in (
                ("in-window", "job-alpha", "2025-06-01T10:00:00", "alice", "analyzed"),
                ("out-window", "job-beta", "2026-06-01T10:00:00", "bob", "submitted"),
            ):
                await storage.save_result(
                    jid,
                    f"https://jenkins.example.com/job/{name}/1",
                    "completed",
                    {
                        "job_name": name,
                        "build_number": 1,
                        "failures": [],
                        "request_params": {"submitted_by": submitter},
                        "analysis_state": state,
                    },
                )
                await storage.add_comment(
                    jid,
                    "test_login",
                    "GitHub Issue: [bug](https://github.com/example/repo/issues/1)",
                    username=submitter,
                )
                async with storage._connect_db() as db:
                    await db.execute(
                        "UPDATE results SET created_at = ? WHERE job_id = ?",
                        (created, jid),
                    )
                    await db.commit()

    asyncio.run(_seed())
    return reports_api_client


def _register_and_login(client: TestClient, username: str) -> dict[str, str]:
    resp = client.post("/api/auth/register", json={"username": username})
    assert resp.status_code == 200
    login = client.post(
        "/api/auth/login",
        json={"username": username, "api_key": resp.json()["api_key"]},
    )
    assert login.status_code == 200
    return {"rootcoz_session": login.cookies["rootcoz_session"]}


class TestReportsAPI:
    def test_submitted_by_analysis_state_and_validation_across_endpoints(
        self, seeded_reports_api: TestClient
    ) -> None:
        for params, present, absent in (
            ({"submitted_by": "alice"}, "job-alpha", "job-beta"),
            ({"analysis_state": "submitted"}, "job-beta", "job-alpha"),
        ):
            for path in ("/api/reports/totals", "/api/reports/issues-created"):
                resp = seeded_reports_api.get(path, params=params)
                assert (
                    resp.status_code == 200
                    and present in resp.text
                    and absent not in resp.text
                ), path

        for bad_params in ({"analysis_state": "nonsense"}, {"submitted_by": "x" * 65}):
            for path in _REPORT_ENDPOINTS:
                assert (
                    seeded_reports_api.get(path, params=bad_params).status_code == 400
                ), path

    def test_canonical_and_legacy_date_aliases(
        self, seeded_reports_api: TestClient
    ) -> None:
        canonical = {"date_from": "2025-01-01", "date_to": "2025-12-31"}
        legacy = {"from": "2025-01-01", "to": "2025-12-31"}
        both = {**canonical, "from": "2026-01-01", "to": "2026-12-31"}
        for path in _REPORT_ENDPOINTS:
            r_can = seeded_reports_api.get(path, params=canonical)
            r_leg = seeded_reports_api.get(path, params=legacy)
            r_both = seeded_reports_api.get(path, params=both)
            assert r_can.status_code == r_leg.status_code == r_both.status_code == 200
            assert r_can.json() == r_leg.json() == r_both.json(), path

    def test_each_endpoint_requires_can_view_reports_or_admin(
        self, seeded_reports_api: TestClient
    ) -> None:
        """Plain session without can_view_reports gets 403; admin key gets 200."""
        cookies = _register_and_login(seeded_reports_api, "plainuser")
        with TestClient(seeded_reports_api.app) as anonymous:
            for path in _REPORT_ENDPOINTS:
                assert anonymous.get(path, cookies=cookies).status_code == 403, path
        for path in _REPORT_ENDPOINTS:
            assert (
                seeded_reports_api.get(path, headers=_ADMIN_HEADERS).status_code == 200
            ), path

    @pytest.mark.asyncio
    async def test_classification_override_filters(self, setup_test_db: Path) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            for jid, submitter, state in (
                ("ov-alpha", "alice", "analyzed"),
                ("ov-beta", "bob", "submitted"),
            ):
                await _seed_override_job(
                    jid,
                    f"job-{submitter}",
                    analysis_state=state,
                    submitted_by=submitter,
                    fh_rows=[_fh("test_login", "sig", cls="FLAKY", cbn=1)],
                    reviews=[_rev("test_login", "reviewer")],
                    overrides=[
                        _ov(
                            "test_login",
                            "PRODUCT BUG",
                            "FLAKY",
                            cbn=1,
                            created_by="reviewer",
                            created_at="2025-06-02T10:00:00",
                        )
                    ],
                    test_entries=[("test_login", "failed")],
                )
            for kwargs, exp in (
                ({}, {"ov-alpha", "ov-beta"}),
                ({"submitters": {"alice"}}, {"ov-alpha"}),
                ({"analysis_state": "submitted"}, {"ov-beta"}),
                ({"test_name": "test_log"}, {"ov-alpha", "ov-beta"}),
                ({"test_name": "other_test"}, set()),
            ):
                rows = await storage.get_report_classification_overrides(**kwargs)
                assert {r["job_id"] for r in rows["details"]} == exp, kwargs

    def test_classification_overrides_api_exposes_accuracy_breakdown_and_rbac(
        self, reports_api_client: TestClient, temp_db_path: Path
    ) -> None:
        """GET /api/reports/classification-overrides exposes accuracy breakdown to admin & permitted users, 403 otherwise."""

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await _seed_override_job(
                    "api-ov-1",
                    "api-ov-job",
                    analysis_state="analyzed",
                    fh_rows=[
                        _fh("t_ov_1", "sig_shared"),
                        _fh("t_ov_2", "sig_shared"),
                        _fh("t_ok", "sig_ok"),
                        _fh("t_auto", "sig_auto"),
                    ],
                    reviews=[
                        _rev("t_ov_1"),
                        _rev("t_ov_2"),
                        _rev("t_ok"),
                        _rev("t_auto", storage.AI_SYSTEM_USERNAME),
                    ],
                    overrides=[_ov("t_ov_1"), _ov("t_ov_2")],
                )

        asyncio.run(_seed())
        admin_body = reports_api_client.get(
            "/api/reports/classification-overrides"
        ).json()
        assert (
            admin_body["human_reviewed"],
            admin_body["auto_reviewed"],
            admin_body["human_ai_accuracy_pct"],
            admin_body["reviewed_groups"],
            admin_body["overridden_groups"],
            admin_body["group_accuracy_pct"],
        ) == (
            3,
            1,
            round(1 / 3 * 100, 1),
            2,
            1,
            50.0,
        )

        reporter_cookies = _register_and_login(reports_api_client, "reports_viewer")
        assert (
            reports_api_client.put(
                "/api/admin/users/reports_viewer/can-view-reports",
                json={"can_view_reports": True},
            ).status_code
            == 200
        )
        with TestClient(reports_api_client.app) as reporter_client:
            rep = reporter_client.get(
                "/api/reports/classification-overrides", cookies=reporter_cookies
            )
            assert rep.status_code == 200 and (
                rep.json()["human_reviewed"],
                rep.json()["auto_reviewed"],
                rep.json()["group_accuracy_pct"],
            ) == (3, 1, 50.0)

        plain_cookies = _register_and_login(reports_api_client, "no_reports_viewer")
        with TestClient(reports_api_client.app) as plain_client:
            assert (
                plain_client.get(
                    "/api/reports/classification-overrides", cookies=plain_cookies
                ).status_code
                == 403
            )


class TestPerAnalysisMetadataReports:
    """Reports totals, classification overrides, and issues filter by per-analysis metadata (#801)."""

    @pytest.mark.parametrize(
        ("params", "expected_job_ids"),
        [
            ({"version": "8.2.4"}, {"run-113"}),
            ({"version": "8.3.4"}, {"run-115"}),
            ({"version": "8.0.0"}, {"run-legacy"}),
            ({"tags": "repo-stage"}, {"run-113"}),
            ({"tags": "repo-ga"}, {"run-115"}),
            ({"tags": "legacy-lbl"}, {"run-legacy"}),
            ({"exclude_tags": "legacy-lbl"}, {"run-113", "run-115"}),
            ({"team": "mta"}, {"run-113", "run-115", "run-legacy"}),
        ],
    )
    def test_reports_endpoints_respect_per_analysis_metadata_and_legacy_fallback(
        self,
        reports_api_client: TestClient,
        temp_db_path: Path,
        params: dict[str, str],
        expected_job_ids: set[str],
    ) -> None:
        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.set_job_metadata(
                    "mta-ops-cli-tests",
                    team="mta",
                    tier="t1",
                    version="8.0.0",
                    labels=["legacy-lbl"],
                )
                for jid, bnum, test_name in (
                    ("run-113", 113, "test_cli_113"),
                    ("run-115", 115, "test_cli_115"),
                    ("run-legacy", 100, "test_cli_100"),
                ):
                    result_payload = {
                        "job_name": "mta-ops-cli-tests",
                        "build_number": bnum,
                        "failures": [
                            {
                                "test_name": test_name,
                                "error": "boom",
                                "error_signature": f"sig-{bnum}",
                                "analysis": {"classification": "CODE ISSUE"},
                            }
                        ],
                    }
                    await storage.save_result(
                        jid,
                        f"https://jenkins.example.com/job/mta-ops-cli-tests/{bnum}",
                        "completed",
                        result_payload,
                    )
                    await storage.populate_failure_history(jid, result_payload)
                    await storage.set_reviewed(jid, test_name, True, username="alice")
                    async with storage._connect_db() as conn:
                        await conn.execute(
                            "INSERT INTO test_classifications "
                            "(test_name, job_name, parent_job_name, classification, "
                            "original_classification, created_by, job_id, visible) "
                            "VALUES (?, '', 'mta-ops-cli-tests', 'PRODUCT BUG', "
                            "'CODE ISSUE', 'alice', ?, 1)",
                            (test_name, jid),
                        )
                        await conn.commit()
                    await storage.add_comment(
                        jid,
                        test_name,
                        f"Created GitHub Issue: [Bug {bnum}](https://github.com/org/repo/issues/{bnum})",
                        username="alice",
                    )
                await storage.set_result_metadata(
                    "run-113", version="8.2.4", labels=["mta-8.2.4", "repo-stage"]
                )
                await storage.set_result_metadata(
                    "run-115", version="8.3.4", labels=["mta-8.3.4", "repo-ga"]
                )

        asyncio.run(_seed())

        totals = reports_api_client.get("/api/reports/totals", params=params)
        assert totals.status_code == 200
        assert {j["job_id"] for j in totals.json()["jobs"]} == expected_job_ids
        assert totals.json()["total_jobs"] == len(expected_job_ids)

        overrides = reports_api_client.get(
            "/api/reports/classification-overrides", params=params
        )
        assert overrides.status_code == 200
        assert {d["job_id"] for d in overrides.json()["details"]} == expected_job_ids
        assert overrides.json()["total_reviewed"] == len(expected_job_ids)
        assert overrides.json()["human_reviewed"] == len(expected_job_ids)

        issues = reports_api_client.get("/api/reports/issues-created", params=params)
        assert issues.status_code == 200
        assert {i["job_id"] for i in issues.json()["issues"]} == expected_job_ids
        assert issues.json()["github_total"] == len(expected_job_ids)

    def test_legacy_child_override_keeps_child_job_metadata_filter(
        self, reports_api_client: TestClient, temp_db_path: Path
    ) -> None:
        """Legacy child-job overrides still filter by child job_metadata when parent differs."""

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.set_job_metadata(
                    "parent-pipe", team="parent-team", labels=["parent-lbl"]
                )
                await storage.set_job_metadata(
                    "child-storage", team="child-team", labels=["child-lbl"]
                )
                payload = {
                    "job_name": "parent-pipe",
                    "build_number": 50,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-storage",
                            "build_number": 7,
                            "failures": [
                                {
                                    "test_name": "test_child_disk",
                                    "error": "disk full",
                                    "error_signature": "sig-child-1",
                                    "analysis": {"classification": "CODE ISSUE"},
                                }
                            ],
                        }
                    ],
                }
                await storage.save_result(
                    "legacy-child-run",
                    "https://jenkins.example.com/job/parent-pipe/50",
                    "completed",
                    payload,
                )
                await storage.populate_failure_history("legacy-child-run", payload)
                await storage.set_reviewed(
                    "legacy-child-run",
                    "test_child_disk",
                    True,
                    child_job_name="child-storage",
                    child_build_number=7,
                    username="alice",
                )
                async with storage._connect_db() as conn:
                    await conn.execute(
                        "INSERT INTO test_classifications "
                        "(test_name, job_name, parent_job_name, classification, "
                        "original_classification, created_by, job_id, child_build_number, visible) "
                        "VALUES ('test_child_disk', 'child-storage', 'parent-pipe', "
                        "'PRODUCT BUG', 'CODE ISSUE', 'alice', 'legacy-child-run', 7, 1)"
                    )
                    await conn.commit()

        asyncio.run(_seed())
        by_child_team = reports_api_client.get(
            "/api/reports/classification-overrides", params={"team": "child-team"}
        )
        assert by_child_team.status_code == 200
        assert [d["job_id"] for d in by_child_team.json()["details"]] == [
            "legacy-child-run"
        ]
        by_child_lbl = reports_api_client.get(
            "/api/reports/classification-overrides", params={"tags": "child-lbl"}
        )
        assert by_child_lbl.status_code == 200
        assert [d["job_id"] for d in by_child_lbl.json()["details"]] == [
            "legacy-child-run"
        ]
