"""HTTP-level tests for the three reports endpoints (#546 A1/A2)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import storage

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN_KEY}"}

_ENDPOINTS = (
    "/api/reports/totals",
    "/api/reports/classification-overrides",
    "/api/reports/issues-created",
)


@pytest.fixture
def _init_db(temp_db_path: Path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield


@pytest.fixture
def client(_init_db, temp_db_path: Path):
    """Admin-authenticated client; the guard cases ask for a session cookie."""
    import os

    from starlette.testclient import TestClient as _TestClient

    from rootcoz.config import clear_db_settings_cache

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "ADMIN_KEY": _ADMIN_KEY,
        "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
        "SECURE_COOKIES": "false",
        "DB_PATH": str(temp_db_path),
        "REQUIRE_APPROVAL": "false",
    }
    with patch.dict(os.environ, env, clear=True):
        clear_db_settings_cache()
        from rootcoz.main import app

        with _TestClient(app, headers=_ADMIN_HEADERS) as c:
            yield c
    clear_db_settings_cache()


@pytest.fixture
def seeded(_init_db, temp_db_path: Path, client: TestClient):
    """Two jobs: one inside the 2025 window by alice, one in 2026 by bob."""

    async def _run():
        with patch.object(storage, "DB_PATH", temp_db_path):
            for job_id, name, created, submitter, state in (
                ("in-window", "job-alpha", "2025-06-01T10:00:00", "alice", "analyzed"),
                ("out-window", "job-beta", "2026-06-01T10:00:00", "bob", "submitted"),
            ):
                await storage.save_result(
                    job_id,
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
                    job_id,
                    "test_login",
                    "GitHub Issue: [bug](https://github.com/example/repo/issues/1)",
                    username=submitter,
                )
                async with storage._connect_db() as db:
                    await db.execute(
                        "UPDATE results SET created_at = ? WHERE job_id = ?",
                        (created, job_id),
                    )
                    await db.commit()

    asyncio.run(_run())
    return client


def _register_and_login(client: TestClient, username: str) -> dict:
    resp = client.post("/api/auth/register", json={"username": username})
    assert resp.status_code == 200
    api_key = resp.json()["api_key"]
    login = client.post(
        "/api/auth/login", json={"username": username, "api_key": api_key}
    )
    assert login.status_code == 200
    return {"rootcoz_session": login.cookies["rootcoz_session"]}


class TestReportsFilters:
    def test_submitted_by_narrows_each_endpoint(self, seeded) -> None:
        """Each endpoint narrows to the alice job and drops the bob job.

        classification-overrides has no seeded override row here, so it is
        covered at the storage level instead (TestClassificationOverrideFilters).
        """
        for path in _ENDPOINTS:
            if path == "/api/reports/classification-overrides":
                continue
            filtered = seeded.get(path, params={"submitted_by": "alice"})
            assert filtered.status_code == 200, filtered.text
            body = filtered.text
            assert "job-alpha" in body, (path, body)
            assert "job-beta" not in body, (path, body)

    def test_analysis_state_narrows_each_endpoint(self, seeded) -> None:
        for path in _ENDPOINTS:
            if path == "/api/reports/classification-overrides":
                continue
            filtered = seeded.get(path, params={"analysis_state": "submitted"})
            assert filtered.status_code == 200, filtered.text
            body = filtered.text
            assert "job-beta" in body, (path, body)
            assert "job-alpha" not in body, (path, body)

    def test_invalid_analysis_state_is_400(self, seeded) -> None:
        for path in _ENDPOINTS:
            resp = seeded.get(path, params={"analysis_state": "nonsense"})
            assert resp.status_code == 400, (path, resp.text)

    def test_over_long_submitter_is_400(self, seeded) -> None:
        for path in _ENDPOINTS:
            resp = seeded.get(path, params={"submitted_by": "x" * 65})
            assert resp.status_code == 400, (path, resp.text)

    def test_canonical_and_legacy_dates_agree(self, seeded) -> None:
        """The alias pair is genuinely equivalent, seeded so the body can differ.

        ``date_from`` used to be an ignored name, so an all-inside seed would make
        this assertion true on the old code. The seed has a job **outside** the
        window, so an ignored bound changes the body.
        """
        canonical = {"date_from": "2025-01-01", "date_to": "2025-12-31"}
        legacy = {"from": "2025-01-01", "to": "2025-12-31"}
        for path in _ENDPOINTS:
            a = seeded.get(path, params=canonical)
            b = seeded.get(path, params=legacy)
            assert a.status_code == 200 and b.status_code == 200
            assert a.json() == b.json(), path

    def test_canonical_wins_when_both_are_sent(self, seeded) -> None:
        # Differing bounds: only a real 'date_from or legacy_from' resolves to 2025.
        params = {
            "date_from": "2025-01-01",
            "date_to": "2025-12-31",
            "from": "2026-01-01",
            "to": "2026-12-31",
        }
        for path in _ENDPOINTS:
            both = seeded.get(path, params=params)
            canonical = seeded.get(
                path, params={"date_from": "2025-01-01", "date_to": "2025-12-31"}
            )
            assert both.status_code == 200
            assert both.json() == canonical.json(), path


class TestReportsAccessGuard:
    def test_each_endpoint_403_without_can_view_reports(self, seeded) -> None:
        """A plain session (no can_view_reports) is refused by every endpoint."""
        cookies = _register_and_login(seeded, "plainuser")
        with TestClient(seeded.app) as anonymous:
            for path in _ENDPOINTS:
                resp = anonymous.get(path, cookies=cookies)
                assert resp.status_code == 403, (path, resp.text)

    def test_admin_key_is_allowed(self, seeded) -> None:
        for path in _ENDPOINTS:
            resp = seeded.get(path, headers=_ADMIN_HEADERS)
            assert resp.status_code == 200, (path, resp.text)


class TestClassificationOverrideFilters:
    """The third endpoint's new filters, at the level that can seed an override."""

    @pytest.fixture
    def overrides(self, _init_db, temp_db_path: Path):
        async def _run():
            with patch.object(storage, "DB_PATH", temp_db_path):
                async with storage._connect_db() as db:
                    for job_id, submitter, state in (
                        ("ov-alpha", "alice", "analyzed"),
                        ("ov-beta", "bob", "submitted"),
                    ):
                        await db.execute(
                            "INSERT INTO results (job_id, job_name, status,"
                            " created_at, submitted_by, analysis_state)"
                            " VALUES (?, ?, 'completed', '2025-06-01T10:00:00', ?, ?)",
                            (job_id, f"job-{submitter}", submitter, state),
                        )
                        await db.execute(
                            "INSERT INTO failure_history (job_id, job_name,"
                            " build_number, test_name, child_job_name,"
                            " child_build_number)"
                            " VALUES (?, ?, 1, 'test_login', '', 1)",
                            (job_id, f"job-{submitter}"),
                        )
                        await db.execute(
                            "INSERT INTO failure_reviews (job_id, test_name,"
                            " reviewed) VALUES (?, 'test_login', 1)",
                            (job_id,),
                        )
                        await db.execute(
                            "INSERT INTO test_entries (job_id, test_name, status)"
                            " VALUES (?, 'test_login', 'failed')",
                            (job_id,),
                        )
                        await db.execute(
                            "INSERT INTO test_classifications (job_id, job_name,"
                            " test_name, child_build_number, classification,"
                            " pattern, original_classification, original_pattern,"
                            " created_by, created_at, visible)"
                            " VALUES (?, '', 'test_login', 1, 'PRODUCT BUG', '',"
                            " 'FLAKY', '', 'reviewer', '2025-06-02T10:00:00', 1)",
                            (job_id,),
                        )
                    await db.commit()

        asyncio.run(_run())
        return storage

    async def test_submitter_filter_narrows(self, overrides) -> None:
        rows = await overrides.get_report_classification_overrides(submitters={"alice"})
        assert [row["job_id"] for row in rows["details"]] == ["ov-alpha"]

    async def test_analysis_state_filter_narrows(self, overrides) -> None:
        rows = await overrides.get_report_classification_overrides(
            analysis_state="submitted"
        )
        assert [row["job_id"] for row in rows["details"]] == ["ov-beta"]

    async def test_unfiltered_returns_both(self, overrides) -> None:
        rows = await overrides.get_report_classification_overrides()
        assert {row["job_id"] for row in rows["details"]} == {"ov-alpha", "ov-beta"}

    async def test_test_name_filter_narrows_on_the_classification_row(
        self, overrides
    ) -> None:
        """The overrides query has no ``results`` alias: its EXISTS is on its own row."""
        rows = await overrides.get_report_classification_overrides(test_name="test_log")
        assert {row["job_id"] for row in rows["details"]} == {"ov-alpha", "ov-beta"}

        rows = await overrides.get_report_classification_overrides(
            test_name="other_test"
        )
        assert rows["details"] == []

    def test_classification_overrides_api_exposes_accuracy_breakdown(
        self, _init_db, temp_db_path: Path, client: TestClient
    ) -> None:
        """GET /api/reports/classification-overrides exposes human/auto/group accuracy breakdown."""

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.save_result(
                    "api-ov-1",
                    "https://jenkins.example.com/job/api-ov-job/1",
                    "completed",
                    {
                        "job_name": "api-ov-job",
                        "build_number": 1,
                        "analysis_state": "analyzed",
                        "failures": [],
                    },
                )
                async with storage._connect_db() as db:
                    for tname, sig in (
                        ("t_ov_1", "sig_shared"),
                        ("t_ov_2", "sig_shared"),
                        ("t_ok", "sig_ok"),
                        ("t_auto", "sig_auto"),
                    ):
                        await db.execute(
                            "INSERT INTO failure_history"
                            " (job_id, job_name, build_number, test_name,"
                            "  error_signature, classification)"
                            " VALUES ('api-ov-1', 'api-ov-job', 1, ?, ?, 'CODE ISSUE')",
                            (tname, sig),
                        )
                    for tname, user in (
                        ("t_ov_1", "alice"),
                        ("t_ov_2", "alice"),
                        ("t_ok", "alice"),
                        ("t_auto", storage.AI_SYSTEM_USERNAME),
                    ):
                        await db.execute(
                            "INSERT INTO failure_reviews"
                            " (job_id, test_name, reviewed, username)"
                            " VALUES ('api-ov-1', ?, 1, ?)",
                            (tname, user),
                        )
                    for tname in ("t_ov_1", "t_ov_2"):
                        await db.execute(
                            "INSERT INTO test_classifications"
                            " (job_id, job_name, test_name, child_build_number,"
                            "  classification, original_classification,"
                            "  created_by, visible, is_carried_forward)"
                            " VALUES ('api-ov-1', '', ?, 0, 'PRODUCT BUG',"
                            "  'CODE ISSUE', 'alice', 1, 0)",
                            (tname,),
                        )
                    await db.commit()

        asyncio.run(_seed())

        # Admin sees all 6 breakdown fields with accurate values
        admin_resp = client.get("/api/reports/classification-overrides")
        assert admin_resp.status_code == 200, admin_resp.text
        body = admin_resp.json()
        assert body["human_reviewed"] == 3
        assert body["auto_reviewed"] == 1
        assert body["human_ai_accuracy_pct"] == round(1 / 3 * 100, 1)
        assert body["reviewed_groups"] == 2
        assert body["overridden_groups"] == 1
        assert body["group_accuracy_pct"] == 50.0

        # User with can_view_reports=True gets the same 200 payload
        reporter_cookies = _register_and_login(client, "reports_viewer")
        grant_resp = client.put(
            "/api/admin/users/reports_viewer/can-view-reports",
            json={"can_view_reports": True},
        )
        assert grant_resp.status_code == 200, grant_resp.text
        with TestClient(client.app) as reporter_client:
            rep_resp = reporter_client.get(
                "/api/reports/classification-overrides", cookies=reporter_cookies
            )
            assert rep_resp.status_code == 200, rep_resp.text
            rep_body = rep_resp.json()
            assert rep_body["human_reviewed"] == 3
            assert rep_body["auto_reviewed"] == 1
            assert rep_body["group_accuracy_pct"] == 50.0

        # User without can_view_reports is still refused with 403
        plain_cookies = _register_and_login(client, "no_reports_viewer")
        with TestClient(client.app) as plain_client:
            denied = plain_client.get(
                "/api/reports/classification-overrides", cookies=plain_cookies
            )
            assert denied.status_code == 403


