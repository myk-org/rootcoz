"""Tests for optional results retention, default off (#455)."""

import asyncio
import contextlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from rootcoz import main, storage
from rootcoz.temp_paths import CleanupOutcome
from tests.conftest import make_app_client

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret  # gitleaks:allow
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN_KEY}"}


@pytest.fixture
def db(temp_db_path: Path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield temp_db_path


@pytest.fixture
def client(temp_db_path: Path):
    yield from make_app_client(temp_db_path)


def _settings(retention_days: int = 0, max_rows: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        results_retention_days=retention_days, results_max_rows=max_rows
    )


def _ts(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _seed_job(
    db_path: Path,
    job_id: str,
    *,
    days_ago: float | None = 1.0,
    status: str = "completed",
    analysis_state: str = "analyzed",
    request_params: dict[str, Any] | None = None,
    activity_days_ago: float | None = None,
) -> None:
    created = _ts(days_ago) if days_ago is not None else None
    started = (
        _ts(activity_days_ago if activity_days_ago is not None else days_ago)
        if created is not None
        else None
    )
    payload: dict[str, Any] = {"job_id": job_id, "summary": "s", "failures": []}
    if request_params is not None:
        payload["request_params"] = request_params
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO results (job_id, build_url, status, result_json,"
            " created_at, analysis_started_at, analysis_state)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                f"https://ci.example.com/job/{job_id}/1/",
                status,
                json.dumps(payload),
                created,
                started,
                analysis_state,
            ),
        )


def _seed_children(db_path: Path, job_id: str) -> None:
    """One row in every job-scoped table, so an empty table cannot pass a test."""
    with sqlite3.connect(db_path) as conn:
        comment = conn.execute(
            "INSERT INTO comments (job_id, test_name, comment, username) VALUES (?, ?, ?, ?)",
            (job_id, "t1", "hello", "alice"),
        )
        statements = [
            (
                "INSERT INTO mention_reads (username, comment_id) VALUES (?, ?)",
                ("bob", comment.lastrowid),
            ),
            (
                "INSERT INTO failure_reviews (job_id, test_name, reviewed, username) VALUES (?, ?, ?, ?)",
                (job_id, "t1", 1, "alice"),
            ),
            (
                "INSERT INTO failure_history (job_id, job_name, build_number, test_name, error_message, error_signature) VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, job_id, 1, "t1", "boom", "sig-t1"),
            ),
            (
                "INSERT INTO test_classifications (test_name, classification, created_by, job_id, error_signature) VALUES (?, ?, ?, ?, ?)",
                ("t1", "PRODUCT BUG", "alice", job_id, "sig-t1"),
            ),
            (
                "INSERT INTO ai_token_usage (id, job_id, ai_provider, ai_model) VALUES (?, ?, ?, ?)",
                (f"usage-{job_id}", job_id, "p", "m"),
            ),
            (
                "INSERT INTO chat_messages (job_id, role, content, username) VALUES (?, ?, ?, ?)",
                (job_id, "user", "hi", "alice"),
            ),
            (
                "INSERT INTO test_entries (job_id, test_name, status) VALUES (?, ?, ?)",
                (job_id, "t1", "failed"),
            ),
            (
                "INSERT INTO result_child_jobs (job_id, child_job_name) VALUES (?, ?)",
                (job_id, "child-job"),
            ),
            (
                "INSERT INTO result_metadata (job_id, team, tier, version, labels) VALUES (?, ?, ?, ?, ?)",
                (job_id, "cnv", "t1", "8.3.4", '["repo-ga"]'),
            ),
            (
                "INSERT INTO result_metadata_labels (job_id, label) VALUES (?, ?)",
                (job_id, "repo-ga"),
            ),
            (
                "INSERT INTO tracked_in_links (job_id, test_name, url) VALUES (?, ?, ?)",
                (job_id, "t1", "https://tracker.example.com/1"),
            ),
            (
                "INSERT INTO custom_action_links (job_id, action_id, action_label, scope, label, url, created_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    "notify",
                    "Notify",
                    "job",
                    "Ticket #1",
                    "https://actions.example.com/1",
                    "alice",
                ),
            ),
            (
                "INSERT INTO issue_attachments (id, submission_id, job_id, owner_id, media_type, display_name, size_bytes, tracker, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"att-{job_id}",
                    f"sub-{job_id}",
                    job_id,
                    1,
                    "text/plain",
                    "evidence.log",
                    12,
                    "github",
                    "stored",
                ),
            ),
        ]
        for sql, params in statements:
            conn.execute(sql, params)


def _count_scoped(db_path: Path, table: str, predicate: str, job_id: str) -> int:
    with sqlite3.connect(db_path) as conn:
        return int(
            conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {predicate.format(jobs='?')}",
                (job_id,),
            ).fetchone()[0]
        )


