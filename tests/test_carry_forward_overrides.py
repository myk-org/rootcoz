"""Unit tests for signature-matched, non-chaining override carry-forward (#693)."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiosqlite
import pytest

from rootcoz import storage

_PARENT_JOB = "pipeline-a"


@pytest.fixture
async def setup_test_db(temp_db_path: Path) -> AsyncIterator[Path]:
    """Initialize a temporary SQLite database with storage.DB_PATH patched."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


async def _add_failure_history(
    db_path: Path,
    job_id: str,
    test_name: str,
    *,
    job_name: str = _PARENT_JOB,
    build_number: int = 1,
    error_signature: str = "",
    error_signature_v2: str | None = None,
    classification: str = "CODE ISSUE",
    pattern: str = "NEW",
    child_job_name: str = "",
    child_build_number: int = 0,
) -> None:
    """Insert a failure_history row for test setup."""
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
                pattern,
                child_job_name,
                child_build_number,
            ),
        )
        await db.commit()


async def _seed_direct_override(
    db_path: Path,
    job_id: str,
    test_name: str,
    *,
    classification: str = "PRODUCT BUG",
    username: str = "alice",
    parent_job_name: str = _PARENT_JOB,
    error_signature: str = "",
    error_signature_v2: str | None = None,
    child_job_name: str = "",
    child_build_number: int = 0,
    created_at: str | None = None,
) -> None:
    """Seed failure_history and record a direct human override via storage."""
    await _add_failure_history(
        db_path,
        job_id,
        test_name,
        job_name=parent_job_name,
        error_signature=error_signature,
        error_signature_v2=error_signature_v2,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
    )
    await storage.override_classification(
        job_id=job_id,
        test_name=test_name,
        classification=classification,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        username=username,
        parent_job_name=parent_job_name,
    )
    if created_at is not None:
        async with aiosqlite.connect(db_path) as db:
            await db.execute(
                "UPDATE test_classifications SET created_at = ? "
                "WHERE job_id = ? AND test_name = ?",
                (created_at, job_id, test_name),
            )
            await db.commit()


def _result_payload(
    failures: list[dict[str, Any]],
    *,
    job_name: str = _PARENT_JOB,
    child_job_analyses: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a minimal parsed analysis result payload."""
    return {
        "job_name": job_name,
        "failures": failures,
        "child_job_analyses": child_job_analyses or [],
    }


async def _fetch_tc_rows(
    db_path: Path,
    job_id: str,
    *,
    columns: str = (
        "test_name, job_name, child_build_number, classification, pattern, "
        "created_by, is_carried_forward, error_signature, error_signature_v2"
    ),
) -> list[dict[str, Any]]:
    """Fetch test_classifications rows for *job_id* ordered by id."""
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {columns} FROM test_classifications "
            "WHERE job_id = ? ORDER BY id ASC",
            (job_id,),
        )
        return [dict(row) for row in await cursor.fetchall()]


async def test_matching_v1_signature_carries_forward(setup_test_db: Path) -> None:
    """Override with v1-only anchor carries forward when new failure shares v1."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        error_signature="v1_a",
        error_signature_v2=None,
    )

    carried = await storage.carry_forward_user_overrides(
        "job-2",
        _result_payload(
            [
                {
                    "test_name": "t1",
                    "error_signature": "v1_a",
                    "error_signature_v2": "v2_a",
                }
            ]
        ),
    )

    assert carried == 1
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["classification"] == "PRODUCT BUG"
    assert rows[0]["created_by"] == "alice"
    assert rows[0]["is_carried_forward"] == 1
    assert rows[0]["error_signature"] == "v1_a"
    assert rows[0]["error_signature_v2"] == "v2_a"


async def test_matching_v2_signature_different_v1_anchor_carries_forward(
    setup_test_db: Path,
) -> None:
    """Override carries forward when v2 signature matches even if v1 anchor differs."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        error_signature="v1_old",
        error_signature_v2="v2_shared",
    )

    carried = await storage.carry_forward_user_overrides(
        "job-2",
        _result_payload(
            [
                {
                    "test_name": "t1",
                    "error_signature": "v1_new",
                    "error_signature_v2": "v2_shared",
                }
            ]
        ),
    )

    assert carried == 1
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["classification"] == "PRODUCT BUG"
    assert rows[0]["is_carried_forward"] == 1
    assert rows[0]["error_signature"] == "v1_new"
    assert rows[0]["error_signature_v2"] == "v2_shared"


async def test_different_signature_does_not_carry_forward(
    setup_test_db: Path,
) -> None:
    """Unrelated failure signature must not inherit an earlier override."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )

    carried = await storage.carry_forward_user_overrides(
        "job-2",
        _result_payload(
            [
                {
                    "test_name": "t1",
                    "error_signature": "v1_b",
                    "error_signature_v2": "v2_b",
                }
            ]
        ),
    )

    assert carried == 0
    rows = await _fetch_tc_rows(setup_test_db, "job-2", columns="id")
    assert rows == []


async def test_missing_signature_fails_closed(setup_test_db: Path) -> None:
    """Missing signatures on either the override or the new failure fail closed."""
    # Case 1: override without any signatures (neither tc nor failure_history)
    await _seed_direct_override(
        setup_test_db,
        "job-no-sig-override",
        "t_no_override_sig",
        classification="PRODUCT BUG",
        error_signature="",
        error_signature_v2=None,
    )
    carried_missing_override_sig = await storage.carry_forward_user_overrides(
        "job-2",
        _result_payload(
            [
                {
                    "test_name": "t_no_override_sig",
                    "error_signature": "v1_a",
                    "error_signature_v2": "v2_a",
                }
            ]
        ),
    )
    assert carried_missing_override_sig == 0

    # Case 2: new failure without any signatures
    await _seed_direct_override(
        setup_test_db,
        "job-with-sig-override",
        "t_no_new_sig",
        classification="PRODUCT BUG",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )
    carried_missing_new_sig = await storage.carry_forward_user_overrides(
        "job-3",
        _result_payload(
            [
                {
                    "test_name": "t_no_new_sig",
                    "error_signature": "",
                    "error_signature_v2": None,
                }
            ]
        ),
    )
    assert carried_missing_new_sig == 0


