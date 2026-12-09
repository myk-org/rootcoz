"""Unit tests for signature-matched, non-chaining override carry-forward (#693)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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


def _fail(
    test_name: str = "t1",
    v1: str = "v1_a",
    v2: str | None = "v2_a",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "test_name": test_name,
        "error_signature": v1,
        "error_signature_v2": v2,
        **extra,
    }


def _result_payload(
    failures: list[dict[str, Any]],
    *,
    job_name: str = _PARENT_JOB,
    child_job_analyses: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "job_name": job_name,
        "failures": failures,
        "child_job_analyses": child_job_analyses or [],
        **extra,
    }


async def _cf(job_id: str, failures: list[dict[str, Any]], **kw: Any) -> int:
    return await storage.carry_forward_user_overrides(
        job_id, _result_payload(failures, **kw)
    )


async def _override(
    job_id: str,
    test_name: str,
    classification: str = "PRODUCT BUG",
    *,
    parent_job_name: str = _PARENT_JOB,
    username: str = "alice",
    child_job_name: str = "",
    child_build_number: int = 0,
) -> list[str]:
    return await storage.override_classification(
        job_id=job_id,
        test_name=test_name,
        classification=classification,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        username=username,
        parent_job_name=parent_job_name,
    )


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
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO failure_history "
            "(job_id, job_name, build_number, test_name, error_message, "
            "error_signature, error_signature_v2, classification, pattern, "
            "child_job_name, child_build_number) "
            "VALUES (?, ?, ?, ?, 'AssertionError: boom', ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                job_name,
                build_number,
                test_name,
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
    test_name: str = "t1",
    *,
    classification: str = "PRODUCT BUG",
    username: str = "alice",
    parent_job_name: str = _PARENT_JOB,
    error_signature: str = "v1_a",
    error_signature_v2: str | None = "v2_a",
    child_job_name: str = "",
    child_build_number: int = 0,
    created_at: str | None = None,
) -> None:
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
    await _override(
        job_id,
        test_name,
        classification,
        parent_job_name=parent_job_name,
        username=username,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
    )
    if created_at is not None:
        async with aiosqlite.connect(db_path) as db:
            await db.execute(
                "UPDATE test_classifications SET created_at = ? WHERE job_id = ? AND test_name = ?",
                (created_at, job_id, test_name),
            )
            await db.commit()


async def _fetch_tc_rows(
    db_path: Path,
    job_id: str,
    *,
    columns: str = (
        "test_name, job_name, child_build_number, classification, pattern, "
        "created_by, is_carried_forward, error_signature, error_signature_v2"
    ),
) -> list[dict[str, Any]]:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {columns} FROM test_classifications WHERE job_id = ? ORDER BY id ASC",
            (job_id,),
        )
        return [dict(row) for row in await cursor.fetchall()]


@pytest.mark.parametrize(
    ("seed_sigs", "new_failures", "expected_carried", "expected_sigs"),
    [
        # Matching v1-only anchor carries forward onto dual-written failure.
        (("v1_a", None), [_fail("t1", "v1_a", "v2_a")], 1, ("v1_a", "v2_a")),
        # Matching v2 carries forward even when v1 anchor differs.
        (
            ("v1_old", "v2_shared"),
            [_fail("t1", "v1_new", "v2_shared")],
            1,
            ("v1_new", "v2_shared"),
        ),
        # Older v1-only override matching non-first member of a v2 group still carries forward.
        (
            ("v1_second", None),
            [
                _fail("t1", "v1_first", "v2_shared"),
                _fail("t1", "v1_second", "v2_shared"),
            ],
            1,
            ("v1_second", "v2_shared"),
        ),
        # Different signatures do not carry forward.
        (("v1_a", "v2_a"), [_fail("t1", "v1_b", "v2_b")], 0, None),
        # Missing signature on override fails closed.
        (("", None), [_fail("t1", "v1_a", "v2_a")], 0, None),
        # Missing signature on new failure fails closed.
        (("v1_a", "v2_a"), [_fail("t1", "", None)], 0, None),
    ],
    ids=[
        "match_v1_anchor",
        "match_v2_different_v1",
        "match_second_group_member_anchor",
        "mismatch_skipped",
        "missing_override_sig_fails_closed",
        "missing_new_sig_fails_closed",
    ],
)
async def test_signature_matching_and_fail_closed(
    setup_test_db: Path,
    seed_sigs: tuple[str, str | None],
    new_failures: list[dict[str, Any]],
    expected_carried: int,
    expected_sigs: tuple[str, str | None] | None,
) -> None:
    """Carry-forward matches v1/v2 signatures and fails closed on mismatch or missing signatures."""
    await _seed_direct_override(
        setup_test_db,
        "job-1",
        "t1",
        error_signature=seed_sigs[0],
        error_signature_v2=seed_sigs[1],
    )
    carried = await storage.carry_forward_user_overrides(
        "job-2", _result_payload(new_failures)
    )
    assert carried == expected_carried
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    if expected_carried == 0:
        assert rows == []
    else:
        assert len(rows) == 1
        assert rows[0]["classification"] == "PRODUCT BUG"
        assert rows[0]["created_by"] == "alice"
        assert rows[0]["is_carried_forward"] == 1
        assert (
            rows[0]["error_signature"],
            rows[0]["error_signature_v2"],
        ) == expected_sigs


async def test_non_chaining_and_direct_override_selection_precedence(
    setup_test_db: Path,
) -> None:
    """Carried-forward rows never chain; direct overrides select newest matching signature."""
    # 1. Newer carried-forward row is skipped in favor of older direct override.
    await _seed_direct_override(
        setup_test_db, "job-1", "t1", created_at="2025-01-01 00:00:01"
    )
    assert await _cf("job-2", [_fail("t1")]) == 1
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "UPDATE test_classifications SET classification = 'INFRASTRUCTURE', "
            "created_by = 'bob', created_at = '2025-01-01 00:00:02' WHERE job_id = 'job-2'"
        )
        await db.commit()

    assert await _cf("job-3", [_fail("t1")]) == 1
    assert await _fetch_tc_rows(
        setup_test_db, "job-3", columns="classification, created_by"
    ) == [{"classification": "PRODUCT BUG", "created_by": "alice"}]

    # 2. Removing the direct override proves carried-forward rows alone never chain.
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute("DELETE FROM test_classifications WHERE job_id = 'job-1'")
        await db.execute("DELETE FROM failure_history WHERE job_id = 'job-1'")
        await db.commit()
    assert await _cf("job-4-no-chain", [_fail("t1")]) == 0

    # 3. Older matching direct override wins over newer non-matching; newest matching wins overall.
    await _seed_direct_override(
        setup_test_db,
        "job-o1",
        "t_ord",
        classification="PRODUCT BUG",
        username="alice",
        error_signature="sig_A",
        error_signature_v2=None,
        created_at="2025-01-01 00:00:01",
    )
    await _seed_direct_override(
        setup_test_db,
        "job-o2",
        "t_ord",
        classification="INFRASTRUCTURE",
        username="bob",
        error_signature="sig_B",
        error_signature_v2=None,
        created_at="2025-01-01 00:00:02",
    )
    assert await _cf("job-ord-older", [_fail("t_ord", "sig_A", None)]) == 1
    assert await _fetch_tc_rows(
        setup_test_db, "job-ord-older", columns="classification, created_by"
    ) == [{"classification": "PRODUCT BUG", "created_by": "alice"}]

    await _seed_direct_override(
        setup_test_db,
        "job-o3",
        "t_ord",
        classification="CODE ISSUE",
        username="carol",
        error_signature="sig_A",
        error_signature_v2=None,
        created_at="2025-01-01 00:00:03",
    )
    assert await _cf("job-ord-newer", [_fail("t_ord", "sig_A", None)]) == 1
    assert await _fetch_tc_rows(
        setup_test_db, "job-ord-newer", columns="classification, created_by"
    ) == [{"classification": "CODE ISSUE", "created_by": "carol"}]


async def test_idempotency_existing_override_pattern_and_dedup(
    setup_test_db: Path,
) -> None:
    """Carry-forward is idempotent, preserves human overrides, ignores pattern-only rows, and dedups."""
    await _seed_direct_override(setup_test_db, "job-1", "t1")
    payload = _result_payload([_fail("t1"), _fail("t1")])

    # Duplicate entries in one payload insert once; repeat call is a no-op.
    assert await storage.carry_forward_user_overrides("job-dedup", payload) == 1
    assert await storage.carry_forward_user_overrides("job-dedup", payload) == 0
    assert len(await _fetch_tc_rows(setup_test_db, "job-dedup")) == 1

    # Existing visible human primary override on job_id is preserved.
    await _seed_direct_override(
        setup_test_db,
        "job-human",
        "t1",
        classification="INFRASTRUCTURE",
        username="bob",
    )
    assert (
        await storage.carry_forward_user_overrides(
            "job-human", _result_payload([_fail("t1")])
        )
        == 0
    )
    human_rows = await _fetch_tc_rows(setup_test_db, "job-human")
    assert len(human_rows) == 1
    assert human_rows[0]["classification"] == "INFRASTRUCTURE"
    assert human_rows[0]["is_carried_forward"] == 0

    # Visible pattern-only row (classification='') does not suppress root-cause carry-forward.
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "INSERT INTO test_classifications "
            "(test_name, job_name, parent_job_name, job_id, classification, "
            "pattern, reason, created_by, visible, child_build_number) "
            "VALUES ('t1', '', ?, 'job-pat', '', 'FLAKY', 'User pattern', 'bob', 1, 0)",
            (_PARENT_JOB,),
        )
        await db.commit()
    assert (
        await storage.carry_forward_user_overrides(
            "job-pat", _result_payload([_fail("t1")])
        )
        == 1
    )
    pat_rows = await _fetch_tc_rows(setup_test_db, "job-pat")
    assert len(pat_rows) == 2
    assert any(
        r["classification"] == "INFRASTRUCTURE" and r["is_carried_forward"] == 1
        for r in pat_rows
    )


async def test_ambiguous_multi_signature_fails_closed(setup_test_db: Path) -> None:
    """Conflicting signatures for one test fail closed on both carry-forward and direct override."""
    await _seed_direct_override(
        setup_test_db,
        "job-1a",
        "t1",
        classification="PRODUCT BUG",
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
    assert (
        await storage.carry_forward_user_overrides(
            "job-ambig",
            _result_payload(
                [_fail("t1", "sig_A", "v2_A"), _fail("t1", "sig_B", "v2_B")]
            ),
        )
        == 0
    )
    assert await _fetch_tc_rows(setup_test_db, "job-ambig", columns="id") == []

    # Submitted job with conflicting duplicate test_name entries fails closed on override too.
    await storage.save_result(
        "job-sub-dup",
        "",
        "completed",
        _result_payload(
            [
                _fail("t_dup", "v1_first", "v2_first"),
                _fail("t_dup", "v1_second", "v2_second"),
                _fail("t_sib_first", "v1_sib", "v2_first"),
            ],
            analysis_state="submitted",
        ),
    )
    assert await storage.override_classification(
        job_id="job-sub-dup",
        test_name="t_dup",
        classification="PRODUCT BUG",
        username="alice",
        parent_job_name=_PARENT_JOB,
    ) == ["t_dup"]
    dup_rows = await _fetch_tc_rows(setup_test_db, "job-sub-dup")
    assert len(dup_rows) == 1
    assert (
        dup_rows[0]["error_signature"] == ""
        and dup_rows[0]["error_signature_v2"] is None
    )

    # Never carries forward before or after in-place failure_history population.
    assert (
        await storage.carry_forward_user_overrides(
            "job-sub-dup-next",
            _result_payload([_fail("t_dup", "v1_first", "v2_first")]),
        )
        == 0
    )
    await storage.populate_failure_history(
        "job-sub-dup",
        _result_payload(
            [
                _fail(
                    "t_dup",
                    "v1_first",
                    "v2_first",
                    error_message="first",
                    analysis={"classification": "CODE ISSUE", "pattern": "NEW"},
                ),
                _fail(
                    "t_dup",
                    "v1_second",
                    "v2_second",
                    error_message="second",
                    analysis={"classification": "PRODUCT BUG", "pattern": "NEW"},
                ),
            ],
            build_number=1,
        ),
    )
    for idx, (s1, s2) in enumerate(
        [("v1_first", "v2_first"), ("v1_second", "v2_second")]
    ):
        assert (
            await storage.carry_forward_user_overrides(
                f"job-sub-dup-after-{idx}", _result_payload([_fail("t_dup", s1, s2)])
            )
            == 0
        )


async def test_atomic_guard_preserves_concurrent_human_override(
    setup_test_db: Path,
) -> None:
    """A human override committed after the initial snapshot is never shadowed."""
    await _seed_direct_override(setup_test_db, "job-1", "t1")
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
            "job-2", _result_payload([_fail("t1")])
        )

    assert injected is True and carried == 0
    rows = await _fetch_tc_rows(setup_test_db, "job-2")
    assert len(rows) == 1
    assert rows[0]["classification"] == "INFRASTRUCTURE"
    assert rows[0]["created_by"] == "bob"
    assert rows[0]["is_carried_forward"] == 0


async def test_child_job_scope_isolation_and_nested_children(
    setup_test_db: Path,
) -> None:
    """Overrides stay isolated to their child_job_name and work on nested failed_children."""
    await storage.save_result(
        "job-scope-src",
        "",
        "completed",
        _result_payload(
            [],
            analysis_state="submitted",
            child_job_analyses=[
                {
                    "job_name": "child-a",
                    "build_number": 10,
                    "failures": [_fail("t_shared", "v1_scope", "v2_scope")],
                }
            ],
        ),
    )
    await storage.override_classification(
        job_id="job-scope-src",
        test_name="t_shared",
        classification="INFRASTRUCTURE",
        child_job_name="child-a",
        child_build_number=10,
        username="alice",
        parent_job_name=_PARENT_JOB,
    )

    # Only child-a receives the override — never child-b or top-level.
    carried = await storage.carry_forward_user_overrides(
        "job-scope-dst",
        _result_payload(
            [_fail("t_shared", "v1_scope", "v2_scope")],
            child_job_analyses=[
                {
                    "job_name": "child-a",
                    "build_number": 11,
                    "failures": [_fail("t_shared", "v1_scope", "v2_scope")],
                },
                {
                    "job_name": "child-b",
                    "build_number": 21,
                    "failures": [_fail("t_shared", "v1_scope", "v2_scope")],
                },
            ],
        ),
    )
    assert carried == 1
    rows = await _fetch_tc_rows(setup_test_db, "job-scope-dst")
    assert len(rows) == 1
    assert (
        rows[0]["job_name"],
        rows[0]["child_build_number"],
        rows[0]["classification"],
    ) == (
        "child-a",
        11,
        "INFRASTRUCTURE",
    )

    # Nested failed_children (grandchild-job) carry forward on match and skip on mismatch.
    await _seed_direct_override(
        setup_test_db,
        "job-nested-src",
        "t_nested",
        classification="CODE ISSUE",
        error_signature="v1_nested",
        error_signature_v2="v2_nested",
        child_job_name="grandchild-job",
        child_build_number=42,
    )

    def _nested_payload(s1: str, s2: str) -> dict[str, Any]:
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
                            "failures": [_fail("t_nested", s1, s2)],
                        }
                    ],
                }
            ],
        )

    assert (
        await storage.carry_forward_user_overrides(
            "job-nested-match", _nested_payload("v1_nested", "v2_nested")
        )
        == 1
    )
    nrows = await _fetch_tc_rows(setup_test_db, "job-nested-match")
    assert len(nrows) == 1
    assert (
        nrows[0]["job_name"],
        nrows[0]["child_build_number"],
        nrows[0]["is_carried_forward"],
    ) == (
        "grandchild-job",
        43,
        1,
    )
    assert (
        await storage.carry_forward_user_overrides(
            "job-nested-mismatch", _nested_payload("v1_other", "v2_other")
        )
        == 0
    )


async def test_override_per_test_signatures_wildcard_and_v2_group_boundaries(
    setup_test_db: Path,
) -> None:
    """Direct overrides keep per-test signatures, real (test, build) wildcard pairs, and v2 boundaries."""
    # 1. Classification & pattern overrides persist per-test signatures & is_carried_forward=0.
    await _add_failure_history(
        setup_test_db,
        "job-grp",
        "t1",
        error_signature="v1_1",
        error_signature_v2="v2_shared",
    )
    await _add_failure_history(
        setup_test_db,
        "job-grp",
        "t2",
        error_signature="v1_2",
        error_signature_v2="v2_shared",
    )

    assert set(
        await storage.override_classification(
            job_id="job-grp",
            test_name="t1",
            classification="PRODUCT BUG",
            username="alice",
            parent_job_name=_PARENT_JOB,
        )
    ) == {"t1", "t2"}
    assert set(
        await storage.override_pattern(
            job_id="job-grp",
            test_name="t1",
            pattern="FLAKY",
            username="alice",
            parent_job_name=_PARENT_JOB,
        )
    ) == {"t1", "t2"}

    grp_rows = await _fetch_tc_rows(setup_test_db, "job-grp")
    for col, val in (("classification", "PRODUCT BUG"), ("pattern", "FLAKY")):
        by_test = {r["test_name"]: r for r in grp_rows if r[col] == val}
        assert set(by_test) == {"t1", "t2"}
        assert (
            by_test["t1"]["error_signature"] == "v1_1"
            and by_test["t1"]["is_carried_forward"] == 0
        )
        assert (
            by_test["t2"]["error_signature"] == "v1_2"
            and by_test["t2"]["error_signature_v2"] == "v2_shared"
        )

    # 2. Wildcard child override inserts only real (test, build) pairs with no v1 anchor leakage.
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
    assert set(
        await storage.override_classification(
            job_id="job-wild",
            test_name="t1",
            classification="PRODUCT BUG",
            child_job_name="child-a",
            child_build_number=0,
            username="alice",
            parent_job_name="pipe",
        )
    ) == {"t1", "t2"}
    wild_rows = {
        (r["test_name"], r["child_build_number"]): r
        for r in await _fetch_tc_rows(setup_test_db, "job-wild")
    }
    assert set(wild_rows) == {("t1", 10), ("t2", 20)}
    assert wild_rows[("t1", 10)]["error_signature"] == "v1_t1"
    assert wild_rows[("t2", 20)]["error_signature"] == "v1_t2"
    assert (
        await storage.carry_forward_user_overrides(
            "job-wild-next",
            _result_payload(
                [],
                job_name="pipe",
                child_job_analyses=[
                    {
                        "job_name": "child-a",
                        "build_number": 21,
                        "failures": [_fail("t2", "v1_t1", None)],
                    }
                ],
            ),
        )
        == 0
    )

    # 3. Shared v1 anchor with distinct v2 hashes stay separate groups.
    await storage.save_result(
        "job-v1-overlap",
        "",
        "completed",
        _result_payload(
            [_fail("t_a", "v1_shared", "v2_a"), _fail("t_b", "v1_shared", "v2_b")],
            analysis_state="submitted",
        ),
    )
    assert await storage.override_classification(
        job_id="job-v1-overlap",
        test_name="t_a",
        classification="PRODUCT BUG",
        username="alice",
        parent_job_name=_PARENT_JOB,
    ) == ["t_a"]
    assert [
        r["test_name"] for r in await _fetch_tc_rows(setup_test_db, "job-v1-overlap")
    ] == ["t_a"]


async def test_legacy_unbackfilled_fallback_and_startup_migration(
    temp_db_path: Path,
) -> None:
    """Unbackfilled rows fall back read-only; startup migration idempotently backfills provenance/sigs."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()

        # Read-only fallback on unbackfilled row.
        await _add_failure_history(
            temp_db_path,
            "job-ro",
            "t_ro",
            error_signature="v1_ro",
            error_signature_v2=None,
        )
        async with aiosqlite.connect(temp_db_path) as db:
            await db.execute(
                "INSERT INTO test_classifications "
                "(test_name, job_name, parent_job_name, job_id, classification, "
                "reason, created_by, visible, child_build_number) "
                "VALUES ('t_ro', '', ?, 'job-ro', 'PRODUCT BUG', 'User override', 'alice', 1, 0)",
                (_PARENT_JOB,),
            )
            await db.commit()
        assert (
            await storage.carry_forward_user_overrides(
                "job-ro-hit", _result_payload([_fail("t_ro", "v1_ro", None)])
            )
            == 1
        )
        assert (
            await storage.carry_forward_user_overrides(
                "job-ro-miss", _result_payload([_fail("t_ro", "v1_other", None)])
            )
            == 0
        )
        ro_rows = await _fetch_tc_rows(temp_db_path, "job-ro")
        assert (
            ro_rows[0]["error_signature"] == ""
            and ro_rows[0]["error_signature_v2"] is None
        )

        # Rewind test_classifications to pre-#693 schema and verify idempotent backfill.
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
                "DELETE FROM _migrations_applied WHERE key = 'backfill_tc_signatures_and_provenance_v1'"
            )
            await db.commit()

        for jid, tname, s1, s2 in [
            ("job-direct", "t_direct", "v1_direct", "v2_direct"),
            ("job-cf-named", "t_cf_named", "v1_cf_named", "v2_cf_named"),
            ("job-cf-anon", "t_cf_anon", "v1_cf_anon", "v2_cf_anon"),
        ]:
            await _add_failure_history(
                temp_db_path, jid, tname, error_signature=s1, error_signature_v2=s2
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

        await storage.init_db()
        await storage.init_db()

        for jid, expected_cf, s1, s2 in [
            ("job-direct", 0, "v1_direct", "v2_direct"),
            ("job-cf-named", 1, "v1_cf_named", "v2_cf_named"),
            ("job-cf-anon", 1, "v1_cf_anon", "v2_cf_anon"),
        ]:
            rows = await _fetch_tc_rows(temp_db_path, jid)
            assert len(rows) == 1
            assert (
                rows[0]["is_carried_forward"],
                rows[0]["error_signature"],
                rows[0]["error_signature_v2"],
            ) == (
                expected_cf,
                s1,
                s2,
            )

        # Migrated carried-forward rows must not chain; direct overrides still carry forward.
        assert (
            await storage.carry_forward_user_overrides(
                "job-n1",
                _result_payload([_fail("t_cf_named", "v1_cf_named", "v2_cf_named")]),
            )
            == 0
        )
        assert (
            await storage.carry_forward_user_overrides(
                "job-n2",
                _result_payload([_fail("t_cf_anon", "v1_cf_anon", "v2_cf_anon")]),
            )
            == 0
        )
        assert (
            await storage.carry_forward_user_overrides(
                "job-n3", _result_payload([_fail("t_direct", "v1_direct", "v2_direct")])
            )
            == 1
        )


async def test_submitted_job_overrides_zstd_siblings_child_scopes_and_corrupt_json(
    setup_test_db: Path,
) -> None:
    """Submitted overrides resolve zstd payloads, group siblings, handle child scopes, and survive corrupt JSON."""
    padding = "E" * 2048

    # 1. Submitted zstd payload: parent_job_name fallback + v2 sibling grouping + carry-forward.
    await storage.save_result(
        "job-sub-zstd",
        "",
        "completed",
        _result_payload(
            [
                "not-a-dict",
                {"test_name": ""},
                _fail(
                    "t_sib_1",
                    "v1_sib_1",
                    "v2_shared",
                    error_message=padding,
                    analysis={"classification": "", "pattern": ""},
                ),
                _fail(
                    "t_sib_2",
                    "v1_sib_2",
                    "v2_shared",
                    error_message=padding,
                    analysis={"classification": "", "pattern": ""},
                ),
                _fail("t_other", "v1_other", "v2_other", error_message="different"),
            ],
            analysis_state="submitted",
        ),
    )
    async with aiosqlite.connect(setup_test_db) as db:
        raw = (
            await (
                await db.execute(
                    "SELECT result_json FROM results WHERE job_id = 'job-sub-zstd'"
                )
            ).fetchone()
        )[0]
    assert isinstance(raw, bytes)

    # get_parent_job_name_for_test prefers results.job_name without decompressing, else decodes zstd.
    with patch.object(
        storage, "parse_result_json_lenient", wraps=storage.parse_result_json_lenient
    ) as spy:
        assert (
            await storage.get_parent_job_name_for_test("t_sib_1", job_id="job-sub-zstd")
            == _PARENT_JOB
        )
    assert spy.call_count == 0
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "UPDATE results SET job_name = '' WHERE job_id = 'job-sub-zstd'"
        )
        await db.commit()
    assert (
        await storage.get_parent_job_name_for_test("t_sib_1", job_id="job-sub-zstd")
        == _PARENT_JOB
    )

    group = await _override("job-sub-zstd", "t_sib_1", parent_job_name="")
    assert group == ["t_sib_1", "t_sib_2"]
    sub_rows = {
        r["test_name"]: r
        for r in await _fetch_tc_rows(
            setup_test_db,
            "job-sub-zstd",
            columns="test_name, parent_job_name, original_classification, error_signature, error_signature_v2, is_carried_forward",
        )
    }
    assert sub_rows["t_sib_1"]["parent_job_name"] == _PARENT_JOB
    assert sub_rows["t_sib_1"]["original_classification"] == ""
    assert sub_rows["t_sib_2"]["error_signature"] == "v1_sib_2"
    assert (
        await _cf(
            "job-sub-next",
            [
                _fail("t_sib_1", "v1_n1", "v2_shared"),
                _fail("t_sib_2", "v1_n2", "v2_shared"),
                _fail("t_other", "v1_other", "v2_other"),
            ],
        )
        == 2
    )

    # 2. Submitted child-job exact & wildcard (signed + unsigned) overrides.
    await storage.save_result(
        "job-sub-ch",
        "",
        "completed",
        _result_payload(
            [_fail("t_c", "v1_top", "v2_top")],
            analysis_state="submitted",
            child_job_analyses=[
                {
                    "job_name": "child-s",
                    "build_number": 10,
                    "failures": [
                        _fail("t_c", "v1_c10", "v2_cs"),
                        _fail("t_s", "v1_s10", "v2_cs"),
                    ],
                },
                {
                    "job_name": "child-s",
                    "build_number": 11,
                    "failures": [_fail("t_c", "v1_c11", "v2_cs")],
                },
                {
                    "job_name": "child-u",
                    "build_number": 20,
                    "failures": [{"test_name": "t_u"}],
                },
                {
                    "job_name": "child-u",
                    "build_number": 21,
                    "failures": [{"test_name": "t_u"}],
                },
            ],
        ),
    )
    assert await _override(
        "job-sub-ch",
        "t_c",
        "INFRASTRUCTURE",
        child_job_name="child-s",
        child_build_number=10,
    ) == ["t_c", "t_s"]
    assert [
        (r["test_name"], r["child_build_number"])
        for r in await _fetch_tc_rows(setup_test_db, "job-sub-ch")
    ] == [
        ("t_c", 10),
        ("t_s", 10),
    ]
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute("DELETE FROM test_classifications WHERE job_id = 'job-sub-ch'")
        await db.commit()
    assert await _override(
        "job-sub-ch",
        "t_c",
        "PRODUCT BUG",
        child_job_name="child-s",
        child_build_number=0,
    ) == ["t_c", "t_s"]
    assert [
        (r["test_name"], r["child_build_number"])
        for r in await _fetch_tc_rows(setup_test_db, "job-sub-ch")
    ] == [
        ("t_c", 10),
        ("t_c", 11),
        ("t_s", 10),
    ]
    assert await _override(
        "job-sub-ch",
        "t_u",
        "CODE ISSUE",
        child_job_name="child-u",
        child_build_number=0,
        username="bob",
    ) == ["t_u"]
    u_rows = [
        r
        for r in await _fetch_tc_rows(setup_test_db, "job-sub-ch")
        if r["job_name"] == "child-u"
    ]
    assert [(r["test_name"], r["child_build_number"]) for r in u_rows] == [
        ("t_u", 20),
        ("t_u", 21),
    ]

    # 3. Corrupt zstd result_json degrades gracefully without raising.
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "INSERT INTO results (job_id, build_url, status, job_name, result_json) "
            "VALUES ('job-corrupt', '', 'completed', '', ?)",
            (b"\x28\xb5\x2f\xfdnot-valid-zstd",),
        )
        await db.commit()
    assert await storage.get_parent_job_name_for_test("t1", job_id="job-corrupt") == ""
    assert await _override("job-corrupt", "t1", "CODE ISSUE", parent_job_name="") == [
        "t1"
    ]
    assert await _override(
        "job-corrupt",
        "t1",
        "CODE ISSUE",
        child_job_name="child-x",
        child_build_number=0,
        parent_job_name="",
    ) == ["t1"]
    assert len(await _fetch_tc_rows(setup_test_db, "job-corrupt")) == 1