def _count_table(db_path: Path, table: str, job_id: str) -> int:
    with sqlite3.connect(db_path) as conn:
        return int(
            conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
        )


def _retention_rows(db: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT action, actor, outcome, target_type, details"
            " FROM audit_events WHERE action = 'storage.results_retention' ORDER BY id"
        ).fetchall()
    return [
        {
            "action": r["action"],
            "actor": r["actor"],
            "outcome": r["outcome"],
            "target_type": r["target_type"],
            "details": json.loads(r["details"] or "{}"),
        }
        for r in rows
    ]


def _role_headers(db_path: Path, role: str) -> dict[str, str]:
    raw_key = storage.generate_api_key()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users (username, api_key_hash, role) VALUES (?, ?, ?)",
            (role, storage.hash_api_key(raw_key), role),
        )
    return {"Authorization": f"Bearer {raw_key}"}


# --- disabled, whole-job unit, and inheritance ------------------------------


async def test_disabled_deletes_nothing(db: Path) -> None:
    _seed_job(db, "old", days_ago=400)
    _seed_children(db, "old")
    with patch.object(main, "get_settings", return_value=_settings()):
        assert await main.prune_results_periodically() == 0
    assert _count_table(db, "results", "old") == 1
    assert _count_table(db, "test_entries", "old") == 1


async def test_deletes_whole_old_job_and_preserves_young_audit_metadata(
    db: Path,
) -> None:
    _seed_job(db, "old", days_ago=400)
    _seed_children(db, "old")
    _seed_job(db, "young", days_ago=29)
    _seed_children(db, "young")
    await storage.insert_audit_event(
        action="analysis.submit", actor="alice", target_type="job", target_id="old"
    )
    await storage.set_job_metadata("OLD-JOB", team="cnv", labels=["ci", "smoke"])

    for table, predicate in storage._JOB_SCOPED_DELETES:
        assert _count_scoped(db, table, predicate, "old") > 0, table

    result = await storage.prune_results(retention_days=30)
    assert result["deleted"] == 1 and result["deleted_ids"] == ["old"]
    for table, predicate in storage._JOB_SCOPED_DELETES:
        assert _count_scoped(db, table, predicate, "old") == 0, table
    assert _count_table(db, "results", "old") == 0

    events = (await storage.list_audit_events(action="analysis.submit"))["events"]
    assert [e["target_id"] for e in events] == ["old"]
    metadata = await storage.get_job_metadata("OLD-JOB")
    assert metadata is not None and metadata["labels"] == ["ci", "smoke"]
    assert _count_table(db, "results", "young") == 1
    assert _count_table(db, "test_entries", "young") == 1


async def test_pruned_override_is_not_inherited(db: Path) -> None:
    _seed_job(db, "old", days_ago=400)
    _seed_children(db, "old")
    payload = {
        "job_name": "",
        "failures": [{"test_name": "t1", "error_signature": "sig-t1"}],
        "child_job_analyses": [],
    }

    assert await storage.carry_forward_user_overrides("new", dict(payload)) == 1
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM test_classifications WHERE job_id = 'new'")
    await storage.prune_results(retention_days=30)
    assert await storage.carry_forward_user_overrides("newer", dict(payload)) == 0


# --- age/cap policies, protected statuses, and UTC cutoff -------------------


@pytest.mark.parametrize(
    ("seeds", "retention_days", "max_rows", "expected_deleted", "expected_kept"),
    [
        pytest.param(
            [(f"old-{i}", d) for i, d in enumerate((45, 44, 43, 42, 41))]
            + [("young", 1)],
            30,
            2,
            [f"old-{i}" for i in range(5)],
            ["young"],
            id="both-limits-ored",
        ),
        pytest.param(
            [("aged", 40), ("young", 1)], 30, 0, ["aged"], ["young"], id="age-only"
        ),
        pytest.param(
            [("ancient-newest", 400), ("older", 500), ("oldest", 600)],
            0,
            2,
            ["oldest"],
            ["ancient-newest", "older"],
            id="cap-only",
        ),
        pytest.param(
            [(f"job-{i}", d) for i, d in enumerate((4, 3, 2, 1))],
            0,
            2,
            ["job-0", "job-1"],
            ["job-2", "job-3"],
            id="cap-keeps-newest",
        ),
    ],
)
async def test_retention_limit_modes(
    db: Path,
    seeds: list[tuple[str, float]],
    retention_days: int,
    max_rows: int,
    expected_deleted: list[str],
    expected_kept: list[str],
) -> None:
    for job_id, days in seeds:
        _seed_job(db, job_id, days_ago=days)

    preview = await storage.preview_results_retention(retention_days, max_rows)
    result = await storage.prune_results(retention_days, max_rows)

    assert sorted(result["deleted_ids"]) == sorted(expected_deleted)
    assert preview["jobs"] == preview["rows"]["results"] == len(expected_deleted)
    for job_id in expected_kept:
        assert _count_table(db, "results", job_id) == 1