async def test_carried_forward_row_does_not_chain(setup_test_db: Path) -> None:
    """A carried-forward row must never act as a source for further carry-forward."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )
    assert (
        await storage.carry_forward_user_overrides(
            "job-2",
            _result_payload(
                [
                    {
                        "test_name": "t1",
                        "error_signature": "v1_a",
                        "error_signature_v2": "v2_a",
                    }
                ]
            ),
        )
        == 1
    )

    # Remove the original direct override so only job-2's carried-forward row remains.
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute("DELETE FROM test_classifications WHERE job_id = 'job-1'")
        await db.execute("DELETE FROM failure_history WHERE job_id = 'job-1'")
        await db.commit()

    assert (
        await storage.carry_forward_user_overrides(
            "job-3-match",
            _result_payload(
                [
                    {
                        "test_name": "t1",
                        "error_signature": "v1_a",
                        "error_signature_v2": "v2_a",
                    }
                ]
            ),
        )
        == 0
    )
    assert (
        await storage.carry_forward_user_overrides(
            "job-3-mismatch",
            _result_payload(
                [
                    {
                        "test_name": "t1",
                        "error_signature": "v1_b",
                        "error_signature_v2": "v2_b",
                    }
                ]
            ),
        )
        == 0
    )

    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["is_carried_forward"] == 1


async def test_carried_forward_row_skipped_in_favor_of_older_direct_override(
    setup_test_db: Path,
) -> None:
    """A newer carried-forward row is skipped in favor of an older direct override."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_a",
        created_at="2025-01-01 00:00:01",
    )
    assert (
        await storage.carry_forward_user_overrides(
            "job-2",
            _result_payload([{"test_name": "t1", "error_signature": "v1_a"}]),
        )
        == 1
    )
    # Distinguish job-2's carried-forward row from job-1's direct override so we
    # can prove job-3 copied from job-1 rather than chaining from job-2.
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "UPDATE test_classifications "
            "SET classification = 'INFRASTRUCTURE', created_by = 'bob', "
            "created_at = '2025-01-01 00:00:02' "
            "WHERE job_id = 'job-2'"
        )
        await db.commit()

    carried_match = await storage.carry_forward_user_overrides(
        "job-3-match",
        _result_payload([{"test_name": "t1", "error_signature": "v1_a"}]),
    )
    assert carried_match == 1
    rows = await _fetch_tc_rows(
        setup_test_db,
        "job-3-match",
        columns="classification, created_by",
    )
    assert rows == [{"classification": "PRODUCT BUG", "created_by": "alice"}]

    carried_mismatch = await storage.carry_forward_user_overrides(
        "job-3-mismatch",
        _result_payload([{"test_name": "t1", "error_signature": "v1_b"}]),
    )
    assert carried_mismatch == 0


async def test_selects_older_matching_override_when_newer_override_has_different_signature(
    setup_test_db: Path,
) -> None:
    """When the newest direct override has a different signature, match an older one."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="sig_A",
        created_at="2025-01-01 00:00:01",
    )
    await _seed_direct_override(
        setup_test_db,
        "job-2",
        "t1",
        classification="INFRASTRUCTURE",
        username="bob",
        error_signature="sig_B",
        created_at="2025-01-01 00:00:02",
    )

    carried = await storage.carry_forward_user_overrides(
        "job-3",
        _result_payload([{"test_name": "t1", "error_signature": "sig_A"}]),
    )

    assert carried == 1
    rows = await _fetch_tc_rows(
        setup_test_db, "job-3", columns="classification, created_by"
    )
    assert rows == [{"classification": "PRODUCT BUG", "created_by": "alice"}]


async def test_newer_matching_direct_override_wins_over_older_matching_override(
    setup_test_db: Path,
) -> None:
    """Among multiple matching direct overrides, the newest one wins."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="sig_A",
        created_at="2025-01-01 00:00:01",
    )
    await _seed_direct_override(
        setup_test_db,
        "job-2",
        "t1",
        classification="CODE ISSUE",
        username="bob",
        error_signature="sig_A",
        created_at="2025-01-01 00:00:02",
    )

    carried = await storage.carry_forward_user_overrides(
        "job-3",
        _result_payload([{"test_name": "t1", "error_signature": "sig_A"}]),
    )

    assert carried == 1
    rows = await _fetch_tc_rows(setup_test_db, "job-3")
    assert len(rows) == 1
    assert rows[0]["classification"] == "CODE ISSUE"
    assert rows[0]["created_by"] == "bob"
    assert rows[0]["is_carried_forward"] == 1
    assert rows[0]["error_signature"] == "sig_A"