class TestReportsTotalsPassedCountApi:
    def test_reports_totals_returns_passed_count_for_all_row_shapes(
        self, _init_db, temp_db_path: Path, client: TestClient
    ) -> None:
        """GET /api/reports/totals exposes passed_count accurately across row shapes."""

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                blob_payload = storage._encode_result_text(
                    json.dumps({"job_name": "j", "failures": [], "pad": "x" * 2048})
                )
                assert isinstance(blob_payload, bytes)
                async with storage._connect_db() as db:
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-v3-blob', 'job-a', 'completed', ?, 0, 4, ?)",
                        (blob_payload, storage._RESULTS_DENORM_VERSION),
                    )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-v2-blob-te', 'job-b', 'completed', ?, 0, 0, 2)",
                        (blob_payload,),
                    )
                    for idx in range(3):
                        await db.execute(
                            "INSERT INTO test_entries (job_id, test_name, status)"
                            " VALUES ('api-v2-blob-te', ?, 'passed')",
                            (f"t_{idx}",),
                        )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-v2-blob-col', 'job-c', 'completed', ?, 0, 5, 2)",
                        (blob_payload,),
                    )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-v2-text', 'job-d', 'completed', ?, 0, 0, 2)",
                        (json.dumps({"passed_count": 7}),),
                    )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-null', 'job-e', 'completed', NULL, 0, 0, 2)"
                    )
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('api-null', 'stale', 'passed')"
                    )
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('api-null', 'stale_skip', 'skipped')"
                    )
                    # Skipped-only job with skipped_count in result_json
                    skipped_blob = storage._encode_result_text(
                        json.dumps(
                            {
                                "job_name": "job-f",
                                "failures": [],
                                "skipped_count": 6,
                                "pad": "x" * 2048,
                            }
                        )
                    )
                    assert isinstance(skipped_blob, bytes)
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-skip-json', 'job-f', 'completed', ?, 0, 0, ?)",
                        (skipped_blob, storage._RESULTS_DENORM_VERSION),
                    )
                    # Skipped-only job falling back to test_entries
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-skip-te', 'job-g', 'completed', ?, 0, 0, ?)",
                        (blob_payload, storage._RESULTS_DENORM_VERSION),
                    )
                    for idx in range(2):
                        await db.execute(
                            "INSERT INTO test_entries (job_id, test_name, status)"
                            " VALUES ('api-skip-te', ?, 'skipped')",
                            (f"t_skip_{idx}",),
                        )
                    await db.commit()

        asyncio.run(_seed())
        resp = client.get("/api/reports/totals", params={"limit": 0})
        assert resp.status_code == 200, resp.text
        by_id = {
            job["job_id"]: (job["passed_count"], job["skipped_count"])
            for job in resp.json()["jobs"]
        }
        assert by_id == {
            "api-v3-blob": (4, 0),
            "api-v2-blob-te": (3, 0),
            "api-v2-blob-col": (5, 0),
            "api-v2-text": (7, 0),
            "api-null": (0, 0),
            "api-skip-json": (0, 6),
            "api-skip-te": (0, 2),
        }

        passed_resp = client.get(
            "/api/reports/totals", params={"test_result": "passed", "limit": 0}
        )
        assert passed_resp.status_code == 200, passed_resp.text
        assert {j["job_id"]: j["passed_count"] for j in passed_resp.json()["jobs"]} == {
            "api-v3-blob": 4,
            "api-v2-blob-te": 3,
            "api-v2-blob-col": 5,
            "api-v2-text": 7,
        }

    def test_reports_totals_handles_oversized_digit_strings_and_explicit_zero_skipped(
        self, _init_db, temp_db_path: Path, client: TestClient
    ) -> None:
        """GET /api/reports/totals returns 200 for oversized count strings and explicit skipped_count=0."""
        huge = "9" * 10000

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                explicit_zero_blob = storage._encode_result_text(
                    json.dumps(
                        {
                            "job_name": "job-zero-skip",
                            "failures": [],
                            "skipped_count": 0,
                            "pad": "x" * 2048,
                        }
                    )
                )
                assert isinstance(explicit_zero_blob, bytes)
                async with storage._connect_db() as db:
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-huge-str', 'job-huge', 'completed', ?, 0, 0, 2)",
                        (json.dumps({"passed_count": huge, "skipped_count": huge}),),
                    )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, job_name, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('api-zero-skip', 'job-zero-skip', 'completed', ?, 0, 3, ?)",
                        (explicit_zero_blob, storage._RESULTS_DENORM_VERSION),
                    )
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('api-zero-skip', 'stale_skip', 'skipped')"
                    )
                    await db.commit()

        asyncio.run(_seed())
        resp = client.get("/api/reports/totals", params={"limit": 0})
        assert resp.status_code == 200, resp.text
        assert {
            j["job_id"]: (j["passed_count"], j["skipped_count"])
            for j in resp.json()["jobs"]
        } == {
            "api-huge-str": (0, 0),
            "api-zero-skip": (3, 0),
        }