@pytest.mark.parametrize(
    "scenario",
    [
        "undated_null_created",
        "undated_both_null",
        "in_progress",
        "submitted_and_in_progress_cap",
        "late_analysis",
    ],
)
async def test_protected_jobs_never_deleted_or_hold_cap_slots(
    db: Path, scenario: str
) -> None:
    """In-progress, submitted, undated, and late-analyzed jobs survive both age and cap."""
    if scenario == "undated_null_created":
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO results (job_id, status, result_json, created_at, analysis_started_at, analysis_state)"
                " VALUES ('undated', 'completed', '{}', NULL, ?, 'analyzed')",
                (_ts(0),),
            )
        _seed_job(db, "dated", days_ago=1)
        assert (await storage.prune_results(retention_days=0, max_rows=1))[
            "deleted"
        ] == 0
        assert (
            _count_table(db, "results", "dated") == 1
            and _count_table(db, "results", "undated") == 1
        )
    elif scenario == "undated_both_null":
        _seed_job(db, "undated", days_ago=None)
        _seed_job(db, "dated", days_ago=0.5)
        assert (await storage.prune_results(retention_days=1))["deleted"] == 0
        assert (await storage.prune_results(retention_days=0, max_rows=1))[
            "deleted"
        ] == 0
        assert _count_table(db, "results", "undated") == 1
    elif scenario == "in_progress":
        _seed_job(db, "running", days_ago=400, status="running")
        _seed_job(db, "completed-newer", days_ago=1)
        assert (await storage.prune_results(retention_days=1))["deleted"] == 0
        assert (await storage.prune_results(retention_days=0, max_rows=1))[
            "deleted"
        ] == 0
        assert (
            _count_table(db, "results", "running") == 1
            and _count_table(db, "results", "completed-newer") == 1
        )
    elif scenario == "submitted_and_in_progress_cap":
        _seed_job(
            db, "sub-1", days_ago=400, status="completed", analysis_state="submitted"
        )
        _seed_job(
            db, "sub-2", days_ago=10, status="completed", analysis_state="submitted"
        )
        _seed_job(db, "run-1", days_ago=9, status="running")
        _seed_job(db, "run-2", days_ago=9, status="pending")
        _seed_job(db, "analysed", days_ago=8)
        _seed_children(db, "analysed")
        assert (await storage.prune_results(retention_days=100))["deleted"] == 0
        assert (await storage.prune_results(retention_days=0, max_rows=1))[
            "deleted"
        ] == 0
        assert (
            _count_table(db, "results", "sub-1") == 1
            and _count_table(db, "results", "analysed") == 1
        )
        assert _count_table(db, "test_entries", "analysed") == 1
    else:
        _seed_job(
            db, "late", days_ago=400, status="completed", analysis_state="submitted"
        )
        assert await storage.claim_submitted_job_for_analyze("late") is not None
        await storage.update_status("late", "completed", {"job_id": "late"})
        assert (await storage.prune_results(retention_days=30))["deleted"] == 0
        assert (await storage.prune_results(retention_days=0, max_rows=1))[
            "deleted"
        ] == 0
        assert _count_table(db, "results", "late") == 1


async def test_cutoff_sql_binding_and_utc_space_format(db: Path, monkeypatch) -> None:
    sql, params = storage._results_retention_candidates_sql(30, 2)
    assert "job-0" not in sql and params
    assert (
        await storage.prune_results(
            retention_days=30, max_rows=2, exclude=("job-0", "job-1")
        )
    )["error"] == ""

    _seed_job(db, "clock", days_ago=400, status="pending")
    await storage.update_status("clock", "running", {"job_id": "clock"})
    with sqlite3.connect(db) as conn:
        created, started = conn.execute(
            "SELECT created_at, analysis_started_at FROM results WHERE job_id = 'clock'"
        ).fetchone()
    for value in (created, started):
        assert len(str(value)) == 19 and str(value)[4] == "-" and str(value)[13] == ":"

    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    _seed_job(db, "inside", days_ago=29 + 23 / 24)
    _seed_job(db, "outside", days_ago=30 + 1 / 24)
    preview = await storage.preview_results_retention(30, 0)
    assert preview["jobs"] == 1
    with sqlite3.connect(db) as conn:
        expected = conn.execute(
            "SELECT created_at FROM results WHERE job_id = 'outside'"
        ).fetchone()[0]
    assert preview["oldest_created_at"] == expected

    result = await storage.prune_results(retention_days=30)
    assert (
        result["deleted_ids"] == ["outside"]
        and _count_table(db, "results", "inside") == 1
    )
    assert (
        len(result["oldest_deleted_at"]) == 19 and result["oldest_deleted_at"][4] == "-"
    )