async def test_override_classification_persists_per_test_signatures_and_provenance(
    setup_test_db: Path,
) -> None:
    """Direct classification and pattern overrides persist per-test signatures and is_carried_forward=0."""
    await _add_failure_history(
        setup_test_db,
        "job-group",
        "t1",
        error_signature="v1_1",
        error_signature_v2="v2_shared",
    )
    await _add_failure_history(
        setup_test_db,
        "job-group",
        "t2",
        error_signature="v1_2",
        error_signature_v2="v2_shared",
    )

    cls_group = await storage.override_classification(
        job_id="job-group",
        test_name="t1",
        classification="PRODUCT BUG",
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    assert set(cls_group) == {"t1", "t2"}

    pat_group = await storage.override_pattern(
        job_id="job-group",
        test_name="t1",
        pattern="FLAKY",
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    assert set(pat_group) == {"t1", "t2"}

    rows = await _fetch_tc_rows(setup_test_db, "job-group")
    cls_by_test = {
        r["test_name"]: r for r in rows if r["classification"] == "PRODUCT BUG"
    }
    pat_by_test = {r["test_name"]: r for r in rows if r["pattern"] == "FLAKY"}

    assert set(cls_by_test) == {"t1", "t2"}
    assert cls_by_test["t1"]["error_signature"] == "v1_1"
    assert cls_by_test["t1"]["error_signature_v2"] == "v2_shared"
    assert cls_by_test["t1"]["is_carried_forward"] == 0
    assert cls_by_test["t2"]["error_signature"] == "v1_2"
    assert cls_by_test["t2"]["error_signature_v2"] == "v2_shared"
    assert cls_by_test["t2"]["is_carried_forward"] == 0

    assert set(pat_by_test) == {"t1", "t2"}
    assert pat_by_test["t1"]["error_signature"] == "v1_1"
    assert pat_by_test["t1"]["error_signature_v2"] == "v2_shared"
    assert pat_by_test["t1"]["is_carried_forward"] == 0
    assert pat_by_test["t2"]["error_signature"] == "v1_2"
    assert pat_by_test["t2"]["error_signature_v2"] == "v2_shared"
    assert pat_by_test["t2"]["is_carried_forward"] == 0


async def test_wildcard_child_override_inserts_only_real_test_build_pairs(
    setup_test_db: Path,
) -> None:
    """Wildcard child override inserts only real (test, build) pairs with their own signatures."""
    await _add_failure_history(
        setup_test_db,
        "job-wild",
        "t1",
        job_name="pipe",
        error_signature="v1_t1",
        error_signature_v2="v2_shared",
        child_job_name="child-a",
        child_build_number=10,
    )
    await _add_failure_history(
        setup_test_db,
        "job-wild",
        "t2",
        job_name="pipe",
        error_signature="v1_t2",
        error_signature_v2="v2_shared",
        child_job_name="child-a",
        child_build_number=20,
    )

    group = await storage.override_classification(
        job_id="job-wild",
        test_name="t1",
        classification="PRODUCT BUG",
        child_job_name="child-a",
        child_build_number=0,
        username="alice",
        parent_job_name="pipe",
    )
    assert set(group) == {"t1", "t2"}

    rows = await _fetch_tc_rows(setup_test_db, "job-wild")
    assert len(rows) == 2

    rows_by_pair = {(r["test_name"], r["child_build_number"]): r for r in rows}
    assert set(rows_by_pair) == {("t1", 10), ("t2", 20)}
    assert ("t1", 20) not in rows_by_pair
    assert ("t2", 10) not in rows_by_pair

    assert rows_by_pair[("t1", 10)]["error_signature"] == "v1_t1"
    assert rows_by_pair[("t1", 10)]["error_signature_v2"] == "v2_shared"
    assert rows_by_pair[("t1", 10)]["is_carried_forward"] == 0

    assert rows_by_pair[("t2", 20)]["error_signature"] == "v1_t2"
    assert rows_by_pair[("t2", 20)]["error_signature_v2"] == "v2_shared"
    assert rows_by_pair[("t2", 20)]["is_carried_forward"] == 0

    # Ensure t1's v1 anchor did not leak onto t2.
    carried = await storage.carry_forward_user_overrides(
        "job-wild-next",
        _result_payload(
            [],
            job_name="pipe",
            child_job_analyses=[
                {
                    "job_name": "child-a",
                    "build_number": 21,
                    "failures": [
                        {
                            "test_name": "t2",
                            "error_signature": "v1_t1",
                            "error_signature_v2": None,
                        }
                    ],
                }
            ],
        ),
    )
    assert carried == 0


async def test_legacy_unbackfilled_row_falls_back_readonly_to_failure_history(
    setup_test_db: Path,
) -> None:
    """Legacy row with empty signatures falls back read-only to failure_history."""
    await _add_failure_history(
        setup_test_db,
        "job-1",
        "t1",
        error_signature="v1_a",
        error_signature_v2=None,
    )
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "INSERT INTO test_classifications "
            "(test_name, job_name, parent_job_name, job_id, classification, "
            "reason, created_by, visible, child_build_number) "
            "VALUES ('t1', '', ?, 'job-1', 'PRODUCT BUG', 'User override', 'alice', 1, 0)",
            (_PARENT_JOB,),
        )
        await db.commit()

    assert (
        await storage.carry_forward_user_overrides(
            "job-2-match",
            _result_payload([{"test_name": "t1", "error_signature": "v1_a"}]),
        )
        == 1
    )
    assert (
        await storage.carry_forward_user_overrides(
            "job-2-mismatch",
            _result_payload([{"test_name": "t1", "error_signature": "v1_b"}]),
        )
        == 0
    )

    legacy_rows = await _fetch_tc_rows(setup_test_db, "job-1")
    assert len(legacy_rows) == 1
    assert legacy_rows[0]["error_signature"] == ""
    assert legacy_rows[0]["error_signature_v2"] is None


async def test_nested_failed_children_carry_forward(setup_test_db: Path) -> None:
    """Failures nested under failed_children carry forward on match and skip on mismatch."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t_nested",
        classification="CODE ISSUE",
        username="alice",
        error_signature="v1_nested",
        error_signature_v2="v2_nested",
        child_job_name="grandchild-job",
        child_build_number=42,
    )

    def _nested_payload(sig_v1: str, sig_v2: str) -> dict[str, Any]:
        return _result_payload(
            [],
            child_job_analyses=[
                {
                    "job_name": "child-job",
                    "build_number": 10,
                    "failures": [],
                    "failed_children": [
                        {
                            "job_name": "grandchild-job",
                            "build_number": 43,
                            "failures": [
                                {
                                    "test_name": "t_nested",
                                    "error_signature": sig_v1,
                                    "error_signature_v2": sig_v2,
                                }
                            ],
                        }
                    ],
                }
            ],
        )

    assert (
        await storage.carry_forward_user_overrides(
            "job-2-match", _nested_payload("v1_nested", "v2_nested")
        )
        == 1
    )
    rows = await _fetch_tc_rows(setup_test_db, "job-2-match")
    assert len(rows) == 1
    assert rows[0]["test_name"] == "t_nested"
    assert rows[0]["job_name"] == "grandchild-job"
    assert rows[0]["child_build_number"] == 43
    assert rows[0]["classification"] == "CODE ISSUE"
    assert rows[0]["is_carried_forward"] == 1
    assert rows[0]["error_signature"] == "v1_nested"
    assert rows[0]["error_signature_v2"] == "v2_nested"

    assert (
        await storage.carry_forward_user_overrides(
            "job-2-mismatch", _nested_payload("v1_other", "v2_other")
        )
        == 0
    )


async def test_startup_migration_backfills_legacy_provenance_and_signatures(
    temp_db_path: Path,
) -> None:
    """Startup migration idempotently backfills provenance and signatures on pre-#693 DBs."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        # Bootstrap baseline tables & pre-#693 migration markers.
        await storage.init_db()

        # Rewind test_classifications to the exact pre-#693 schema and clear the
        # #693 migration marker so init_db() runs the upgrade path from scratch.
        async with aiosqlite.connect(temp_db_path) as db:
            await db.execute("DROP TABLE test_classifications")
            await db.execute(
                """
                CREATE TABLE test_classifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    test_name TEXT NOT NULL,
                    job_name TEXT NOT NULL DEFAULT '',
                    parent_job_name TEXT NOT NULL DEFAULT '',
                    classification TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    references_info TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT '',
                    job_id TEXT NOT NULL DEFAULT '',
                    child_build_number INTEGER NOT NULL DEFAULT 0,
                    visible INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    pattern TEXT NOT NULL DEFAULT '',
                    original_classification TEXT NOT NULL DEFAULT '',
                    original_pattern TEXT NOT NULL DEFAULT ''
                )
                """
            )
            await db.execute(
                "DELETE FROM _migrations_applied "
                "WHERE key = 'backfill_tc_signatures_and_provenance_v1'"
            )
            await db.commit()

        await _add_failure_history(
            temp_db_path,
            "job-direct",
            "t_direct",
            error_signature="v1_direct",
            error_signature_v2="v2_direct",
        )
        await _add_failure_history(
            temp_db_path,
            "job-cf-named",
            "t_cf_named",
            error_signature="v1_cf_named",
            error_signature_v2="v2_cf_named",
        )
        await _add_failure_history(
            temp_db_path,
            "job-cf-anon",
            "t_cf_anon",
            error_signature="v1_cf_anon",
            error_signature_v2="v2_cf_anon",
        )

        async with aiosqlite.connect(temp_db_path) as db:
            await db.executemany(
                "INSERT INTO test_classifications "
                "(test_name, job_name, parent_job_name, job_id, classification, "
                "reason, created_by, visible, child_build_number) "
                "VALUES (?, '', ?, ?, ?, ?, ?, 1, 0)",
                [
                    (
                        "t_direct",
                        _PARENT_JOB,
                        "job-direct",
                        "PRODUCT BUG",
                        "User override",
                        "alice",
                    ),
                    (
                        "t_cf_named",
                        _PARENT_JOB,
                        "job-cf-named",
                        "PRODUCT BUG",
                        "Carried forward from user override by alice",
                        "alice",
                    ),
                    (
                        "t_cf_anon",
                        _PARENT_JOB,
                        "job-cf-anon",
                        "INFRASTRUCTURE",
                        "Carried forward from user override",
                        "",
                    ),
                ],
            )
            await db.commit()

        # Run startup migration twice to verify idempotency.
        await storage.init_db()
        await storage.init_db()

        async with aiosqlite.connect(temp_db_path) as db:
            cursor = await db.execute(
                "SELECT 1 FROM _migrations_applied "
                "WHERE key = 'backfill_tc_signatures_and_provenance_v1'"
            )
            assert await cursor.fetchone() is not None

        direct_rows = await _fetch_tc_rows(temp_db_path, "job-direct")
        assert len(direct_rows) == 1
        assert direct_rows[0]["is_carried_forward"] == 0
        assert direct_rows[0]["error_signature"] == "v1_direct"
        assert direct_rows[0]["error_signature_v2"] == "v2_direct"

        named_cf_rows = await _fetch_tc_rows(temp_db_path, "job-cf-named")
        assert len(named_cf_rows) == 1
        assert named_cf_rows[0]["is_carried_forward"] == 1
        assert named_cf_rows[0]["error_signature"] == "v1_cf_named"
        assert named_cf_rows[0]["error_signature_v2"] == "v2_cf_named"

        anon_cf_rows = await _fetch_tc_rows(temp_db_path, "job-cf-anon")
        assert len(anon_cf_rows) == 1
        assert anon_cf_rows[0]["is_carried_forward"] == 1
        assert anon_cf_rows[0]["error_signature"] == "v1_cf_anon"
        assert anon_cf_rows[0]["error_signature_v2"] == "v2_cf_anon"

        # Migrated carried-forward rows must not chain, while direct overrides still carry forward.
        assert (
            await storage.carry_forward_user_overrides(
                "job-next-cf-named",
                _result_payload(
                    [
                        {
                            "test_name": "t_cf_named",
                            "error_signature": "v1_cf_named",
                            "error_signature_v2": "v2_cf_named",
                        }
                    ]
                ),
            )
            == 0
        )
        assert (
            await storage.carry_forward_user_overrides(
                "job-next-cf-anon",
                _result_payload(
                    [
                        {
                            "test_name": "t_cf_anon",
                            "error_signature": "v1_cf_anon",
                            "error_signature_v2": "v2_cf_anon",
                        }
                    ]
                ),
            )
            == 0
        )
        assert (
            await storage.carry_forward_user_overrides(
                "job-next-direct",
                _result_payload(
                    [
                        {
                            "test_name": "t_direct",
                            "error_signature": "v1_direct",
                            "error_signature_v2": "v2_direct",
                        }
                    ]
                ),
            )
            == 1
        )


async def test_carry_forward_is_idempotent_on_same_job_id(
    setup_test_db: Path,
) -> None:
    """Calling carry_forward_user_overrides twice on the same job inserts once."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )
    payload = _result_payload(
        [
            {
                "test_name": "t1",
                "error_signature": "v1_a",
                "error_signature_v2": "v2_a",
            }
        ]
    )

    first = await storage.carry_forward_user_overrides("job-2", payload)
    with patch.object(storage.logger, "debug") as mock_debug:
        second = await storage.carry_forward_user_overrides("job-2", payload)

    assert first == 1
    assert second == 0
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["classification"] == "PRODUCT BUG"
    assert rows[0]["is_carried_forward"] == 1
    assert any(
        "Skipped %d already-classified failure(s) during carry-forward"
        in str(call.args[0])
        and call.args[1] == 1
        and call.args[2] == "job-2"
        for call in mock_debug.call_args_list
    )


async def test_carry_forward_preserves_existing_human_primary_override(
    setup_test_db: Path,
) -> None:
    """An existing visible human primary classification on job_id is not overwritten."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )
    # Human classifies job-2 directly before a later carry-forward pass (e.g. submit -> analyze).
    await _seed_direct_override(
        setup_test_db,
        "job-2",
        "t1",
        classification="INFRASTRUCTURE",
        username="bob",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )

    carried = await storage.carry_forward_user_overrides(
        "job-2",
        _result_payload(
            [
                {
                    "test_name": "t1",
                    "error_signature": "v1_a",
                    "error_signature_v2": "v2_a",
                }
            ]
        ),
    )

    assert carried == 0
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["classification"] == "INFRASTRUCTURE"
    assert rows[0]["created_by"] == "bob"
    assert rows[0]["is_carried_forward"] == 0


async def test_carry_forward_not_blocked_by_pattern_only_row(
    setup_test_db: Path,
) -> None:
    """A visible pattern-only row (classification='') must not suppress root-cause carry-forward."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "INSERT INTO test_classifications "
            "(test_name, job_name, parent_job_name, job_id, classification, "
            "pattern, reason, created_by, visible, child_build_number) "
            "VALUES ('t1', '', ?, 'job-2', '', 'FLAKY', 'User pattern', 'bob', 1, 0)",
            (_PARENT_JOB,),
        )
        await db.commit()

    carried = await storage.carry_forward_user_overrides(
        "job-2",
        _result_payload(
            [
                {
                    "test_name": "t1",
                    "error_signature": "v1_a",
                    "error_signature_v2": "v2_a",
                }
            ]
        ),
    )

    assert carried == 1
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 2
    primary_rows = [r for r in rows if r["classification"]]
    pattern_rows = [r for r in rows if r["pattern"] == "FLAKY"]
    assert len(primary_rows) == 1
    assert primary_rows[0]["classification"] == "PRODUCT BUG"
    assert primary_rows[0]["is_carried_forward"] == 1
    assert len(pattern_rows) == 1
    assert pattern_rows[0]["classification"] == ""


async def test_carry_forward_deduplicates_duplicate_failure_entries_in_payload(
    setup_test_db: Path,
) -> None:
    """Duplicate failure entries for the same test key in one payload insert only one row."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )

    carried = await storage.carry_forward_user_overrides(
        "job-2",
        _result_payload(
            [
                {
                    "test_name": "t1",
                    "error_signature": "v1_a",
                    "error_signature_v2": "v2_a",
                },
                {
                    "test_name": "t1",
                    "error_signature": "v1_a",
                    "error_signature_v2": "v2_a",
                },
            ]
        ),
    )

    assert carried == 1
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["classification"] == "PRODUCT BUG"
    assert rows[0]["is_carried_forward"] == 1


async def test_submitted_carried_forward_rows_do_not_skew_reports(
    setup_test_db: Path,
) -> None:
    """Carried-forward rows on a submitted run do not skew report accuracy or overrides."""
    # Baseline: one analyzed job with two human-reviewed failures (1 overridden, 1 confirmed).
    await storage.save_result(
        "job-analyzed",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "analyzed",
            "failures": [
                {
                    "test_name": "t1",
                    "error_signature": "v1_a",
                    "error_signature_v2": "v2_a",
                },
                {
                    "test_name": "t2",
                    "error_signature": "v1_b",
                    "error_signature_v2": "v2_b",
                },
            ],
        },
    )
    await _seed_direct_override(
        setup_test_db,
        "job-analyzed",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )
    await _add_failure_history(
        setup_test_db,
        "job-analyzed",
        "t2",
        error_signature="v1_b",
        error_signature_v2="v2_b",
        classification="CODE ISSUE",
    )
    await storage.set_reviewed("job-analyzed", "t1", True, username="alice")
    await storage.set_reviewed("job-analyzed", "t2", True, username="alice")

    baseline = await storage.get_report_classification_overrides()
    assert baseline["human_reviewed"] == 2
    assert baseline["human_ai_accuracy_pct"] == 50.0
    assert baseline["total"] == 1

    # Add a submitted (ingest-only) run with a matching failure and carry forward.
    submitted_payload = {
        "job_name": _PARENT_JOB,
        "analysis_state": "submitted",
        "failures": [
            {
                "test_name": "t1",
                "error_signature": "v1_a",
                "error_signature_v2": "v2_a",
            }
        ],
    }
    await storage.save_result("job-submitted", "", "completed", submitted_payload)
    assert (
        await storage.carry_forward_user_overrides("job-submitted", submitted_payload)
        == 1
    )
    # Even if a human marks the submitted failure reviewed, reports stay unchanged.
    await storage.set_reviewed("job-submitted", "t1", True, username="alice")

    after = await storage.get_report_classification_overrides()
    assert after["total"] == baseline["total"]
    assert after["human_reviewed"] == baseline["human_reviewed"]
    assert after["auto_reviewed"] == baseline["auto_reviewed"]
    assert after["human_ai_accuracy_pct"] == baseline["human_ai_accuracy_pct"]
    assert after["reviewed_groups"] == baseline["reviewed_groups"]
    assert after["overridden_groups"] == baseline["overridden_groups"]
    assert after["group_accuracy_pct"] == baseline["group_accuracy_pct"]
    assert after["details"] == baseline["details"]