async def test_submitted_overrides_and_carry_forward_keep_original_empty_and_reports_unskewed(
    setup_test_db: Path,
) -> None:
    """Submitted overrides & carried-forward rows keep original_* empty and leave AI-accuracy reports unskewed."""
    # Baseline analyzed job: 2 human-reviewed failures, 1 overridden -> 50% accuracy, total=1.
    await storage.save_result(
        "job-base",
        "",
        "completed",
        _result_payload(
            [_fail("t1", "v1_a", "v2_a"), _fail("t2", "v1_b", "v2_b")],
            analysis_state="analyzed",
        ),
    )
    await _seed_direct_override(
        setup_test_db,
        "job-base",
        "t1",
        error_signature="v1_a",
        error_signature_v2="v2_a",
    )
    await _add_failure_history(
        setup_test_db,
        "job-base",
        "t2",
        error_signature="v1_b",
        error_signature_v2="v2_b",
    )
    await storage.set_reviewed("job-base", "t1", True, username="alice")
    await storage.set_reviewed("job-base", "t2", True, username="alice")

    baseline = await storage.get_report_classification_overrides()
    assert (
        baseline["total"],
        baseline["human_reviewed"],
        baseline["human_ai_accuracy_pct"],
    ) == (1, 2, 50.0)

    report_keys = (
        "total",
        "human_reviewed",
        "auto_reviewed",
        "human_ai_accuracy_pct",
        "reviewed_groups",
        "overridden_groups",
        "group_accuracy_pct",
        "details",
    )

    # 1. Carried-forward row on a submitted run leaves reports unchanged even after human review.
    sub_cf = _result_payload([_fail("t1", "v1_a", "v2_a")], analysis_state="submitted")
    await storage.save_result("job-sub-cf", "", "completed", sub_cf)
    assert await storage.carry_forward_user_overrides("job-sub-cf", sub_cf) == 1
    await storage.set_reviewed("job-sub-cf", "t1", True, username="alice")
    after_cf = await storage.get_report_classification_overrides()
    assert {k: after_cf[k] for k in report_keys} == {
        k: baseline[k] for k in report_keys
    }

    # 2. Repeat classification & pattern overrides on a submitted job keep original_* empty
    #    both before and after subsequent in-place analysis populates failure_history.
    await storage.save_result(
        "job-sub-rep",
        "",
        "completed",
        _result_payload(
            [
                _fail(
                    "t_sub",
                    "v1_sub",
                    "v2_sub",
                    analysis={"classification": "", "pattern": ""},
                )
            ],
            analysis_state="submitted",
        ),
    )
    for cls in ("PRODUCT BUG", "CODE ISSUE"):
        await storage.override_classification(
            job_id="job-sub-rep",
            test_name="t_sub",
            classification=cls,
            username="alice",
            parent_job_name=_PARENT_JOB,
        )
        await storage.patch_result_json(
            "job-sub-rep",
            lambda rd, c=cls: rd["failures"][0]["analysis"].update(
                {"classification": c}
            ),
        )
    for pat in ("FLAKY", "REGRESSION"):
        await storage.override_pattern(
            job_id="job-sub-rep",
            test_name="t_sub",
            pattern=pat,
            username="alice",
            parent_job_name=_PARENT_JOB,
        )
        await storage.patch_result_json(
            "job-sub-rep",
            lambda rd, p=pat: rd["failures"][0]["analysis"].update({"pattern": p}),
        )

    rep_rows = await _fetch_tc_rows(
        setup_test_db,
        "job-sub-rep",
        columns="original_classification, original_pattern, error_signature, error_signature_v2",
    )
    assert len(rep_rows) == 4
    assert all(
        r["original_classification"] == ""
        and r["original_pattern"] == ""
        and r["error_signature"] == "v1_sub"
        and r["error_signature_v2"] == "v2_sub"
        for r in rep_rows
    )

    await storage.set_reviewed("job-sub-rep", "t_sub", True, username="alice")
    after_sub = await storage.get_report_classification_overrides()
    assert {k: after_sub[k] for k in report_keys} == {
        k: baseline[k] for k in report_keys
    }

    await _add_failure_history(
        setup_test_db,
        "job-sub-rep",
        "t_sub",
        error_signature="v1_sub",
        error_signature_v2="v2_sub",
        classification="CODE ISSUE",
        pattern="REGRESSION",
    )
    after_analyze = await storage.get_report_classification_overrides()
    assert after_analyze["total"] == baseline["total"]
    assert after_analyze["overridden_groups"] == baseline["overridden_groups"]
    assert after_analyze["human_ai_accuracy_pct"] == baseline["human_ai_accuracy_pct"]