async def test_settings_map_to_the_right_roles(db: Path) -> None:
    """A swapped argument order fails this and nothing else."""
    _seed_job(db, "aged", days_ago=40)
    for i, d in enumerate((3, 2, 1), 1):
        _seed_job(db, f"young-{i}", days_ago=d)

    with patch.object(main, "get_settings", return_value=_settings(30, 0)):
        assert await main.prune_results_periodically() == 1
    assert (
        _count_table(db, "results", "aged") == 0
        and _count_table(db, "results", "young-1") == 1
    )

    main._last_results_prune_at = 0.0
    with patch.object(main, "get_settings", return_value=_settings(0, 2)):
        assert await main.prune_results_periodically() == 1
    assert _count_table(db, "results", "young-1") == 0
    assert (
        _count_table(db, "results", "young-2") == 1
        and _count_table(db, "results", "young-3") == 1
    )


# --- post-delete side effects & live-task guards ----------------------------


async def test_prune_side_effects_for_deleted_and_skipped_jobs(db: Path) -> None:
    """Deleted jobs lose workspaces and unlink origins; protected jobs keep both."""
    from rootcoz.engine.chat import ensure_chat_workspace

    _seed_job(
        db,
        "origin",
        days_ago=1,
        request_params={"reanalyzed_to_job_ids": ["child-del", "child-skip"]},
    )
    _seed_job(
        db,
        "child-del",
        days_ago=400,
        request_params={"reanalyzed_from_job_id": "origin"},
    )
    _seed_job(
        db,
        "child-skip",
        days_ago=400,
        request_params={"reanalyzed_from_job_id": "origin"},
    )
    ws_del = ensure_chat_workspace("child-del")
    ws_skip = ensure_chat_workspace("child-skip")

    finish = AsyncMock(side_effect=main._finish_job_deletion)
    with (
        patch.object(main, "get_settings", return_value=_settings(30, 0)),
        patch.object(main, "_finish_job_deletion", finish),
        patch.object(
            main, "_retention_is_protected", lambda job_id: job_id == "child-skip"
        ),
    ):
        await main.prune_results_periodically()

    assert finish.await_count == 1
    requested, deleted, origins = finish.await_args.args
    assert set(requested) >= set(deleted) and deleted == ["child-del"]
    assert origins.get("child-del") == "origin"
    assert not ws_del.exists() and ws_skip.is_dir()
    assert _count_table(db, "results", "child-skip") == 1
    stored = await storage.get_result("origin")
    assert stored is not None
    assert (stored.get("result") or {}).get("request_params", {}).get(
        "reanalyzed_to_job_ids"
    ) == ["child-skip"]


@pytest.mark.parametrize(
    ("registry", "status"),
    [
        ("_failure_reanalysis_jobs", "completed"),
        ("_chat_job_tasks", "completed"),
        ("_job_tasks", "aborted"),
    ],
)
async def test_live_task_guards_protect_jobs(
    db: Path, registry: str, status: str
) -> None:
    _seed_job(db, "old", days_ago=400, status=status)
    _seed_children(db, "old")
    task = asyncio.current_task()
    assert task is not None
    target = getattr(main, registry)
    if registry == "_job_tasks":
        target["old"] = task
    else:
        target.setdefault("old", set()).add(task)
    try:
        with patch.object(main, "get_settings", return_value=_settings(30, 0)):
            assert await main.prune_results_periodically() == 0
    finally:
        target.pop("old", None)
    assert (
        _count_table(db, "results", "old") == 1
        and _count_table(db, "chat_messages", "old") == 1
    )


async def test_two_concurrent_reanalyses_keep_the_job_protected() -> None:
    """The first task's completion must not release protection for the second."""
    first: asyncio.Task[Any] = asyncio.get_running_loop().create_future()
    second: asyncio.Task[Any] = asyncio.get_running_loop().create_future()
    main._track_failure_reanalysis("job-1", first, None)
    main._track_failure_reanalysis("job-1", second, None)
    assert main._retention_is_protected("job-1")

    first.set_result(None)
    await asyncio.sleep(0)
    assert main._retention_is_protected("job-1")

    second.set_result(None)
    await asyncio.sleep(0)
    assert not main._retention_is_protected("job-1")