async def test_carry_forward_fails_closed_on_ambiguous_multi_signature_same_context(
    setup_test_db: Path,
) -> None:
    """Conflicting signatures for the same test context in one run fail closed."""
    await _seed_direct_override(
        setup_test_db,
        "job-1a",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="sig_A",
        error_signature_v2="v2_A",
    )
    await _seed_direct_override(
        setup_test_db,
        "job-1b",
        "t1",
        classification="INFRASTRUCTURE",
        username="bob",
        error_signature="sig_B",
        error_signature_v2="v2_B",
    )

    with patch.object(storage.logger, "debug") as mock_debug:
        carried = await storage.carry_forward_user_overrides(
            "job-ambiguous",
            _result_payload(
                [
                    {
                        "test_name": "t1",
                        "error_signature": "sig_A",
                        "error_signature_v2": "v2_A",
                    },
                    {
                        "test_name": "t1",
                        "error_signature": "sig_B",
                        "error_signature_v2": "v2_B",
                    },
                ]
            ),
        )

    assert carried == 0
    assert await _fetch_tc_rows(setup_test_db, "job-ambiguous", columns="id") == []
    assert any(
        "Skipped %d ambiguous multi-signature failure key(s)" in str(call.args[0])
        and call.args[1] == 1
        and call.args[2] == "job-ambiguous"
        for call in mock_debug.call_args_list
    )


