"""Tests for classification error signatures and carried-forward provenance (#694)."""

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch

import aiosqlite
import pytest

from rootcoz import storage
from rootcoz.engine.core import QUERY_MD_PATH
from tests.conftest import admin_login, make_app_client

_SIG_V1 = "a" * 64
_SIG_V2 = "b" * 64
_SIG_V1_JOB2 = "c" * 64
_PARENT_JOB = "pipeline-provenance"
_TEST_NAME = "tests.provenance.TestSig.test_case"


@pytest.fixture
async def setup_test_db(temp_db_path: Path) -> AsyncIterator[Path]:
    """Initialize a temporary SQLite database with storage.DB_PATH patched."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


async def _insert_failure_history(
    db_path: Path,
    job_id: str,
    test_name: str,
    *,
    error_signature: str,
    error_signature_v2: str | None,
    job_name: str = _PARENT_JOB,
    build_number: int = 1,
    classification: str = "CODE ISSUE",
) -> None:
    """Insert a failure_history row for provenance tests."""
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO failure_history "
            "(job_id, job_name, build_number, test_name, error_message, "
            "error_signature, error_signature_v2, classification, pattern, "
            "child_job_name, child_build_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                job_name,
                build_number,
                test_name,
                "AssertionError: boom",
                error_signature,
                error_signature_v2,
                classification,
                "NEW",
                "",
                0,
            ),
        )
        await db.commit()


class TestStorageGetTestClassificationsProvenance:
    """storage.get_test_classifications() exposes signatures and boolean provenance."""

    async def test_get_test_classifications_direct_override_fields(
        self, setup_test_db: Path
    ) -> None:
        """Direct human override returns v1/v2 signatures and bool False provenance."""
        await _insert_failure_history(
            setup_test_db,
            "job-1",
            _TEST_NAME,
            error_signature=_SIG_V1,
            error_signature_v2=_SIG_V2,
        )
        await storage.override_classification(
            job_id="job-1",
            test_name=_TEST_NAME,
            classification="PRODUCT BUG",
            username="alice",
            parent_job_name=_PARENT_JOB,
        )

        rows = await storage.get_test_classifications(test_name=_TEST_NAME)
        assert len(rows) == 1
        row = rows[0]
        assert row["created_by"] == "alice"
        assert row["classification"] == "PRODUCT BUG"
        assert row["error_signature"] == _SIG_V1
        assert row["error_signature_v2"] == _SIG_V2
        assert row["is_carried_forward"] is False
        assert type(row["is_carried_forward"]) is bool

    async def test_get_test_classifications_carried_forward_fields(
        self, setup_test_db: Path
    ) -> None:
        """Carried-forward row returns bool True while direct source stays False."""
        await _insert_failure_history(
            setup_test_db,
            "job-1",
            _TEST_NAME,
            error_signature=_SIG_V1,
            error_signature_v2=_SIG_V2,
        )
        await storage.override_classification(
            job_id="job-1",
            test_name=_TEST_NAME,
            classification="PRODUCT BUG",
            username="alice",
            parent_job_name=_PARENT_JOB,
        )

        # Carry forward into job-2 with matching v2 hash (different v1 anchor)
        result_data_2 = {
            "job_name": _PARENT_JOB,
            "failures": [
                {
                    "test_name": _TEST_NAME,
                    "error_signature": _SIG_V1_JOB2,
                    "error_signature_v2": _SIG_V2,
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
            "child_job_analyses": [],
        }
        carried = await storage.carry_forward_user_overrides("job-2", result_data_2)
        assert carried == 1

        rows = await storage.get_test_classifications(test_name=_TEST_NAME)
        assert len(rows) == 2
        by_job = {r["job_id"]: r for r in rows}

        direct = by_job["job-1"]
        assert direct["created_by"] == "alice"
        assert direct["error_signature"] == _SIG_V1
        assert direct["error_signature_v2"] == _SIG_V2
        assert direct["is_carried_forward"] is False
        assert type(direct["is_carried_forward"]) is bool

        cf = by_job["job-2"]
        assert cf["created_by"] == "alice"
        assert cf["error_signature"] == _SIG_V1_JOB2
        assert cf["error_signature_v2"] == _SIG_V2
        assert cf["is_carried_forward"] is True
        assert type(cf["is_carried_forward"]) is bool

    async def test_get_test_classifications_legacy_null_v2_and_empty_sigs(
        self, setup_test_db: Path
    ) -> None:
        """Legacy pre-v2 (NULL v2) and unbackfilled (empty v1) rows preserve exact values."""
        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "INSERT INTO test_classifications "
                "(test_name, job_name, parent_job_name, job_id, classification, "
                "reason, created_by, visible, child_build_number, "
                "error_signature, error_signature_v2, is_carried_forward) "
                "VALUES (?, '', ?, ?, ?, ?, ?, 1, 0, ?, ?, 0)",
                (
                    _TEST_NAME,
                    _PARENT_JOB,
                    "job-pre-v2",
                    "CODE ISSUE",
                    "Legacy v1 only",
                    "bob",
                    "legacy-v1-anchor",
                    None,
                ),
            )
            await db.execute(
                "INSERT INTO test_classifications "
                "(test_name, job_name, parent_job_name, job_id, classification, "
                "reason, created_by, visible, child_build_number, "
                "error_signature, error_signature_v2, is_carried_forward) "
                "VALUES (?, '', ?, ?, ?, ?, ?, 1, 0, ?, ?, 0)",
                (
                    _TEST_NAME,
                    _PARENT_JOB,
                    "job-unbackfilled",
                    "INFRASTRUCTURE",
                    "Unbackfilled",
                    "bob",
                    "",
                    None,
                ),
            )
            await db.commit()

        rows = await storage.get_test_classifications(test_name=_TEST_NAME)
        by_job = {r["job_id"]: r for r in rows}

        pre_v2 = by_job["job-pre-v2"]
        assert pre_v2["error_signature"] == "legacy-v1-anchor"
        assert pre_v2["error_signature_v2"] is None
        assert pre_v2["is_carried_forward"] is False
        assert type(pre_v2["is_carried_forward"]) is bool

        unbackfilled = by_job["job-unbackfilled"]
        assert unbackfilled["error_signature"] == ""
        assert unbackfilled["error_signature_v2"] is None
        assert unbackfilled["is_carried_forward"] is False
        assert type(unbackfilled["is_carried_forward"]) is bool


class TestApiHistoryClassificationsProvenance:
    """GET /history/classifications exposes signatures and boolean provenance over HTTP."""

    async def test_api_history_classifications_exposes_signatures_and_provenance(
        self, temp_db_path: Path
    ) -> None:
        """Viewer receives v1/v2 signatures and JSON bools; hidden/pattern/unauth stay blocked."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await _insert_failure_history(
                temp_db_path,
                "job-1",
                _TEST_NAME,
                error_signature=_SIG_V1,
                error_signature_v2=_SIG_V2,
            )
            await storage.override_classification(
                job_id="job-1",
                test_name=_TEST_NAME,
                classification="PRODUCT BUG",
                username="alice",
                parent_job_name=_PARENT_JOB,
            )
            await storage.carry_forward_user_overrides(
                "job-2",
                {
                    "job_name": _PARENT_JOB,
                    "failures": [
                        {
                            "test_name": _TEST_NAME,
                            "error_signature": _SIG_V1_JOB2,
                            "error_signature_v2": _SIG_V2,
                            "analysis": {"classification": "CODE ISSUE"},
                        }
                    ],
                    "child_job_analyses": [],
                },
            )
            # Insert a legacy pre-v2 row, a hidden row (visible=0), and a pattern-only row.
            async with aiosqlite.connect(temp_db_path) as db:
                await db.execute(
                    "INSERT INTO test_classifications "
                    "(test_name, job_name, parent_job_name, job_id, classification, "
                    "reason, created_by, visible, child_build_number, "
                    "error_signature, error_signature_v2, is_carried_forward) "
                    "VALUES (?, '', ?, ?, ?, ?, ?, 1, 0, ?, ?, 0)",
                    (
                        _TEST_NAME,
                        _PARENT_JOB,
                        "job-legacy",
                        "CODE ISSUE",
                        "Legacy",
                        "bob",
                        "legacy-v1",
                        None,
                    ),
                )
                await db.execute(
                    "INSERT INTO test_classifications "
                    "(test_name, job_name, parent_job_name, job_id, classification, "
                    "reason, created_by, visible, child_build_number, "
                    "error_signature, error_signature_v2, is_carried_forward) "
                    "VALUES (?, '', ?, ?, ?, ?, ?, 0, 0, ?, ?, 0)",
                    (
                        _TEST_NAME,
                        _PARENT_JOB,
                        "job-hidden",
                        "PRODUCT BUG",
                        "Hidden",
                        "alice",
                        "hidden-sig",
                        "hidden-sig-v2",
                    ),
                )
                await db.execute(
                    "INSERT INTO test_classifications "
                    "(test_name, job_name, parent_job_name, job_id, classification, "
                    "pattern, reason, created_by, visible, child_build_number, "
                    "error_signature, error_signature_v2, is_carried_forward) "
                    "VALUES (?, '', ?, ?, '', ?, ?, ?, 1, 0, ?, ?, 0)",
                    (
                        _TEST_NAME,
                        _PARENT_JOB,
                        "job-pattern",
                        "FLAKY",
                        "Pattern only",
                        "alice",
                        "pat-sig",
                        "pat-sig-v2",
                    ),
                )
                await db.commit()

        for client in make_app_client(temp_db_path):
            # Anonymous request must still be rejected
            unauth = client.get(f"/history/classifications?test_name={_TEST_NAME}")
            assert unauth.status_code == 401

            # Create a viewer user and authenticate with their API key
            admin_cookies = admin_login(client)
            create_resp = client.post(
                "/api/admin/users/create",
                json={"username": "viewer1", "role": "viewer"},
                cookies=admin_cookies,
            )
            assert create_resp.status_code == 200
            viewer_key = create_resp.json()["api_key"]

            resp = client.get(
                f"/history/classifications?test_name={_TEST_NAME}",
                headers={"Authorization": f"Bearer {viewer_key}"},
            )
            assert resp.status_code == 200
            items = resp.json()["classifications"]
            assert len(items) == 3  # excludes job-hidden and job-pattern

            by_job = {item["job_id"]: item for item in items}
            assert set(by_job) == {"job-1", "job-2", "job-legacy"}

            assert by_job["job-1"]["error_signature"] == _SIG_V1
            assert by_job["job-1"]["error_signature_v2"] == _SIG_V2
            assert by_job["job-1"]["is_carried_forward"] is False
            assert type(by_job["job-1"]["is_carried_forward"]) is bool

            assert by_job["job-2"]["error_signature"] == _SIG_V1_JOB2
            assert by_job["job-2"]["error_signature_v2"] == _SIG_V2
            assert by_job["job-2"]["is_carried_forward"] is True
            assert type(by_job["job-2"]["is_carried_forward"]) is bool

            assert by_job["job-legacy"]["error_signature"] == "legacy-v1"
            assert by_job["job-legacy"]["error_signature_v2"] is None
            assert by_job["job-legacy"]["is_carried_forward"] is False
            assert type(by_job["job-legacy"]["is_carried_forward"]) is bool


class TestFailureHistoryPromptStep3:
    """FAILURE_HISTORY_ANALYSIS.md Step 3 scopes deference to matching signature/mechanism."""

    def test_failure_history_prompt_step3_signature_scoped_deference(self) -> None:
        """Step 3 documents signature/provenance fields and removes blanket deference."""
        content = QUERY_MD_PATH.read_text(encoding="utf-8")
        step3_start = content.index("## Step 3:")
        step4_start = content.index("## Step 4:")
        step3 = content[step3_start:step4_start]

        assert "error_signature" in step3
        assert "error_signature_v2" in step3
        assert "is_carried_forward" in step3
        assert "carried-forward" in step3.lower() or "carried forward" in step3.lower()
        assert "direct" in step3.lower()
        assert "failure mechanism" in step3.lower()
        assert "Respect it; do not contradict or change it." not in step3