@pytest.mark.parametrize("mode", ["protected_callback", "left_ended_set"])
async def test_delete_time_guards_skip_job_without_failing(db: Path, mode: str) -> None:
    _seed_job(db, "old", days_ago=400)
    seen: list[str] = []
    if mode == "protected_callback":
        result = await storage.prune_results(
            retention_days=30, is_protected=lambda jid: seen.append(jid) or True
        )
    else:

        async def _prepare(job_ids: list[str]) -> dict[str, str]:
            with sqlite3.connect(db) as conn:
                conn.execute(
                    "UPDATE results SET status = 'running' WHERE job_id = 'old'"
                )
            seen.extend(job_ids)
            return {}

        result = await storage.prune_results(prepare=_prepare, retention_days=30)

    assert seen == ["old"] and result["deleted"] == 0 and result["skipped"] == 1
    assert result["failed"] == [] and _count_table(db, "results", "old") == 1


# --- failures, workspace cleanup, and audit ---------------------------------


async def test_failing_job_does_not_block_newer_and_stuck_is_isolated(db: Path) -> None:
    for index, days in enumerate((400, 300, 200)):
        _seed_job(db, f"job-{index}", days_ago=days)
    _seed_children(db, "job-0")

    async def _prepare(job_ids: list[str]) -> dict[str, str]:
        if "job-0" in job_ids:
            raise RuntimeError("old job is stuck")
        return {}

    result = await storage.prune_results(
        prepare=_prepare, retention_days=30, batch_size=1
    )
    assert result["deleted_ids"] == ["job-1", "job-2"]
    assert [(i["job_id"], i["reason"]) for i in result["failed"]] == [
        ("job-0", "hook_failed")
    ]
    assert (
        _count_table(db, "results", "job-0") == 1
        and _count_table(db, "test_entries", "job-0") == 1
    )

    with (
        patch.object(main, "get_settings", return_value=_settings(30, 0)),
        patch.object(main, "_retention_prepare", _prepare),
    ):
        assert await main.prune_results_periodically() == 0
        assert "job-0" in main._results_retention_stuck_ids
        assert await main.prune_results_periodically() == 0
        assert main._last_results_prune_at > 0

    rows = _retention_rows(db)
    assert len(rows) == 1 and rows[0]["outcome"] == "failure"


@pytest.mark.parametrize(
    ("outcome", "cleared"),
    [(CleanupOutcome.CLEAN, True), (CleanupOutcome.INCOMPLETE, False)],
)
async def test_workspace_cleanup_reports_only_a_clean_outcome(
    outcome: CleanupOutcome, cleared: bool
) -> None:
    async def _cleanup(*_args: Any, **_kwargs: Any) -> CleanupOutcome:
        return outcome

    with patch.object(main, "cleanup_path_off_loop", _cleanup):
        assert await main._cleanup_deleted_job_chat_workspaces("job") is cleared


@pytest.mark.parametrize(
    "case", ["deleted_with_trail", "no_candidates", "skipped_only", "dropped_audit"]
)
async def test_audit_rows_for_normal_and_skipped_passes(db: Path, case: str) -> None:
    if case == "no_candidates":
        _seed_job(db, "young", days_ago=1)
        with patch.object(main, "get_settings", return_value=_settings(30, 0)):
            await main.prune_results_periodically()
        assert _retention_rows(db) == []
    elif case == "deleted_with_trail":
        _seed_job(db, "old-1", days_ago=400)
        _seed_job(db, "old-2", days_ago=300)
        await storage.insert_audit_event(
            action="analysis.submit",
            actor="alice",
            target_type="job",
            target_id="old-1",
        )
        with patch.object(main, "get_settings", return_value=_settings(30, 0)):
            await main.prune_results_periodically()
        rows = _retention_rows(db)
        assert len(rows) == 1
        r = rows[0]
        assert (r["action"], r["actor"], r["outcome"], r["target_type"]) == (
            "storage.results_retention",
            "system",
            "success",
            "storage",
        )
        assert r["details"]["deleted_jobs"] == 2 and sorted(
            r["details"]["job_ids"]
        ) == ["old-1", "old-2"]
        assert r["details"]["oldest_deleted_at"] and r["details"]["newest_deleted_at"]
        ev = (await storage.list_audit_events(action="analysis.submit"))["events"][0]
        assert ev["target_gone"] is True and ev["target_deleted_by"] == "system"
    elif case == "skipped_only":
        _seed_job(db, "old", days_ago=400)
        with (
            patch.object(main, "get_settings", return_value=_settings(30, 0)),
            patch.object(main, "_retention_is_protected", lambda _job: True),
        ):
            await main.prune_results_periodically()
        rows = _retention_rows(db)
        assert len(rows) == 1 and rows[0]["outcome"] == "success"
        assert (
            rows[0]["details"]["deleted_jobs"] == 0
            and rows[0]["details"]["skipped_jobs"] == 1
        )
    else:
        _seed_job(db, "old", days_ago=400)
        with (
            patch.object(main, "get_settings", return_value=_settings(30, 0)),
            patch.object(main, "record_audit", AsyncMock(return_value=None)),
        ):
            assert await main.prune_results_periodically() == 1
        assert main._last_results_prune_at == 0.0 and _retention_rows(db) == []