async def test_carry_forward_atomic_guard_preserves_concurrent_human_override(
    setup_test_db: Path,
) -> None:
    """A human override committed after the initial snapshot is never shadowed."""
    from contextlib import asynccontextmanager

    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )

    real_connect_db = storage._connect_db
    injected = False

    @asynccontextmanager
    async def _racing_connect_db(*args: Any, **kwargs: Any):
        async with real_connect_db(*args, **kwargs) as db:
            real_execute = db.execute

            async def _intercepted_execute(sql: str, parameters: Any = ()):
                nonlocal injected
                if not injected and sql == "BEGIN IMMEDIATE":
                    injected = True
                    # Commit a concurrent human override on a separate connection
                    # right after the initial snapshot and before the write lock.
                    async with aiosqlite.connect(setup_test_db) as rival:
                        await rival.execute(
                            "INSERT INTO test_classifications "
                            "(test_name, job_name, parent_job_name, job_id, classification, "
                            "reason, created_by, visible, child_build_number, "
                            "error_signature, error_signature_v2, is_carried_forward) "
                            "VALUES ('t1', '', ?, 'job-2', 'INFRASTRUCTURE', 'User override', "
                            "'bob', 1, 0, 'v1_a', 'v2_a', 0)",
                            (_PARENT_JOB,),
                        )
                        await rival.commit()
                return await real_execute(sql, parameters)

            with patch.object(db, "execute", side_effect=_intercepted_execute):
                yield db

    with patch.object(storage, "_connect_db", side_effect=_racing_connect_db):
        carried = await storage.carry_forward_user_overrides(
            "job-2",
            _result_payload(
                [
                    {
                        "test_name": "t1",
                        "error_signature": "v1_a",
                        "error_signature_v2": "v2_a",
                    }
                ]
            ),
        )

    assert injected is True
    assert carried == 0
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["classification"] == "INFRASTRUCTURE"
    assert rows[0]["created_by"] == "bob"
    assert rows[0]["is_carried_forward"] == 0


async def test_carry_forward_matches_second_group_member_legacy_anchor(
    setup_test_db: Path,
) -> None:
    """An older v1-only override matching a non-first v2 group member still carries forward."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_second",
        error_signature_v2=None,
    )

    carried = await storage.carry_forward_user_overrides(
        "job-2",
        _result_payload(
            [
                {
                    "test_name": "t1",
                    "error_signature": "v1_first",
                    "error_signature_v2": "v2_shared",
                },
                {
                    "test_name": "t1",
                    "error_signature": "v1_second",
                    "error_signature_v2": "v2_shared",
                },
            ]
        ),
    )

    assert carried == 1
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["classification"] == "PRODUCT BUG"
    assert rows[0]["created_by"] == "alice"
    assert rows[0]["is_carried_forward"] == 1
    assert rows[0]["error_signature"] == "v1_second"
    assert rows[0]["error_signature_v2"] == "v2_shared"


async def test_get_parent_job_name_falls_back_to_results_column_and_zstd_json(
    setup_test_db: Path,
) -> None:
    """get_parent_job_name_for_test prefers results.job_name, else decodes zstd result_json."""
    padding = "x" * 2048

    # 1. Non-empty results.job_name returns immediately without decompressing result_json.
    await storage.save_result(
        "job-col-name",
        "",
        "completed",
        {
            "job_name": "denorm-job-name",
            "analysis_state": "submitted",
            "failures": [{"test_name": "t1", "error_message": padding}],
        },
    )
    async with aiosqlite.connect(setup_test_db) as db:
        cur = await db.execute(
            "SELECT result_json FROM results WHERE job_id = ?", ("job-col-name",)
        )
        raw = (await cur.fetchone())[0]
    assert isinstance(raw, bytes)  # zstd-compressed (>= 1 KB)

    with patch.object(
        storage,
        "parse_result_json_lenient",
        wraps=storage.parse_result_json_lenient,
    ) as spy_parse:
        resolved = await storage.get_parent_job_name_for_test(
            "t1", job_id="job-col-name"
        )
    assert resolved == "denorm-job-name"
    assert spy_parse.call_count == 0

    # 2. Empty results.job_name falls back to zstd-compressed result_json["job_name"].
    await storage.save_result(
        "job-zstd-json",
        "",
        "completed",
        {
            "job_name": "zstd-json-job",
            "analysis_state": "submitted",
            "failures": [{"test_name": "t1", "error_message": padding}],
        },
    )
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "UPDATE results SET job_name = '' WHERE job_id = ?", ("job-zstd-json",)
        )
        await db.commit()
        cur = await db.execute(
            "SELECT result_json FROM results WHERE job_id = ?", ("job-zstd-json",)
        )
        raw_zstd = (await cur.fetchone())[0]
    assert isinstance(raw_zstd, bytes)

    assert (
        await storage.get_parent_job_name_for_test("t1", job_id="job-zstd-json")
        == "zstd-json-job"
    )

    # 3. Empty job_name in failure_history falls back to results.
    await _add_failure_history(
        setup_test_db,
        "job-empty-fh",
        "t1",
        job_name="",
        error_signature="v1_e",
    )
    await storage.save_result(
        "job-empty-fh",
        "",
        "completed",
        {"job_name": "recovered-from-results", "failures": []},
    )
    assert (
        await storage.get_parent_job_name_for_test("t1", job_id="job-empty-fh")
        == "recovered-from-results"
    )

    # 4. Missing everywhere returns "".
    assert (
        await storage.get_parent_job_name_for_test("t1", job_id="job-nonexistent") == ""
    )


async def test_override_classification_on_submitted_job_zstd_grouped_siblings(
    setup_test_db: Path,
) -> None:
    """Overriding a submitted job with >=1 KB zstd result_json populates signatures and siblings."""
    padding = "E" * 2048
    await storage.save_result(
        "job-sub-zstd",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "submitted",
            "failures": [
                "not-a-dict",
                {"test_name": ""},
                {"test_name": 123},
                {
                    "test_name": "t_sib_1",
                    "error_message": padding,
                    "error_signature": "v1_sib_1",
                    "error_signature_v2": "v2_shared",
                    "analysis": {"classification": "", "pattern": ""},
                },
                {
                    "test_name": "t_sib_2",
                    "error_message": padding,
                    "error_signature": "v1_sib_2",
                    "error_signature_v2": "v2_shared",
                    "analysis": {"classification": "", "pattern": ""},
                },
                {
                    "test_name": "t_other",
                    "error_message": "different",
                    "error_signature": "v1_other",
                    "error_signature_v2": "v2_other",
                    "analysis": {"classification": "", "pattern": ""},
                },
            ],
            "child_job_analyses": [],
        },
    )
    async with aiosqlite.connect(setup_test_db) as db:
        cur = await db.execute(
            "SELECT result_json FROM results WHERE job_id = ?", ("job-sub-zstd",)
        )
        assert isinstance((await cur.fetchone())[0], bytes)

    # Direct storage caller passes parent_job_name="" — fallback must still resolve it.
    group = await storage.override_classification(
        job_id="job-sub-zstd",
        test_name="t_sib_1",
        classification="PRODUCT BUG",
        username="alice",
        parent_job_name="",
    )
    assert group == ["t_sib_1", "t_sib_2"]

    rows = await _fetch_tc_rows(
        setup_test_db,
        "job-sub-zstd",
        columns=(
            "test_name, parent_job_name, classification, original_classification, "
            "created_by, is_carried_forward, error_signature, error_signature_v2"
        ),
    )
    assert len(rows) == 2
    by_test = {r["test_name"]: r for r in rows}
    assert set(by_test) == {"t_sib_1", "t_sib_2"}
    assert by_test["t_sib_1"] == {
        "test_name": "t_sib_1",
        "parent_job_name": _PARENT_JOB,
        "classification": "PRODUCT BUG",
        "original_classification": "",
        "created_by": "alice",
        "is_carried_forward": 0,
        "error_signature": "v1_sib_1",
        "error_signature_v2": "v2_shared",
    }
    assert by_test["t_sib_2"] == {
        "test_name": "t_sib_2",
        "parent_job_name": _PARENT_JOB,
        "classification": "PRODUCT BUG",
        "original_classification": "",
        "created_by": "alice",
        "is_carried_forward": 0,
        "error_signature": "v1_sib_2",
        "error_signature_v2": "v2_shared",
    }

    # Subsequent submitted run carries forward overrides for both siblings.
    carried = await storage.carry_forward_user_overrides(
        "job-sub-next",
        _result_payload(
            [
                {
                    "test_name": "t_sib_1",
                    "error_signature": "v1_new_1",
                    "error_signature_v2": "v2_shared",
                },
                {
                    "test_name": "t_sib_2",
                    "error_signature": "v1_new_2",
                    "error_signature_v2": "v2_shared",
                },
                {
                    "test_name": "t_other",
                    "error_signature": "v1_other",
                    "error_signature_v2": "v2_other",
                },
            ]
        ),
    )
    assert carried == 2
    next_rows = await _fetch_tc_rows(setup_test_db, "job-sub-next")
    assert {r["test_name"] for r in next_rows} == {"t_sib_1", "t_sib_2"}
    assert all(
        r["classification"] == "PRODUCT BUG" and r["is_carried_forward"] == 1
        for r in next_rows
    )


async def test_repeat_overrides_on_submitted_job_keep_original_empty_and_preserve_reports(
    setup_test_db: Path,
) -> None:
    """Repeat overrides on a submitted job keep original_* empty even after in-place analyze."""
    # Baseline analyzed job: 2 human-reviewed failures, 1 overridden -> 50% accuracy, total=1.
    await storage.save_result(
        "job-base",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "analyzed",
            "failures": [
                {
                    "test_name": "t_base_1",
                    "error_signature": "v1_b1",
                    "error_signature_v2": "v2_b1",
                },
                {
                    "test_name": "t_base_2",
                    "error_signature": "v1_b2",
                    "error_signature_v2": "v2_b2",
                },
            ],
        },
    )
    await _seed_direct_override(
        setup_test_db,
        "job-base",
        "t_base_1",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="v1_b1",
        error_signature_v2="v2_b1",
    )
    await _add_failure_history(
        setup_test_db,
        "job-base",
        "t_base_2",
        error_signature="v1_b2",
        error_signature_v2="v2_b2",
        classification="CODE ISSUE",
    )
    await storage.set_reviewed("job-base", "t_base_1", True, username="alice")
    await storage.set_reviewed("job-base", "t_base_2", True, username="alice")

    baseline = await storage.get_report_classification_overrides()
    assert baseline["total"] == 1
    assert baseline["human_reviewed"] == 2
    assert baseline["human_ai_accuracy_pct"] == 50.0

    # Submitted job with repeat human classification & pattern overrides + result_json patching.
    await storage.save_result(
        "job-sub-repeat",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "submitted",
            "failures": [
                {
                    "test_name": "t_sub",
                    "error_signature": "v1_sub",
                    "error_signature_v2": "v2_sub",
                    "analysis": {"classification": "", "pattern": ""},
                }
            ],
        },
    )
    await storage.override_classification(
        job_id="job-sub-repeat",
        test_name="t_sub",
        classification="PRODUCT BUG",
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    # Simulate endpoint patching result_json after the first human override.
    await storage.patch_result_json(
        "job-sub-repeat",
        lambda rd: rd["failures"][0]["analysis"].update(
            {"classification": "PRODUCT BUG"}
        ),
    )
    # Second human classification override.
    await storage.override_classification(
        job_id="job-sub-repeat",
        test_name="t_sub",
        classification="CODE ISSUE",
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    await storage.patch_result_json(
        "job-sub-repeat",
        lambda rd: rd["failures"][0]["analysis"].update(
            {"classification": "CODE ISSUE"}
        ),
    )
    # Two consecutive pattern overrides with result_json patching in between.
    await storage.override_pattern(
        job_id="job-sub-repeat",
        test_name="t_sub",
        pattern="FLAKY",
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    await storage.patch_result_json(
        "job-sub-repeat",
        lambda rd: rd["failures"][0]["analysis"].update({"pattern": "FLAKY"}),
    )
    await storage.override_pattern(
        job_id="job-sub-repeat",
        test_name="t_sub",
        pattern="REGRESSION",
        username="alice",
        parent_job_name=_PARENT_JOB,
    )

    tc_rows = await _fetch_tc_rows(
        setup_test_db,
        "job-sub-repeat",
        columns=(
            "classification, original_classification, pattern, original_pattern, "
            "error_signature, error_signature_v2"
        ),
    )
    assert len(tc_rows) == 4
    assert all(r["original_classification"] == "" for r in tc_rows)
    assert all(r["original_pattern"] == "" for r in tc_rows)
    assert all(
        r["error_signature"] == "v1_sub" and r["error_signature_v2"] == "v2_sub"
        for r in tc_rows
    )

    await storage.set_reviewed("job-sub-repeat", "t_sub", True, username="alice")
    after_submitted = await storage.get_report_classification_overrides()
    assert after_submitted["total"] == baseline["total"]
    assert after_submitted["human_reviewed"] == baseline["human_reviewed"]
    assert after_submitted["human_ai_accuracy_pct"] == baseline["human_ai_accuracy_pct"]

    # Simulate subsequent in-place POST /results/{job_id}/analyze populating failure_history.
    await _add_failure_history(
        setup_test_db,
        "job-sub-repeat",
        "t_sub",
        job_name=_PARENT_JOB,
        error_signature="v1_sub",
        error_signature_v2="v2_sub",
        classification="CODE ISSUE",
        pattern="REGRESSION",
    )
    after_analyze = await storage.get_report_classification_overrides()
    assert after_analyze["total"] == baseline["total"]
    assert after_analyze["overridden_groups"] == baseline["overridden_groups"]


async def test_override_classification_on_submitted_child_job_exact_and_wildcards(
    setup_test_db: Path,
) -> None:
    """Child-job overrides on submitted jobs handle exact, signed wildcard, and unsigned wildcard scopes."""
    await storage.save_result(
        "job-sub-children",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "submitted",
            "failures": [
                {
                    "test_name": "t_child",
                    "error_signature": "v1_c",
                    "error_signature_v2": "v2_c",
                }
            ],
            "child_job_analyses": [
                {
                    "job_name": "child-signed",
                    "build_number": 10,
                    "failures": [
                        {
                            "test_name": "t_child",
                            "error_signature": "v1_c10",
                            "error_signature_v2": "v2_c_shared",
                        },
                        {
                            "test_name": "t_child_sib",
                            "error_signature": "v1_s10",
                            "error_signature_v2": "v2_c_shared",
                        },
                    ],
                },
                {
                    "job_name": "child-signed",
                    "build_number": 11,
                    "failures": [
                        {
                            "test_name": "t_child",
                            "error_signature": "v1_c11",
                            "error_signature_v2": "v2_c_shared",
                        }
                    ],
                },
                {
                    "job_name": "child-unsigned",
                    "build_number": 20,
                    "failures": [{"test_name": "t_nosig"}],
                },
                {
                    "job_name": "child-unsigned",
                    "build_number": 21,
                    "failures": [{"test_name": "t_nosig"}],
                },
            ],
        },
    )

    # 1. Exact child build 10 overrides build 10 siblings only (not build 11 or top-level).
    exact_group = await storage.override_classification(
        job_id="job-sub-children",
        test_name="t_child",
        classification="INFRASTRUCTURE",
        child_job_name="child-signed",
        child_build_number=10,
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    assert exact_group == ["t_child", "t_child_sib"]
    rows_exact = await _fetch_tc_rows(setup_test_db, "job-sub-children")
    assert [
        (
            r["test_name"],
            r["job_name"],
            r["child_build_number"],
            r["error_signature"],
            r["error_signature_v2"],
        )
        for r in rows_exact
    ] == [
        ("t_child", "child-signed", 10, "v1_c10", "v2_c_shared"),
        ("t_child_sib", "child-signed", 10, "v1_s10", "v2_c_shared"),
    ]

    # 2. Signed wildcard fans out to build 10 (both siblings) and build 11 (t_child only).
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "DELETE FROM test_classifications WHERE job_id = ?", ("job-sub-children",)
        )
        await db.commit()

    wc_group = await storage.override_classification(
        job_id="job-sub-children",
        test_name="t_child",
        classification="PRODUCT BUG",
        child_job_name="child-signed",
        child_build_number=0,
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    assert wc_group == ["t_child", "t_child_sib"]
    rows_wc = await _fetch_tc_rows(setup_test_db, "job-sub-children")
    assert [
        (
            r["test_name"],
            r["job_name"],
            r["child_build_number"],
            r["error_signature"],
            r["error_signature_v2"],
        )
        for r in rows_wc
    ] == [
        ("t_child", "child-signed", 10, "v1_c10", "v2_c_shared"),
        ("t_child", "child-signed", 11, "v1_c11", "v2_c_shared"),
        ("t_child_sib", "child-signed", 10, "v1_s10", "v2_c_shared"),
    ]

    # 3. Unsigned wildcard still inserts rows for every matching build (20 and 21).
    nosig_group = await storage.override_classification(
        job_id="job-sub-children",
        test_name="t_nosig",
        classification="CODE ISSUE",
        child_job_name="child-unsigned",
        child_build_number=0,
        username="bob",
        parent_job_name=_PARENT_JOB,
    )
    assert nosig_group == ["t_nosig"]
    rows_nosig = [
        r
        for r in await _fetch_tc_rows(setup_test_db, "job-sub-children")
        if r["job_name"] == "child-unsigned"
    ]
    assert [
        (
            r["test_name"],
            r["child_build_number"],
            r["error_signature"],
            r["error_signature_v2"],
        )
        for r in rows_nosig
    ] == [
        ("t_nosig", 20, "", None),
        ("t_nosig", 21, "", None),
    ]


async def test_override_classification_corrupt_result_json_degrades_gracefully(
    setup_test_db: Path,
) -> None:
    """Corrupt/unreadable result_json in results degrades gracefully without raising."""
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "INSERT INTO results (job_id, build_url, status, job_name, result_json) "
            "VALUES (?, '', 'completed', ?, ?)",
            ("job-corrupt", "", b"\x28\xb5\x2f\xfdnot-valid-zstd"),
        )
        await db.commit()

    assert await storage.get_parent_job_name_for_test("t1", job_id="job-corrupt") == ""

    group = await storage.override_classification(
        job_id="job-corrupt",
        test_name="t1",
        classification="CODE ISSUE",
        username="alice",
        parent_job_name="",
    )
    assert group == ["t1"]
    rows = await _fetch_tc_rows(
        setup_test_db,
        "job-corrupt",
        columns="test_name, parent_job_name, classification, original_classification, error_signature, error_signature_v2",
    )
    assert rows == [
        {
            "test_name": "t1",
            "parent_job_name": "",
            "classification": "CODE ISSUE",
            "original_classification": "",
            "error_signature": "",
            "error_signature_v2": None,
        }
    ]

    # Wildcard override on corrupt result_json inserts 0 rows without raising.
    wc_group = await storage.override_classification(
        job_id="job-corrupt",
        test_name="t1",
        classification="CODE ISSUE",
        child_job_name="child-x",
        child_build_number=0,
        username="alice",
        parent_job_name="",
    )
    assert wc_group == ["t1"]
    assert len(await _fetch_tc_rows(setup_test_db, "job-corrupt")) == 1


async def test_override_pattern_on_submitted_job_populates_parent_and_signatures(
    setup_test_db: Path,
) -> None:
    """override_pattern on a submitted job populates parent_job_name, signatures, and empty original_pattern."""
    await storage.save_result(
        "job-sub-pattern",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "submitted",
            "failures": [
                {
                    "test_name": "t_pat",
                    "error_message": "P" * 2048,
                    "error_signature": "v1_pat",
                    "error_signature_v2": "v2_pat",
                }
            ],
        },
    )
    group = await storage.override_pattern(
        job_id="job-sub-pattern",
        test_name="t_pat",
        pattern="FLAKY",
        username="alice",
        parent_job_name="",
    )
    assert group == ["t_pat"]
    rows = await _fetch_tc_rows(
        setup_test_db,
        "job-sub-pattern",
        columns=(
            "test_name, parent_job_name, classification, pattern, original_pattern, "
            "is_carried_forward, error_signature, error_signature_v2"
        ),
    )
    assert rows == [
        {
            "test_name": "t_pat",
            "parent_job_name": _PARENT_JOB,
            "classification": "",
            "pattern": "FLAKY",
            "original_pattern": "",
            "is_carried_forward": 0,
            "error_signature": "v1_pat",
            "error_signature_v2": "v2_pat",
        }
    ]


async def test_override_classification_ambiguous_duplicate_test_fails_closed(
    setup_test_db: Path,
) -> None:
    """Duplicate test_name entries with conflicting signatures fail closed instead of binding to the first."""
    await storage.save_result(
        "job-sub-dup",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "submitted",
            "failures": [
                {
                    "test_name": "t_dup",
                    "error_signature": "v1_first",
                    "error_signature_v2": "v2_first",
                },
                {
                    "test_name": "t_dup",
                    "error_signature": "v1_second",
                    "error_signature_v2": "v2_second",
                },
                {
                    "test_name": "t_sib_first",
                    "error_signature": "v1_sib",
                    "error_signature_v2": "v2_first",
                },
            ],
        },
    )

    group = await storage.override_classification(
        job_id="job-sub-dup",
        test_name="t_dup",
        classification="PRODUCT BUG",
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    assert group == ["t_dup"]
    rows = await _fetch_tc_rows(setup_test_db, "job-sub-dup")
    assert len(rows) == 1
    assert rows[0]["test_name"] == "t_dup"
    assert rows[0]["error_signature"] == ""
    assert rows[0]["error_signature_v2"] is None

    # A later run with only the first signature must NOT inherit the ambiguous override.
    carried = await storage.carry_forward_user_overrides(
        "job-sub-dup-next",
        _result_payload(
            [
                {
                    "test_name": "t_dup",
                    "error_signature": "v1_first",
                    "error_signature_v2": "v2_first",
                }
            ]
        ),
    )
    assert carried == 0

    # Even after in-place analysis populates failure_history with both conflicting
    # rows, carry-forward must still fail closed for both signatures.
    await storage.populate_failure_history(
        "job-sub-dup",
        {
            "job_name": _PARENT_JOB,
            "build_number": 1,
            "failures": [
                {
                    "test_name": "t_dup",
                    "error_message": "first error",
                    "error_signature": "v1_first",
                    "error_signature_v2": "v2_first",
                    "analysis": {"classification": "CODE ISSUE", "pattern": "NEW"},
                },
                {
                    "test_name": "t_dup",
                    "error_message": "second error",
                    "error_signature": "v1_second",
                    "error_signature_v2": "v2_second",
                    "analysis": {"classification": "PRODUCT BUG", "pattern": "NEW"},
                },
            ],
            "child_job_analyses": [],
        },
    )
    for idx, (s1, s2) in enumerate(
        [("v1_first", "v2_first"), ("v1_second", "v2_second")]
    ):
        assert (
            await storage.carry_forward_user_overrides(
                f"job-sub-dup-after-analyze-{idx}",
                _result_payload(
                    [
                        {
                            "test_name": "t_dup",
                            "error_signature": s1,
                            "error_signature_v2": s2,
                        }
                    ]
                ),
            )
            == 0
        )


async def test_override_classification_does_not_merge_shared_v1_with_distinct_v2(
    setup_test_db: Path,
) -> None:
    """Failures sharing a legacy v1 anchor but having distinct v2 hashes stay separate groups."""
    await storage.save_result(
        "job-sub-v1-overlap",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "submitted",
            "failures": [
                {
                    "test_name": "t_card_a",
                    "error_signature": "v1_shared_legacy",
                    "error_signature_v2": "v2_card_a",
                },
                {
                    "test_name": "t_card_b",
                    "error_signature": "v1_shared_legacy",
                    "error_signature_v2": "v2_card_b",
                },
            ],
        },
    )

    group = await storage.override_classification(
        job_id="job-sub-v1-overlap",
        test_name="t_card_a",
        classification="PRODUCT BUG",
        username="alice",
        parent_job_name=_PARENT_JOB,
    )
    assert group == ["t_card_a"]
    rows = await _fetch_tc_rows(setup_test_db, "job-sub-v1-overlap")
    assert [r["test_name"] for r in rows] == ["t_card_a"]
    assert rows[0]["error_signature"] == "v1_shared_legacy"
    assert rows[0]["error_signature_v2"] == "v2_card_a"


async def test_carry_forward_does_not_cross_child_job_scopes(
    setup_test_db: Path,
) -> None:
    """Overrides stay scoped to their own child_job_name and never leak to other children or top-level."""
    await storage.save_result(
        "job-child-scope-src",
        "",
        "completed",
        {
            "job_name": _PARENT_JOB,
            "analysis_state": "submitted",
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "child-a",
                    "build_number": 10,
                    "failures": [
                        {
                            "test_name": "t_shared",
                            "error_signature": "v1_scope",
                            "error_signature_v2": "v2_scope",
                        }
                    ],
                }
            ],
        },
    )
    await storage.override_classification(
        job_id="job-child-scope-src",
        test_name="t_shared",
        classification="INFRASTRUCTURE",
        child_job_name="child-a",
        child_build_number=10,
        username="alice",
        parent_job_name=_PARENT_JOB,
    )

    # Next run has the same test+signature in child-a, child-b, and top-level:
    # ONLY child-a should receive the carried-forward override.
    carried = await storage.carry_forward_user_overrides(
        "job-child-scope-dst",
        _result_payload(
            [
                {
                    "test_name": "t_shared",
                    "error_signature": "v1_scope",
                    "error_signature_v2": "v2_scope",
                }
            ],
            child_job_analyses=[
                {
                    "job_name": "child-a",
                    "build_number": 11,
                    "failures": [
                        {
                            "test_name": "t_shared",
                            "error_signature": "v1_scope",
                            "error_signature_v2": "v2_scope",
                        }
                    ],
                },
                {
                    "job_name": "child-b",
                    "build_number": 21,
                    "failures": [
                        {
                            "test_name": "t_shared",
                            "error_signature": "v1_scope",
                            "error_signature_v2": "v2_scope",
                        }
                    ],
                },
            ],
        ),
    )
    assert carried == 1
    rows = await _fetch_tc_rows(setup_test_db, "job-child-scope-dst")
    assert len(rows) == 1
    assert rows[0]["job_name"] == "child-a"
    assert rows[0]["child_build_number"] == 11
    assert rows[0]["classification"] == "INFRASTRUCTURE"