async def test_raising_finish_is_a_cleanup_failure_retried_next_wake(db: Path) -> None:
    _seed_job(db, "old", days_ago=400)

    async def _finish(requested, deleted, origins):
        raise RuntimeError("workspace is gone already")

    with (
        patch.object(main, "get_settings", return_value=_settings(30, 0)),
        patch.object(main, "_finish_job_deletion", _finish),
    ):
        assert await main.prune_results_periodically() == 1

    rows = _retention_rows(db)
    assert len(rows) == 1 and rows[0]["outcome"] == "failure"
    assert (
        rows[0]["details"]["cleanup_failed_jobs"] == 1
        and rows[0]["details"]["deleted_jobs"] == 1
    )
    assert (
        "old" in main._results_retention_cleanup_pending
        and "old" not in main._results_retention_stuck_ids
    )
    assert main._last_results_prune_at == 0.0

    with patch.object(main, "get_settings", return_value=_settings(30, 0)):
        await main.prune_results_periodically()
    assert (
        main._results_retention_cleanup_pending == set()
        and len(_retention_rows(db)) == 1
    )


@pytest.mark.parametrize(
    "failure_mode", ["cancelled", "commit_failed", "select_failed"]
)
async def test_interrupted_or_failed_pass_auditing(db: Path, failure_mode: str) -> None:
    real_prune = storage.prune_results

    if failure_mode == "cancelled":
        _seed_job(db, "old", days_ago=400)

        async def _cancelled(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            await real_prune(retention_days=30, stats=kwargs["stats"])
            raise asyncio.CancelledError

        with (
            patch.object(main, "get_settings", return_value=_settings(30, 0)),
            patch.object(storage, "prune_results", _cancelled),
            pytest.raises(asyncio.CancelledError),
        ):
            await main.prune_results_periodically()
        assert (
            _count_table(db, "results", "old") == 0
            and main._results_prune_in_flight is False
        )
        rows = _retention_rows(db)
        assert (
            len(rows) == 1
            and rows[0]["details"]["job_ids"] == ["old"]
            and rows[0]["details"]["deleted_jobs"] == 1
        )
    elif failure_mode == "commit_failed":
        _seed_job(db, "job-0", days_ago=400)
        _seed_job(db, "job-1", days_ago=300)
        real_bulk, calls = storage.delete_jobs_bulk, {"n": 0}

        async def _flaky(job_ids: list[str], **kwargs: Any) -> dict[str, Any]:
            calls["n"] += 1
            if calls["n"] == 2:
                raise sqlite3.OperationalError("database is locked")
            return await real_bulk(job_ids, **kwargs)

        async def _one_per_chunk(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            return await real_prune(
                retention_days=30, batch_size=1, stats=kwargs["stats"]
            )

        with (
            patch.object(main, "get_settings", return_value=_settings(30, 0)),
            patch.object(storage, "prune_results", _one_per_chunk),
            patch.object(storage, "delete_jobs_bulk", _flaky),
        ):
            await main.prune_results_periodically()
        assert (
            _count_table(db, "results", "job-0") == 0
            and _count_table(db, "results", "job-1") == 1
        )
        rows = _retention_rows(db)
        assert len(rows) == 1 and rows[0]["outcome"] == "failure"
        assert rows[0]["details"]["reason"] == "commit_failed" and rows[0]["details"][
            "job_ids"
        ] == ["job-0"]
        assert main._last_results_prune_at == 0.0
    else:

        async def _no_candidates(*_args: Any, **_kwargs: Any) -> list[Any]:
            raise sqlite3.OperationalError("database is locked")

        with (
            patch.object(main, "get_settings", return_value=_settings(30, 0)),
            patch.object(storage, "_retention_candidate_rows", _no_candidates),
        ):
            assert await main.prune_results_periodically() == 0
        rows = _retention_rows(db)
        assert (
            len(rows) == 1
            and rows[0]["outcome"] == "failure"
            and rows[0]["details"]["reason"] == "select_failed"
        )
        assert (
            "oldest_deleted_at" not in rows[0]["details"]
            and "newest_deleted_at" not in rows[0]["details"]
        )
        assert main._last_results_prune_at == 0.0


# --- schedule, bounds & startup ---------------------------------------------


async def test_schedule_bounds_in_flight_guard_and_hourly_loop(db: Path) -> None:
    for index, days in enumerate((400, 300, 200)):
        _seed_job(db, f"job-{index}", days_ago=days)

    # In-flight guard skips concurrent wakes.
    main._results_prune_in_flight = True
    try:
        with patch.object(main, "get_settings", return_value=_settings(30, 0)):
            assert await main.prune_results_periodically() == 0
        assert _count_table(db, "results", "job-0") == 1
    finally:
        main._results_prune_in_flight = False

    # Truncated pass leaves daily slot open.
    real_prune = storage.prune_results

    async def _bounded(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        return await real_prune(retention_days=30, max_per_run=2, stats=kwargs["stats"])

    with (
        patch.object(main, "get_settings", return_value=_settings(30, 0)),
        patch.object(storage, "prune_results", _bounded),
    ):
        assert await main.prune_results_periodically() == 2
    assert (
        _count_table(db, "results", "job-0") == 0
        and _count_table(db, "results", "job-1") == 0
    )
    assert (
        _count_table(db, "results", "job-2") == 1 and main._last_results_prune_at == 0.0
    )

    # Complete pass stamps daily slot so second wake is a no-op.
    with patch.object(main, "get_settings", return_value=_settings(30, 0)):
        assert await main.prune_results_periodically() == 1
        assert await main.prune_results_periodically() == 0

    # Hourly cleanup loop invokes both audit and results prune.
    prune, audit, calls = AsyncMock(return_value=0), AsyncMock(return_value=0), {"n": 0}

    async def _sleep(_seconds: float) -> None:
        if calls["n"]:
            raise asyncio.CancelledError
        calls["n"] += 1

    with (
        patch.object(main.asyncio, "sleep", _sleep),
        patch.object(main, "prune_audit_events_periodically", audit),
        patch.object(main, "prune_results_periodically", prune),
        patch.object(
            main.storage, "cleanup_expired_sessions", AsyncMock(return_value=0)
        ),
        patch.object(
            main, "_cleanup_revoked_ai_sessions", AsyncMock(return_value=None)
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await main._periodic_session_cleanup()
    assert audit.await_count == 1 and prune.await_count == 1


async def test_lifespan_spawns_prune_and_respects_saved_zero_retention(
    temp_db_path: Path, monkeypatch
) -> None:
    started: list[bool] = []

    async def _prune() -> int:
        started.append(True)
        return 0

    with patch.object(main, "prune_results_periodically", _prune):
        gen = make_app_client(temp_db_path)
        next(gen)
        try:
            await asyncio.sleep(0)
            assert started == [True]
        finally:
            with contextlib.suppress(StopIteration):
                next(gen)

    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        _seed_job(temp_db_path, "old", days_ago=400)
        await storage.set_server_setting("results_retention_days", "0")
    monkeypatch.setenv("RESULTS_RETENTION_DAYS", "30")
    monkeypatch.setattr(main, "_last_results_prune_at", 0.0)

    gen = make_app_client(temp_db_path)
    next(gen)
    try:
        await asyncio.sleep(0.2)
        assert _count_table(temp_db_path, "results", "old") == 1
    finally:
        with contextlib.suppress(StopIteration):
            next(gen)


# --- preview dry run & admin route ------------------------------------------


async def test_preview_matches_prune_respects_guards_cap_and_mutates_nothing(
    db: Path,
) -> None:
    _seed_job(db, "old-1", days_ago=400)
    _seed_children(db, "old-1")
    _seed_job(db, "old-2", days_ago=300)
    _seed_children(db, "old-2")
    _seed_job(db, "young", days_ago=1)
    _seed_job(db, "excluded", days_ago=350)
    main._results_retention_stuck_ids.add("excluded")

    capped = await storage.preview_results_retention(30, 0, max_per_run=1)
    assert capped["jobs"] == 1 and capped["truncated"] is True
    assert _count_table(db, "results", "old-1") == 1 and _retention_rows(db) == []

    task = asyncio.current_task()
    assert task is not None
    main._chat_job_tasks.setdefault("old-2", set()).add(task)
    try:
        preview = await storage.preview_results_retention(
            30,
            0,
            exclude=main._results_retention_stuck_ids,
            is_protected=main._retention_is_protected,
        )
        assert (
            _count_table(db, "results", "old-1") == 1
            and _count_table(db, "test_entries", "old-1") == 1
        )
        result = await storage.prune_results(
            30,
            0,
            exclude=main._results_retention_stuck_ids,
            is_protected=main._retention_is_protected,
        )
    finally:
        main._chat_job_tasks.pop("old-2", None)

    assert preview["jobs"] == len(result["deleted_ids"]) == 1 and result[
        "deleted_ids"
    ] == ["old-1"]
    for table in (
        "results",
        "test_entries",
        "comments",
        "mention_reads",
        "custom_action_links",
    ):
        assert preview["rows"][table] == 1


async def test_preview_survives_more_than_the_variable_cap(db: Path) -> None:
    """40 000 ids is past SQLite's 32 766 bound variables: a number, not a 500."""
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO results (job_id, status, result_json, created_at, analysis_started_at, analysis_state)"
            " VALUES (?, 'completed', '{}', ?, ?, 'analyzed')",
            [(f"job-{i}", _ts(400), _ts(400)) for i in range(40000)],
        )
        conn.execute("DELETE FROM results WHERE rowid % 4 != 0")
        expected = conn.execute(
            "SELECT COUNT(*) FROM results WHERE status = 'completed'"
        ).fetchone()[0]
    preview = await storage.preview_results_retention(30, 0)
    assert preview["jobs"] == preview["rows"]["results"] == expected


@pytest.mark.parametrize("role", [None, "viewer", "reviewer", "operator"])
def test_preview_route_is_admin_only(
    client, temp_db_path: Path, role: str | None
) -> None:
    headers = {} if role is None else _role_headers(temp_db_path, role)
    response = client.get("/api/admin/results-retention", headers=headers)
    assert response.status_code in ({401, 403} if role is None else {403})


def test_preview_route_disabled_and_live_guard(client, temp_db_path: Path) -> None:
    disabled = client.get("/api/admin/results-retention", headers=_ADMIN_HEADERS)
    assert disabled.status_code == 200
    assert (
        disabled.json()["enabled"] is False
        and disabled.json()["jobs"] == 0
        and disabled.json()["rows"] == {}
    )

    for job_id in ("analysing", "chatting", "free"):
        _seed_job(temp_db_path, job_id, days_ago=400)
    with (
        patch.object(main, "_job_tasks", {"analysing": object()}),
        patch.object(main, "_chat_job_tasks", {"chatting": set()}),
    ):
        response = client.get(
            "/api/admin/results-retention?retention_days=30", headers=_ADMIN_HEADERS
        )
    assert response.status_code == 200
    body = response.json()
    assert (
        body["enabled"] is True and body["jobs"] == 1 and body["rows"]["results"] == 1
    )


# --- cancellation reservation release & runless attachment preservation -----


def test_a_cancelled_refusal_still_releases_the_reanalysis_reservation(
    client, temp_db_path: Path
) -> None:
    """The refusal's audit write must not be able to strand the reservation."""
    failure_uuid = "fa-cancelled"
    result = {
        "job_id": "leaky",
        "summary": "s",
        "failures": [
            {
                "id": failure_uuid,
                "test_name": "t",
                "error": "e",
                "reanalysis_status": "running",
            }
        ],
        "request_params": {
            "analysis_type": "raw",
            "ai_provider": "claude",
            "ai_model": "test-model",
        },
    }
    _seed_job(temp_db_path, "leaky", request_params=result["request_params"])
    with sqlite3.connect(temp_db_path) as conn:
        conn.execute(
            "UPDATE results SET result_json = ? WHERE job_id = 'leaky'",
            (json.dumps(result),),
        )
    with (
        patch.object(
            main,
            "_resolve_ai_config_allow_defer",
            AsyncMock(return_value=("claude", "test-model")),
        ),
        patch.object(
            main,
            "_record_refused_attempt",
            AsyncMock(side_effect=asyncio.CancelledError()),
        ) as refused,
        contextlib.suppress(BaseException),
    ):
        client.post(f"/api/failures/{failure_uuid}/re-analyze", headers=_ADMIN_HEADERS)

    refused.assert_awaited_once()
    assert not main._failure_reanalysis_jobs.get("leaky")


async def test_blank_job_id_bulk_delete_and_retention_preserve_runless_attachments(
    db: Path,
) -> None:
    """job_id != '' predicate ensures run-less attachments survive job bulk/retention deletes."""
    _seed_job(db, "old-job", days_ago=90)
    _seed_children(db, "old-job")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO issue_attachments"
            " (id, submission_id, job_id, owner_id, media_type, display_name, size_bytes, tracker, state)"
            " VALUES (?, ?, '', ?, 'text/plain', 'feedback.log', 10, 'github', 'stored')",
            ("att-runless", "sub-runless", 1),
        )

    await storage.delete_jobs_bulk(["", "old-job"])
    with sqlite3.connect(db) as conn:
        remaining = [
            row[0]
            for row in conn.execute("SELECT id FROM issue_attachments").fetchall()
        ]
    assert remaining == ["att-runless"]
