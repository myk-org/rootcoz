"""Tests for SQLite storage."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from rootcoz import storage
from rootcoz.storage import ANALYSIS_STATE_SUBMITTED
from tests.conftest import capture_main_logs

# A zstd frame header followed by bytes that never inflate (truncated/corrupt row).
_DAMAGED_FRAME = b"\x28\xb5\x2f\xfd" + b"\x00\x01\x02\x03rest-of-frame"


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    """Set up a test database with storage.DB_PATH patched for the test."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


@pytest.fixture
def storage_logs(caplog: pytest.LogCaptureFixture) -> Any:
    """Capture the storage logger (simple_logger sets propagate=False)."""
    with capture_main_logs(caplog, logging.DEBUG, logger=storage.logger) as captured:
        yield captured


def _stamp(seconds_ago: float) -> str:
    """A ``CURRENT_TIMESTAMP``-shaped UTC stamp *seconds_ago* in the past."""
    moment = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=seconds_ago)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


async def _insert_setting_before_init(db_path: Path, key: str, value: str) -> None:
    """Seed a server_settings row before init_db runs its migrations."""
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "CREATE TABLE IF NOT EXISTS server_settings ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL, "
            "updated_by TEXT NOT NULL DEFAULT '', "
            "updated_at TEXT NOT NULL DEFAULT (datetime('now')))"
        )
        await db.execute(
            "INSERT INTO server_settings (key, value) VALUES (?, ?)", (key, value)
        )
        await db.commit()


async def _seed_submitted_with_stamps(
    db_path: Path, job_id: str, start_ago: float = 86400, end_ago: float = 82800
) -> tuple[str, str]:
    start, end = _stamp(start_ago), _stamp(end_ago)
    await storage.save_result(
        job_id,
        "",
        "completed",
        {"analysis_state": ANALYSIS_STATE_SUBMITTED, "job_name": "raw"},
    )
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE results SET analysis_started_at = ?, completed_at = ? WHERE job_id = ?",
            (start, end, job_id),
        )
        await db.commit()
    return start, end


# --- account provenance & bootstrap admin (#603) ----------------------------


async def test_bootstrap_admin_flag_rejects_missing_normal_user(
    setup_test_db: Path,
) -> None:
    with pytest.raises(ValueError, match="Invalid bootstrap admin"):
        await storage.save_ai_session_source(
            "new-session", "missing", "openai", "server", bootstrap_admin=True
        )
    assert (
        await storage.get_ai_session_source("new-session", "missing", "openai")
        == "unknown"
    )


@pytest.mark.parametrize("recreate", [False, True])
async def test_server_provenance_refuses_deleted_or_reused_account(
    setup_test_db: Path, recreate: bool
) -> None:
    await storage.create_admin_user("alice")
    original = await storage.get_user_by_username("alice")
    assert original is not None
    await storage.delete_user("alice")
    if recreate:
        await storage.create_admin_user("alice")
    with pytest.raises(LookupError, match="account changed"):
        await storage.save_ai_session_source(
            "new-session", "alice", "openai", "server", original["id"]
        )
    assert (
        await storage.get_ai_session_source("new-session", "alice", "openai")
        == "unknown"
    )


@pytest.mark.parametrize("recreate", [False, True])
async def test_server_creation_refuses_deleted_or_reused_account(
    setup_test_db: Path, recreate: bool
) -> None:
    await storage.create_admin_user("alice")
    deleted: list[str] = []

    async def create() -> str:
        await storage.delete_user("alice")
        if recreate:
            await storage.create_admin_user("alice")
        return "new-session"

    async def delete(session_id: str) -> None:
        deleted.append(session_id)

    with pytest.raises(ValueError, match="credential changed"):
        await storage.create_ai_session_with_source(
            create, "alice", "openai", "server", delete
        )
    assert deleted == ["new-session"]
    assert (
        await storage.get_ai_session_source("new-session", "alice", "openai")
        == "unknown"
    )


# --- init_db, basic results CRUD, UUID backfill & list_results --------------


async def test_init_db_creates_schema_parents_and_is_idempotent(tmp_path: Path) -> None:
    nested_path = tmp_path / "nested" / "dir" / "test.db"
    with patch.object(storage, "DB_PATH", nested_path):
        await storage.init_db()
        await storage.init_db()
    assert nested_path.parent.exists()
    async with aiosqlite.connect(nested_path) as db:
        row = await (
            await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='results'"
            )
        ).fetchone()
    assert row is not None and row[0] == "results"


async def test_graft_estimate_rejects_missing_job(setup_test_db: Path) -> None:
    with pytest.raises(LookupError):
        await storage.add_graft_estimated_tokens_saved("deleted", 100)
    await storage.save_result("live", "https://example.test", "pending")
    await storage.add_graft_estimated_tokens_saved("live", 100)
    assert (await storage.get_result("live"))["graft_estimated_tokens_saved"] == 100


async def test_save_and_get_result_crud(setup_test_db: Path) -> None:
    assert await storage.get_result("non-existent-job") is None

    await storage.save_result(
        "job-1", "https://jenkins.example.com/job/test/1/", "pending", None
    )
    r1 = await storage.get_result("job-1")
    assert (
        r1 is not None
        and r1["status"] == "pending"
        and r1["result"] is None
        and "created_at" in r1
    )

    payload = {"summary": "Done", "failures": [{"test_name": "test_1", "error": "E1"}]}
    await storage.save_result(
        "job-1", "https://jenkins.example.com/job/test/1/", "completed", payload
    )
    r2 = await storage.get_result("job-1")
    assert r2 is not None and r2["status"] == "completed"
    assert r2["jenkins_url"] == "https://jenkins.example.com/job/test/1/"
    assert r2["result"]["summary"] == "Done" and "id" in r2["result"]["failures"][0]


async def test_backfill_failure_uuids_flat_nested_existing_and_noop(
    setup_test_db: Path,
) -> None:
    legacy_flat = {
        "summary": "Legacy",
        "failures": [
            {"test_name": "a", "error": "EA"},
            {"test_name": "b", "error": "EB"},
        ],
    }
    await storage.save_result("legacy-flat", "https://j/1", "completed", legacy_flat)
    ids1 = [
        f["id"] for f in (await storage.get_result("legacy-flat"))["result"]["failures"]
    ]
    ids2 = [
        f["id"] for f in (await storage.get_result("legacy-flat"))["result"]["failures"]
    ]
    assert len(set(ids1)) == 2 and all(ids1) and ids1 == ids2

    legacy_pipe = {
        "summary": "Pipe",
        "failures": [],
        "child_job_analyses": [
            {
                "job_name": "child-1",
                "build_number": 10,
                "failures": [{"test_name": "c1", "error": "E"}],
                "failed_children": [
                    {
                        "job_name": "gc-1",
                        "build_number": 5,
                        "failures": [{"test_name": "gc1", "error": "G"}],
                        "failed_children": [],
                    }
                ],
            }
        ],
    }
    await storage.save_result("legacy-pipe", "https://j/2", "completed", legacy_pipe)
    c1 = (await storage.get_result("legacy-pipe"))["result"]["child_job_analyses"][0]
    c2 = (await storage.get_result("legacy-pipe"))["result"]["child_job_analyses"][0]
    assert c1["id"] == c2["id"] and c1["failures"][0]["id"] == c2["failures"][0]["id"]
    assert (
        "id" in c1["failed_children"][0]
        and "id" in c1["failed_children"][0]["failures"][0]
    )

    await storage.save_result(
        "modern",
        "https://j/3",
        "completed",
        {"failures": [{"id": "existing-uuid", "test_name": "x", "error": "E"}]},
    )
    assert (await storage.get_result("modern"))["result"]["failures"][0][
        "id"
    ] == "existing-uuid"

    await storage.save_result(
        "no-fail", "https://j/4", "completed", {"summary": "All passed"}
    )
    assert "failures" not in (await storage.get_result("no-fail"))["result"]


async def test_list_results_empty_ordering_limit_and_summary_fields(
    setup_test_db: Path,
) -> None:
    assert await storage.list_results() == []

    async with aiosqlite.connect(setup_test_db) as db:
        for i, ts in enumerate(
            ("2024-01-01 10:00:00", "2024-01-01 11:00:00", "2024-01-01 12:00:00")
        ):
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json, created_at) VALUES (?, ?, 'completed', ?, ?)",
                (f"job-{i}", f"https://j/{i}", json.dumps({"large": "x" * 200}), ts),
            )
        await db.commit()

    all_rows = await storage.list_results()
    assert [r["job_id"] for r in all_rows] == ["job-2", "job-1", "job-0"]
    assert {"job_id", "jenkins_url", "status", "created_at"} <= set(all_rows[0])
    assert "result_json" not in all_rows[0] and "result" not in all_rows[0]
    assert len(await storage.list_results(limit=2)) == 2


# --- classification overrides & set_test_classification ---------------------


async def test_override_classification_history_signature_group_and_child_scope(
    setup_test_db: Path,
) -> None:
    # No-op on missing row
    await storage.override_classification("missing", "t", "CODE ISSUE")

    async with aiosqlite.connect(setup_test_db) as db:
        # Shared signature group
        for name in ("tests.TestA.one", "tests.TestA.two"):
            await db.execute(
                "INSERT INTO failure_history (job_id, job_name, build_number, test_name,"
                " classification, error_message, error_signature, analyzed_at)"
                " VALUES ('job-grp', 'my-job', 1, ?, 'CODE ISSUE', 'same', 'sig-abc', datetime('now'))",
                (name,),
            )
        # Child vs top-level isolation
        await db.execute(
            "INSERT INTO failure_history (job_id, job_name, build_number, test_name,"
            " classification, error_message, child_job_name, child_build_number, analyzed_at)"
            " VALUES ('job-child', 'parent', 10, 't.two', 'CODE ISSUE', 'err', 'child-1', 5, datetime('now'))"
        )
        await db.execute(
            "INSERT INTO failure_history (job_id, job_name, build_number, test_name,"
            " classification, error_message, analyzed_at)"
            " VALUES ('job-child', 'parent', 10, 't.two', 'CODE ISSUE', 'err', datetime('now'))"
        )
        await db.commit()

    await storage.override_classification(
        "job-grp", "tests.TestA.one", "PRODUCT BUG", username="tester"
    )
    await storage.override_classification(
        "job-child",
        "t.two",
        "PRODUCT BUG",
        child_job_name="child-1",
        child_build_number=5,
        username="rev",
    )

    async with aiosqlite.connect(setup_test_db) as db:
        grp = await (
            await db.execute(
                "SELECT classification FROM failure_history WHERE job_id='job-grp'"
            )
        ).fetchall()
        assert [r[0] for r in grp] == ["PRODUCT BUG", "PRODUCT BUG"]

        ch = await (
            await db.execute(
                "SELECT classification, child_job_name FROM failure_history"
                " WHERE job_id='job-child' ORDER BY child_job_name"
            )
        ).fetchall()
        assert ch == [("CODE ISSUE", ""), ("PRODUCT BUG", "child-1")]

        tc = await (
            await db.execute(
                "SELECT classification, created_by, visible, job_id, child_build_number"
                " FROM test_classifications WHERE test_name='t.two'"
            )
        ).fetchone()
        assert tc == ("PRODUCT BUG", "rev", 1, "job-child", 5)


async def test_set_test_classification_child_zero_defaults_and_validation(
    setup_test_db: Path,
) -> None:
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "INSERT INTO failure_history (job_id, job_name, build_number, test_name,"
            " classification, error_message, child_job_name, child_build_number, analyzed_at)"
            " VALUES ('job-z', 'pipe', 1, 't1', 'CODE ISSUE', 'e', 'parent-job', 7, datetime('now'))"
        )
        await db.commit()

    assert (
        await storage.set_test_classification(
            "t1", "FLAKY", job_name="parent-job", child_build_number=0, job_id="job-z"
        )
        > 0
    )
    assert (
        await storage.set_test_classification("t1", "REGRESSION", job_id="job-def") > 0
    )

    async with aiosqlite.connect(setup_test_db) as db:
        row = await (
            await db.execute(
                "SELECT classification FROM failure_history WHERE job_id='job-z'"
            )
        ).fetchone()
    assert row[0] == "CODE ISSUE"

    with pytest.raises(ValueError, match="Invalid pattern classification"):
        await storage.set_test_classification("t1", "INVALID", job_id="j")
    with pytest.raises(ValueError, match="job_id is required"):
        await storage.set_test_classification("t1", "FLAKY", job_id="")


# --- TestMarkStaleResultsFailed (DO NOT CUT) --------------------------------


class TestMarkStaleResultsFailed:
    """Tests for the mark_stale_results_failed function."""

    async def test_pending_is_resumed_not_failed(self, setup_test_db: Path) -> None:
        await storage.save_result(
            "pending-1",
            "http://j/1",
            "pending",
            {"job_name": "raw", "request_params": {"type": "raw"}},
        )
        waiting, recovered = await storage.mark_stale_results_failed()
        assert recovered == [] and [j["job_id"] for j in waiting] == ["pending-1"]
        res = await storage.get_result("pending-1")
        assert res["status"] == "pending" and res["error"] == ""

    async def test_marks_running_as_failed(self, setup_test_db: Path) -> None:
        await storage.save_result("running-1", "http://j/2", "running")
        waiting, recovered = await storage.mark_stale_results_failed()
        assert waiting == [] and recovered == [
            {"job_id": "running-1", "previous_status": "running"}
        ]
        res = await storage.get_result("running-1")
        assert res["status"] == "failed" and res["completed_at"] is not None
        assert (
            res["error"] == "Analysis interrupted by server restart. Please re-submit."
        )

    async def test_returns_waiting_jobs(self, setup_test_db: Path) -> None:
        data = {
            "job_name": "my-job",
            "build_number": 42,
            "request_params": {
                "ai_provider": "claude",
                "tests_repo_url": "https://example.invalid/tests",
            },
        }
        await storage.save_result("waiting-1", "http://j/3", "waiting", data)
        waiting, recovered = await storage.mark_stale_results_failed()
        assert len(waiting) == 1 and recovered == []
        assert (
            waiting[0]["job_id"] == "waiting-1"
            and waiting[0]["result_data"]["job_name"] == "my-job"
        )
        assert (await storage.get_result("waiting-1"))["status"] == "waiting"

    async def test_mixed_statuses(self, setup_test_db: Path) -> None:
        await storage.save_result("p1", "http://j/1", "pending")
        await storage.save_result("r1", "http://j/2", "running")
        await storage.save_result(
            "w1",
            "http://j/3",
            "waiting",
            {
                "job_name": "w",
                "build_number": 1,
                "request_params": {"tests_repo_url": "https://example.invalid/tests"},
            },
        )
        await storage.save_result("c1", "http://j/4", "completed", {"summary": "ok"})

        waiting, recovered = await storage.mark_stale_results_failed()
        assert [j["job_id"] for j in waiting] == ["w1"]
        assert {r["job_id"]: r["previous_status"] for r in recovered} == {
            "r1": "running"
        }
        assert (await storage.get_result("p1"))["status"] == "failed"
        assert (await storage.get_result("r1"))["status"] == "failed"
        assert (await storage.get_result("w1"))["status"] == "waiting"
        assert (await storage.get_result("c1"))["status"] == "completed"

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(None, id="none"),
            pytest.param({"job_name": "j"}, id="missing-build-and-params"),
            pytest.param({"job_name": "j", "build_number": 1}, id="missing-params"),
            pytest.param(
                {"build_number": 1, "request_params": {}}, id="missing-job-name"
            ),
            pytest.param(
                {"job_name": "j", "build_number": 1, "request_params": "bad"},
                id="params-not-dict",
            ),
            pytest.param("{not-json", id="malformed-json"),
        ],
    )
    async def test_waiting_with_unrecoverable_payload_marked_failed(
        self, setup_test_db: Path, payload: Any
    ) -> None:
        if isinstance(payload, str):
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json) VALUES ('w-bad', 'http://j/7', 'waiting', ?)",
                    (payload,),
                )
                await db.commit()
        else:
            await storage.save_result("w-bad", "http://j/6", "waiting", payload)

        waiting, recovered = await storage.mark_stale_results_failed()
        assert waiting == [] and recovered == []
        assert (await storage.get_result("w-bad"))["status"] == "failed"


# --- progress phases, history classification & UUID lookup ------------------


async def test_progress_phase_updates_log_and_missing_noop(setup_test_db: Path) -> None:
    d: dict[str, Any] = {"existing": 1, "progress_phase": "old"}
    storage._make_progress_phase_patcher("analyzing")(d)
    assert d["progress_phase"] == "analyzing" and d["existing"] == 1

    await storage.update_progress_phase("nonexistent-job", "analyzing")
    await storage.save_result(
        "phase-job", "http://j/1", "running", {"job_name": "test"}
    )
    phases = ["waiting_for_jenkins", "analyzing", "enriching_jira", "saving"]
    for phase in phases:
        await storage.update_progress_phase("phase-job", phase)
    res = (await storage.get_result("phase-job"))["result"]
    assert res["progress_phase"] == "saving"
    log = res["progress_log"]
    assert [e["phase"] for e in log] == phases
    assert all(isinstance(e["timestamp"], (int, float)) for e in log)
    assert all(
        log[i + 1]["timestamp"] >= log[i]["timestamp"] for i in range(len(log) - 1)
    )


async def test_clone_progress_parallel_reason_and_terminal_guards(
    setup_test_db: Path,
) -> None:
    await storage.save_result("clone-job", "", "running", {"job_name": "test"})
    await storage.update_clone_progress("clone-job", "tests", True)
    await asyncio.gather(
        storage.update_clone_progress("clone-job", "one", True),
        storage.update_clone_progress("clone-job", "two", True),
    )
    res = (await storage.get_result("clone-job"))["result"]
    assert res["progress_phase"] == "cloning" and set(res["cloning_repos"]) == {
        "tests",
        "one",
        "two",
    }
    await storage.update_clone_progress(
        "clone-job", "one", False, state="failed", reason="Clone timed out"
    )
    assert (await storage.get_result("clone-job"))["result"]["progress_log"][-1][
        "reason"
    ] == "Clone timed out"
    await storage.update_clone_progress("clone-job", "two", False)
    cloned_entry = (await storage.get_result("clone-job"))["result"]["progress_log"][-1]
    assert cloned_entry["state"] == "cloned" and "reason" not in cloned_entry
    await storage.update_clone_progress(
        "clone-job", "tests", False, state="failed", reason=""
    )
    assert (
        "reason"
        not in (await storage.get_result("clone-job"))["result"]["progress_log"][-1]
    )

    # Terminal failure/abort preserves clone history & late done cannot revert phase.
    for job_id, terminal in (("clone-fail", "failed"), ("clone-abort", "aborted")):
        await storage.save_result(job_id, "", "running", {"job_name": "test"})
        await storage.update_clone_progress(job_id, "repo", True)
        await storage.update_status(job_id, terminal, {"error": terminal})
        await storage.update_clone_progress(job_id, "repo", False)
        out = (await storage.get_result(job_id))["result"]
        assert (
            out["cloning_repos"] == []
            and out["progress_phase"] == terminal
            and out["progress_log"][0]["repos"] == ["repo"]
        )

    await storage.save_result("clone-done", "", "running", {"job_name": "test"})
    await storage.update_clone_progress("clone-done", "tests", True)
    await storage.update_progress_phase("clone-done", "analyzing")
    await storage.update_clone_progress("clone-done", "tests", False)
    done = (await storage.get_result("clone-done"))["result"]
    assert done["progress_phase"] == "analyzing" and done["cloning_repos"] == []


async def test_get_history_classification_precedence_visibility_and_child_scope(
    setup_test_db: Path,
) -> None:
    assert await storage.get_history_classification("missing", "t") == ""

    await storage.set_test_classification(
        "t.pers", "PERSISTENT", job_id="j1", visible=1
    )
    await storage.set_test_classification(
        "t.hidden", "PERSISTENT", job_id="j1", visible=0
    )
    assert await storage.get_history_classification("j1", "t.pers") == "PERSISTENT"
    assert await storage.get_history_classification("j1", "t.hidden") == ""

    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute(
            "INSERT INTO failure_history (job_id, job_name, build_number, test_name, classification, pattern, error_message, analyzed_at)"
            " VALUES ('j2', 'm', 1, 't.pri', 'CODE ISSUE', '', 'e', datetime('now')),"
            " ('j2', 'm', 1, 't.fh', 'INFRASTRUCTURE', 'PERSISTENT', 'e', datetime('now'))"
        )
        await db.commit()
    assert await storage.get_history_classification("j2", "t.pri") == ""
    assert await storage.get_history_classification("j2", "t.fh") == "PERSISTENT"

    await storage.set_test_classification("t.fh", "FLAKY", job_id="j2", visible=1)
    assert await storage.get_history_classification("j2", "t.fh") == "FLAKY"

    await storage.set_test_classification(
        "t.ch",
        "PERSISTENT",
        job_id="jc",
        job_name="c1",
        child_build_number=5,
        visible=1,
    )
    await storage.set_test_classification(
        "t.ch",
        "REGRESSION",
        job_id="jc",
        job_name="c2",
        child_build_number=6,
        visible=1,
    )
    assert (
        await storage.get_history_classification(
            "jc", "t.ch", child_job_name="c1", child_build_number=5
        )
        == "PERSISTENT"
    )
    assert (
        await storage.get_history_classification(
            "jc", "t.ch", child_job_name="c2", child_build_number=6
        )
        == "REGRESSION"
    )


async def test_find_failure_by_uuid_flat_nested_and_unknown(
    setup_test_db: Path,
) -> None:
    await storage.save_result(
        "job-u",
        "http://j/u",
        "completed",
        {
            "failures": [{"id": "uuid-top", "test_name": "t_top", "error": "boom"}],
            "child_job_analyses": [
                {
                    "job_name": "child-1",
                    "build_number": 10,
                    "failures": [
                        {"id": "uuid-ch", "test_name": "t_ch", "error": "err"}
                    ],
                    "failed_children": [],
                }
            ],
        },
    )
    top = await storage.find_failure_by_uuid("uuid-top")
    assert (
        top is not None
        and top["job_id"] == "job-u"
        and top["child_job_name"] == ""
        and top["child_build_number"] == 0
    )
    ch = await storage.find_failure_by_uuid("uuid-ch")
    assert ch is not None and (ch["child_job_name"], ch["child_build_number"]) == (
        "child-1",
        10,
    )
    assert await storage.find_failure_by_uuid("uuid-missing") is None


# --- terminal status guard, AnalysisWindow & MarkJobsFailedForRestart -------


async def test_fail_job_without_result_write_keeps_a_newer_terminal_status(
    setup_test_db: Path,
) -> None:
    await storage.save_result("job-aborted-first", "", "running")
    await storage.update_status("job-aborted-first", "aborted")
    await storage.save_result("job-running", "", "running")
    await storage.fail_job_without_result_write("job-running", "refused")

    async def stored(job_id: str) -> Any:
        async with storage._connect_db() as db:
            return await (
                await db.execute(
                    "SELECT status, error, completed_at FROM results WHERE job_id = ?",
                    (job_id,),
                )
            ).fetchone()

    ended_by_abort = (await stored("job-aborted-first"))["completed_at"]
    await storage.fail_job_without_result_write("job-aborted-first", "refused")
    aborted, failed = await stored("job-aborted-first"), await stored("job-running")

    assert aborted["status"] == "aborted" and not aborted["error"]
    assert ended_by_abort is not None and aborted["completed_at"] == ended_by_abort
    assert (
        failed["status"] == "failed"
        and failed["error"] == "refused"
        and failed["completed_at"]
    )


class TestAnalysisWindow:
    """The age signal the health monitor's stuck condition reads (#464)."""

    async def test_oldest_running_analysis_started_at_ignores_waiting_and_completed(
        self, setup_test_db: Path
    ) -> None:
        await storage.save_result("job-waiting", "", "waiting")
        await storage.save_result("job-running", "", "running")
        await storage.save_result("job-done", "", "running")
        await storage.update_status("job-done", "completed")
        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "UPDATE results SET created_at = ?, analysis_started_at = NULL WHERE job_id = 'job-waiting'",
                (_stamp(10800),),
            )
            await db.execute(
                "UPDATE results SET analysis_started_at = ? WHERE job_id = 'job-running'",
                (_stamp(600),),
            )
            await db.execute(
                "UPDATE results SET analysis_started_at = ? WHERE job_id = 'job-done'",
                (_stamp(7200),),
            )
            await db.commit()

        age = storage.elapsed_seconds_since(
            await storage.oldest_running_analysis_started_at()
        )
        assert age is not None and age == pytest.approx(600, abs=5)

        await storage.update_status("job-running", "completed")
        assert await storage.oldest_running_analysis_started_at() is None
        assert storage.elapsed_seconds_since(_stamp(-3600)) == 0
        assert storage.elapsed_seconds_since("not-a-timestamp") is None
        assert storage.elapsed_seconds_since(None) is None

    async def test_admission_moves_the_analysis_window_past_a_queue_wait(
        self, setup_test_db: Path
    ) -> None:
        wait_start = _stamp(7200)
        await storage.save_result("job-queued", "", "pending")
        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "UPDATE results SET analysis_started_at = ? WHERE job_id = 'job-queued'",
                (wait_start,),
            )
            await db.commit()
        await storage.restamp_analysis_started_at("job-queued")
        row = await storage.get_result("job-queued")
        assert row["analysis_started_at"] != wait_start
        assert storage.elapsed_seconds_since(row["analysis_started_at"]) < 5

    async def test_claiming_a_submitted_job_rearms_window_and_releases_intact(
        self, setup_test_db: Path
    ) -> None:
        ingest_start, ingest_end = await _seed_submitted_with_stamps(
            setup_test_db, "job-ingest"
        )
        claim = await storage.claim_submitted_job_for_analyze("job-ingest")
        claimed = await storage.get_result("job-ingest")
        await storage.update_status("job-ingest", "running")
        age = storage.elapsed_seconds_since(
            await storage.oldest_running_analysis_started_at()
        )
        await storage.update_status("job-ingest", "completed")
        finished = await storage.get_result("job-ingest")

        assert claim is not None and claim[2:] == (ingest_start, ingest_end)
        assert (
            claimed["analysis_started_at"] != ingest_start
            and claimed["completed_at"] is None
        )
        assert age is not None and age < 5
        span = datetime.fromisoformat(
            finished["completed_at"]
        ) - datetime.fromisoformat(finished["analysis_started_at"])
        assert span.total_seconds() >= 0

        r_start, r_end = await _seed_submitted_with_stamps(setup_test_db, "job-restore")
        restore_claim = await storage.claim_submitted_job_for_analyze("job-restore")
        assert restore_claim is not None
        await storage.release_submitted_job_analyze_claim("job-restore", *restore_claim)
        restored = await storage.get_result("job-restore")
        assert (
            restored["analysis_started_at"],
            restored["completed_at"],
            restored["status"],
            restored["failure_reason"],
        ) == (
            r_start,
            r_end,
            "completed",
            "",
        )

    @pytest.mark.parametrize("terminal", ["failed", "aborted"])
    async def test_ended_analyze_attempt_stamps_its_own_end(
        self, setup_test_db: Path, terminal: str
    ) -> None:
        _, ingest_end = await _seed_submitted_with_stamps(
            setup_test_db, f"job-{terminal}"
        )
        assert await storage.claim_submitted_job_for_analyze(f"job-{terminal}")
        if terminal == "aborted":
            await storage.update_status(f"job-{terminal}", "running")
        await storage.update_status(f"job-{terminal}", terminal)
        ended = await storage.get_result(f"job-{terminal}")

        assert ended["status"] == terminal and ended["completed_at"] is not None
        assert ended["completed_at"] != ingest_end
        assert storage.elapsed_seconds_since(ended["completed_at"]) < 5
        span = datetime.fromisoformat(ended["completed_at"]) - datetime.fromisoformat(
            ended["analysis_started_at"]
        )
        assert span.total_seconds() >= 0


class TestMarkJobsFailedForRestart:
    """The mark the shutdown writes before it drains (#458)."""

    async def test_restart_mark_prevents_orphan_recovery_and_keeps_ended(
        self, setup_test_db: Path
    ) -> None:
        await storage.save_result("job-x", "", "running")
        await storage.save_result("job-done", "", "running")
        await storage.update_status("job-done", "completed")
        assert await storage.mark_jobs_failed_for_restart(["job-x", "job-done"]) == [
            "job-x"
        ]

        waiting, recovered = await storage.mark_stale_results_failed()
        assert waiting == [] and recovered == []
        x = await storage.get_result("job-x")
        done = await storage.get_result("job-done")
        assert (x["status"], x["error"], x["failure_reason"]) == (
            "failed",
            storage.RESTART_ERROR_MSG,
            "server_restart",
        )
        assert x["completed_at"] is not None
        assert (done["status"], done["failure_reason"]) == ("completed", "")

    @pytest.mark.parametrize("status", ["waiting", "pending"])
    async def test_resumable_row_is_refused_by_storage_guard(
        self, setup_test_db: Path, status: str
    ) -> None:
        await storage.save_result("job-w", "", status)
        landed = await storage.fail_job_without_result_write(
            "job-w",
            storage.RESTART_ERROR_MSG,
            failure_reason=storage.SERVER_RESTART_FAILURE_REASON,
            only_statuses=storage.ORPHAN_STATUSES,
        )
        row = await storage.get_result("job-w")
        assert (
            landed is False and row["status"] == status and row["failure_reason"] == ""
        )

    @pytest.mark.parametrize(
        ("restart_marked", "status", "reason"),
        [
            (False, "completed", ""),
            (True, "failed", storage.SERVER_RESTART_FAILURE_REASON),
        ],
    )
    async def test_in_place_claim_clears_and_release_restores_status_and_reason(
        self, setup_test_db: Path, restart_marked: bool, status: str, reason: str
    ) -> None:
        await storage.save_result(
            "job-sub",
            "",
            "running",
            {"analysis_state": ANALYSIS_STATE_SUBMITTED, "job_name": "raw"},
        )
        if restart_marked:
            await storage.mark_jobs_failed_for_restart(["job-sub"])
        else:
            await storage.update_status("job-sub", "completed")
        before = await storage.get_result("job-sub")
        claim = await storage.claim_submitted_job_for_analyze("job-sub")
        claimed = await storage.get_result("job-sub")
        assert claim is not None and claim == (
            status,
            reason,
            before["analysis_started_at"],
            before["completed_at"],
        )
        assert (claimed["status"], claimed["failure_reason"]) == ("pending", "")

        await storage.release_submitted_job_analyze_claim("job-sub", *claim)
        restored = await storage.get_result("job-sub")
        assert (
            restored["status"],
            restored["failure_reason"],
            restored["analysis_started_at"],
            restored["completed_at"],
        ) == claim

    async def test_budget_cut_mark_logs_how_far_it_got(
        self, setup_test_db: Path, storage_logs: Any
    ) -> None:
        real, seen = storage.fail_job_without_result_write, []

        async def _one_then_cancel(job_id: str, *args: Any, **kwargs: Any):
            seen.append(job_id)
            if len(seen) > 1:
                raise asyncio.CancelledError
            return await real(job_id, *args, **kwargs)

        for job_id in ("job-marked", "job-unmarked"):
            await storage.save_result(job_id, "", "running")
        with (
            patch.object(storage, "fail_job_without_result_write", _one_then_cancel),
            pytest.raises(asyncio.CancelledError),
        ):
            await storage.mark_jobs_failed_for_restart(["job-marked", "job-unmarked"])

        assert (await storage.get_result("job-marked"))[
            "failure_reason"
        ] == storage.SERVER_RESTART_FAILURE_REASON
        assert (await storage.get_result("job-unmarked"))["failure_reason"] == ""
        warnings = [
            r.getMessage() for r in storage_logs.records if r.levelno == logging.WARNING
        ]
        assert any("1 of 2 in-flight job(s)" in w for w in warnings)
        assert any("job-marked" in w for w in warnings)


# --- dashboard query plans & predicates -------------------------------------


class _PlanRecorder:
    def __init__(self, db: aiosqlite.Connection, plans: list[tuple[str, list[str]]]):
        self._db, self._plans = db, plans

    async def execute(self, sql: str, params=()):
        if sql.lstrip().upper().startswith("SELECT"):
            cursor = await self._db.execute("EXPLAIN QUERY PLAN " + sql, params)
            self._plans.append((sql, [row[-1] for row in await cursor.fetchall()]))
        return await self._db.execute(sql, params)

    def __getattr__(self, name: str):
        return getattr(self._db, name)


@asynccontextmanager
async def _recording_connect(plans: list[tuple[str, list[str]]]):
    async with aiosqlite.connect(storage.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        yield _PlanRecorder(db, plans)


def _plan_for(plans: list[tuple[str, list[str]]], marker: str) -> list[str]:
    for sql, plan in plans:
        if marker in sql:
            return plan
    raise AssertionError(f"no recorded query containing {marker!r}: {plans}")


async def test_dashboard_query_plans_and_deterministic_offset_paging(
    setup_test_db: Path,
) -> None:
    async with aiosqlite.connect(setup_test_db) as db:
        await db.executemany(
            "INSERT INTO results (job_id, build_url, status, result_json, job_name) VALUES (?, '', 'completed', ?, ?)",
            [
                (
                    f"plan-{i}",
                    json.dumps({"job_name": f"plan-job-{i % 20}", "failures": []}),
                    f"plan-job-{i % 20}",
                )
                for i in range(400)
            ],
        )
        await db.execute("ANALYZE")
        await db.commit()

    plans: list[tuple[str, list[str]]] = []
    with patch.object(storage, "_connect_db", lambda: _recording_connect(plans)):
        await storage.list_results_for_dashboard(limit=20, offset=0)
        await storage.list_results_for_dashboard_filtered(
            job_names={"plan-job-1", "plan-job-2"}, limit=20
        )
        await storage.get_job_stats("plan-job-1")
        await storage.list_results_for_dashboard_filtered(search="plan", limit=20)

    page_plan = _plan_for(plans, "ORDER BY r.created_at DESC")
    assert any("idx_results_created_at" in s for s in page_plan) and not any(
        "TEMP B-TREE" in s for s in page_plan
    )
    assert any(
        "idx_results_job_name" in s for s in _plan_for(plans, "WHERE r.job_name IN")
    )
    stats_plan = _plan_for(plans, "UNION")
    for idx in (
        "idx_results_job_name",
        "idx_result_child_jobs_name",
        "idx_test_entries_child_job",
        "idx_fh_child_job_name",
    ):
        assert any(idx in s for s in stats_plan), stats_plan
    assert any(s.startswith("SCAN r") for s in _plan_for(plans, "LIKE"))

    # Equal created_at tie-breaks deterministically on rowid across OFFSET pages.
    async with aiosqlite.connect(setup_test_db) as db:
        await db.execute("DELETE FROM results WHERE rowid > 12")
        await db.execute("UPDATE results SET created_at = '2026-01-01 00:00:00'")
        await db.commit()
    pages = [
        await storage.list_results_for_dashboard(limit=5, offset=o) for o in (0, 5, 10)
    ]
    ids = [j["job_id"] for p in pages for j in p]
    assert len(ids) == len(set(ids)) == 12
    assert [
        j["job_id"] for j in await storage.list_results_for_dashboard(limit=5, offset=0)
    ] == [j["job_id"] for j in pages[0]]


async def test_dashboard_job_name_predicates_and_distinct_names(
    setup_test_db: Path,
) -> None:
    for job_id, job_name in (
        ("job-ocp16", "ocp-4.16-e2e"),
        ("job-ocp17", "ocp-4.17-e2e"),
        ("job-storage", "storage-nightly"),
        ("job-dup", "storage-nightly"),
        ("job-noname", ""),
    ):
        await storage.save_result(
            job_id, "", "completed", {"job_name": job_name, "failures": []}
        )

    assert await storage.list_distinct_job_names() == {
        "ocp-4.16-e2e",
        "ocp-4.17-e2e",
        "storage-nightly",
    }

    async def _ids(**filters: Any) -> set[str]:
        return {
            j["job_id"]
            for j in (
                await storage.list_results_for_dashboard_filtered(limit=0, **filters)
            )["jobs"]
        }

    assert await _ids(search="ocp-4.1") == {"job-ocp16", "job-ocp17"}
    assert await _ids(search="job-storage") == {"job-storage"}
    assert await _ids(job_names={"ocp-4.16-e2e", "storage-nightly"}) == {
        "job-ocp16",
        "job-storage",
        "job-dup",
    }
    assert await _ids(exclude_job_names={"ocp-4.17-e2e"}) == {
        "job-ocp16",
        "job-storage",
        "job-dup",
        "job-noname",
    }


# --- RBAC, build_id migration, build_url, test_entries, submit ingest -------


async def test_rbac_migration_and_role_changes(temp_db_path: Path) -> None:
    assert storage.VALID_ROLES == frozenset({"viewer", "reviewer", "operator", "admin"})
    async with aiosqlite.connect(temp_db_path) as db:
        await db.execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, api_key_hash TEXT,"
            " role TEXT DEFAULT 'user', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            " last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        await db.execute(
            "INSERT INTO users (username, role) VALUES ('olduser1', 'user'), ('oldadmin1', 'admin')"
        )
        await db.commit()

    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        assert (await storage.get_user_by_username("olduser1"))["role"] == "operator"
        assert (await storage.get_user_by_username("oldadmin1"))["role"] == "admin"

        for role in ("operator", "reviewer", "viewer", "admin"):
            uname, _ = await storage.change_user_role("oldadmin1", role)
            assert (
                uname == "oldadmin1"
                and (await storage.get_user_by_username("oldadmin1"))["role"] == role
            )
        for bad in ("user", "superuser"):
            with pytest.raises(ValueError, match="Invalid role"):
                await storage.change_user_role("oldadmin1", bad)


async def test_failure_history_build_id_migration_rules_malformed_and_idempotent(
    setup_test_db: Path,
) -> None:
    cases: list[tuple[str, Any, str]] = [
        ("job-top", {"build_id": "2072319655766134784"}, "2072319655766134784"),
        ("job-params", {"request_params": {"build_id": "42"}}, "42"),
        ("job-bool", {"build_id": True}, ""),
        ("job-int", {"build_id": 123}, ""),
        ("job-mixed", {"build_id": "12ab"}, ""),
        (
            "job-prefer",
            {"build_id": "99", "request_params": {"build_id": "true"}},
            "99",
        ),
        (
            "job-fallback",
            {"build_id": True, "request_params": {"build_id": "77"}},
            "77",
        ),
        ("job-jenkins", {"build_number": 99}, ""),
        ("job-bad-json", "{not-json", ""),
    ]
    async with aiosqlite.connect(setup_test_db) as db:
        for job_id, payload, _ in cases:
            raw = payload if isinstance(payload, str) else json.dumps(payload)
            await db.execute(
                "INSERT INTO results (job_id, status, result_json) VALUES (?, 'completed', ?)",
                (job_id, raw),
            )
            await db.execute(
                "INSERT INTO failure_history (job_id, job_name, build_number, build_id, test_name, classification, error_message)"
                " VALUES (?, ?, 1, '', ?, 'CODE ISSUE', 'err')",
                (job_id, job_id, f"t-{job_id}"),
            )
        await db.commit()
        await storage._migrate_failure_history_build_id(db)
        await db.commit()

        db.row_factory = aiosqlite.Row
        for job_id, _, expected in cases:
            row = await (
                await db.execute(
                    "SELECT build_id FROM failure_history WHERE job_id = ?", (job_id,)
                )
            ).fetchone()
            assert row["build_id"] == expected, job_id

        before = db.total_changes
        await storage._migrate_failure_history_build_id(db)
        await db.commit()
        assert db.total_changes == before


async def test_update_build_url_and_with_build_url_aliases(setup_test_db: Path) -> None:
    await storage.save_result("job-url", "https://orig/1", "pending", {})
    await storage.update_build_url("job-url", "")
    assert (await storage.get_result("job-url"))["jenkins_url"] == "https://orig/1"
    await storage.update_build_url("job-url", "https://prow.example.com/view/job/42")
    assert (await storage.get_result("job-url"))[
        "jenkins_url"
    ] == "https://prow.example.com/view/job/42"

    with patch.object(storage, "logger") as mock_logger:
        await storage.update_build_url("nonexistent-id", "https://example.com")
    mock_logger.warning.assert_called_once()
    assert "no row found" in mock_logger.warning.call_args[0][0]

    assert storage.with_build_url_aliases(
        {"build_url": "javascript:alert(1)", "jenkins_url": "javascript:alert(1)"}
    ) == {"build_url": "", "jenkins_url": ""}
    assert storage.with_build_url_aliases(
        {"build_url": "https://prow/1", "jenkins_url": "https://j/1"}
    ) == {"build_url": "https://prow/1", "jenkins_url": "https://prow/1"}
    assert storage.with_build_url_aliases({"jenkins_url": "https://j/1"}) == {
        "build_url": "https://j/1",
        "jenkins_url": "https://j/1",
    }


async def test_test_entries_child_scope_replace_and_stable_ids(
    setup_test_db: Path,
) -> None:
    await storage.save_result("job-te", "https://j/1", "completed")
    await storage.save_test_entries(
        "job-te", [{"test_name": "top.pass", "duration": 0.1, "status": "passed"}]
    )
    await storage.save_test_entries(
        "job-te",
        [
            {"test_name": "c.pass", "duration": 0.2, "status": "passed"},
            {"test_name": "c.skip", "duration": 0.0, "status": "skipped"},
        ],
        child_job_name="leaf",
        child_build_number=42,
    )
    top = await storage.get_test_entries(
        "job-te", status=["passed"], child_job_name="", child_build_number=0
    )
    child = await storage.get_test_entries(
        "job-te",
        status=["passed", "skipped"],
        child_job_name="leaf",
        child_build_number=42,
    )
    assert [e["test_name"] for e in top["entries"]] == ["top.pass"]
    assert {e["test_name"] for e in child["entries"]} == {"c.pass", "c.skip"}

    await storage.save_test_entries("job-te", [])
    assert (
        await storage.get_test_entries(
            "job-te", child_job_name="", child_build_number=0
        )
    )["total"] == 0
    await storage.replace_job_test_entries("job-te", [], [])
    assert (await storage.get_test_entries("job-te"))["total"] == 0

    prior = {
        "failures": [{"id": "fail-1", "test_name": "t", "error_signature": "sig"}],
        "child_job_analyses": [
            {
                "id": "child-1",
                "job_name": "leaf",
                "build_number": 9,
                "failures": [
                    {"id": "fc-1", "test_name": "ct", "error_signature": "csig"}
                ],
            }
        ],
    }
    current = {
        "failures": [{"id": "new-f", "test_name": "t", "error_signature": "sig"}],
        "child_job_analyses": [
            {
                "id": "new-c",
                "job_name": "leaf",
                "build_number": 9,
                "failures": [
                    {"id": "new-fc", "test_name": "ct", "error_signature": "csig"}
                ],
            }
        ],
    }
    storage.copy_stable_analysis_ids(prior, current)
    assert current["failures"][0]["id"] == "fail-1"
    assert current["child_job_analyses"][0]["id"] == "child-1"
    assert current["child_job_analyses"][0]["failures"][0]["id"] == "fc-1"


@pytest.mark.parametrize("fail_fetch", [False, True])
async def test_submit_ingest_raw_success_and_fetch_error(
    setup_test_db: Path, fail_fetch: bool
) -> None:
    from rootcoz.config import Settings
    from rootcoz.main import _process_ci_source_analysis
    from rootcoz.models import FailedTest, UnifiedAnalyzeRequest
    from rootcoz.sources.base import CISourceResult

    job_id = f"submit-ingest-{int(fail_fetch)}"
    await storage.save_result(
        job_id,
        "",
        "pending",
        {"analysis_state": ANALYSIS_STATE_SUBMITTED, "job_name": "raw"},
    )
    body = UnifiedAnalyzeRequest(
        type="raw", failures=[FailedTest(test_name="t1", error_message="boom")]
    )
    fetch_kwargs: dict[str, Any] = (
        {"side_effect": RuntimeError("fetch boom")}
        if fail_fetch
        else {
            "return_value": CISourceResult(
                failures=list(body.failures),
                skip_analysis=False,
                identity={"job_name": "raw"},
            )
        }
    )
    with patch(
        "rootcoz.sources.raw_source.RawSource.fetch",
        new_callable=AsyncMock,
        **fetch_kwargs,
    ):
        await _process_ci_source_analysis(
            job_id=job_id,
            body=body,
            merged=Settings(),
            display_name="raw",
            ai_provider="",
            ai_model="",
            peer_ai_configs=None,
            tests_repo_url="",
            tests_repo_ref="",
            resolved_tests_repo_token="",
            additional_repos_list=[],
            base_url="",
            ingest_only=True,
        )
    row = await storage.get_result(job_id)
    assert (
        row is not None and row["result"]["analysis_state"] == ANALYSIS_STATE_SUBMITTED
    )
    if fail_fetch:
        assert row["status"] == "failed"
    else:
        assert row["status"] == "completed" and row["result"]["failed_count"] == 1
        assert row["result"]["failures"][0]["test_name"] == "t1"


async def test_submit_ingest_persists_pipeline_children(setup_test_db: Path) -> None:
    from rootcoz.config import Settings
    from rootcoz.main import _process_ci_source_analysis
    from rootcoz.models import (
        AnalysisDetail,
        ChildJobAnalysis,
        FailureAnalysis,
        UnifiedAnalyzeRequest,
    )
    from rootcoz.sources.base import CISourceResult

    child = ChildJobAnalysis(
        job_name="leaf",
        build_number=2,
        summary="collected",
        failures=[
            FailureAnalysis(
                test_name="pkg.test_fail", error="boom", analysis=AnalysisDetail()
            )
        ],
        failed_count=1,
    )
    source_result = CISourceResult(
        failures=[],
        child_job_infos=[("leaf", 2)],
        identity={"job_name": "pipe", "build_number": 1},
    )
    await storage.save_result(
        "submit-pipe",
        "",
        "pending",
        {"analysis_state": ANALYSIS_STATE_SUBMITTED, "job_name": "pipe"},
    )
    body = UnifiedAnalyzeRequest(
        type="jenkins",
        job_name="pipe",
        build_number=1,
        jenkins_url="https://jenkins.example.com",
    )
    with (
        patch(
            "rootcoz.sources.jenkins_source.JenkinsSource.requires_pre_fetch",
            return_value=False,
        ),
        patch(
            "rootcoz.sources.jenkins_source.JenkinsSource.fetch",
            new_callable=AsyncMock,
            return_value=source_result,
        ),
        patch(
            "rootcoz.sources.jenkins_source.JenkinsSource.analyze_children",
            new_callable=AsyncMock,
            return_value=(
                [child],
                [
                    (
                        "leaf",
                        2,
                        [
                            {
                                "test_name": "pkg.test_fail",
                                "duration": 0.5,
                                "status": "failed",
                            }
                        ],
                    )
                ],
            ),
        ) as mock_children,
    ):
        await _process_ci_source_analysis(
            job_id="submit-pipe",
            body=body,
            merged=Settings(
                jenkins_url="https://jenkins.example.com",
                jenkins_user="u",
                jenkins_password="p",
            ),
            display_name="pipe",
            ai_provider="",
            ai_model="",
            peer_ai_configs=None,
            tests_repo_url="",
            tests_repo_ref="",
            resolved_tests_repo_token="",
            additional_repos_list=[],
            base_url="",
            ingest_only=True,
        )
    assert mock_children.await_args.kwargs["ingest_only"] is True
    row = await storage.get_result("submit-pipe")
    assert (
        row["status"] == "completed"
        and row["result"]["analysis_state"] == ANALYSIS_STATE_SUBMITTED
    )
    assert (
        row["result"]["failed_count"] == 1
        and row["result"]["child_job_analyses"][0]["job_name"] == "leaf"
    )


# --- denorm columns, pre-limit test_result pagination & metadata labels -----


async def test_save_and_partial_update_status_denorm_columns_and_counts(
    setup_test_db: Path,
) -> None:
    await storage.save_result(
        "partial-counts",
        status="completed",
        result={
            "job_name": "j",
            "build_number": 9,
            "build_id": "b-9",
            "summary": "initial",
            "request_params": {"submitted_by": "alice"},
            "passed_count": 5,
            "failures": [
                {"id": "f-1", "test_name": "t1"},
                {"id": "f-2", "test_name": "t2"},
            ],
        },
    )
    await storage.update_status("partial-counts", "running", result=None)
    async with storage._connect_db() as db:
        row = await (
            await db.execute(
                "SELECT failure_count, passed_count FROM results WHERE job_id = 'partial-counts'"
            )
        ).fetchone()
        assert (row["failure_count"], row["passed_count"]) == (2, 5)

    await storage.update_status(
        "partial-counts", "failed", result={"job_name": "j", "error": "boom"}
    )
    async with storage._connect_db() as db:
        row = await (
            await db.execute(
                "SELECT job_name, build_number, build_id, submitted_by, summary, failure_ids,"
                " failure_count, passed_count FROM results WHERE job_id = 'partial-counts'"
            )
        ).fetchone()
    assert (
        row["job_name"],
        row["build_number"],
        row["build_id"],
        row["submitted_by"],
        row["summary"],
        row["failure_ids"],
    ) == (
        "j",
        9,
        "b-9",
        "alice",
        "initial",
        "f-1 f-2",
    )
    assert (row["failure_count"], row["passed_count"]) == (0, 0)
    assert (
        await storage.list_results_for_dashboard_filtered(test_result="has_failures")
    )["total"] == 0
    assert (
        await storage.list_results_for_dashboard_filtered(test_result="no_failures")
    )["total"] == 0


async def test_list_results_for_dashboard_filtered_test_result_pre_limit_pagination(
    setup_test_db: Path,
) -> None:
    for job_id, ts, payload in (
        (
            "fail-1",
            "2026-04-01 00:00:00",
            {"job_name": "a", "failures": [{"test_name": "t"}]},
        ),
        (
            "fail-2",
            "2026-04-02 00:00:00",
            {"job_name": "b", "failures": [{"test_name": "t"}]},
        ),
        (
            "pass-1",
            "2026-04-03 00:00:00",
            {"job_name": "c", "failures": [], "passed_count": 3},
        ),
        (
            "zero-1",
            "2026-04-04 00:00:00",
            {"job_name": "d", "failures": [], "passed_count": 0},
        ),
    ):
        await storage.save_result(job_id, status="completed", result=payload)
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE results SET created_at = ? WHERE job_id = ?", (ts, job_id)
            )
            await db.commit()

    p1 = await storage.list_results_for_dashboard_filtered(
        test_result="has_failures", limit=1, offset=0
    )
    p2 = await storage.list_results_for_dashboard_filtered(
        test_result="has_failures", limit=1, offset=1
    )
    assert p1["total"] == p2["total"] == 2
    assert [j["job_id"] for j in p1["jobs"]] == ["fail-2"] and [
        j["job_id"] for j in p2["jobs"]
    ] == ["fail-1"]
    assert [
        j["job_id"]
        for j in (
            await storage.list_results_for_dashboard_filtered(
                test_result="passed", limit=10
            )
        )["jobs"]
    ] == ["pass-1"]
    assert [
        j["job_id"]
        for j in (
            await storage.list_results_for_dashboard_filtered(
                test_result="no_failures", limit=10
            )
        )["jobs"]
    ] == ["zero-1", "pass-1"]


async def test_job_metadata_syncs_and_cleans_labels(setup_test_db: Path) -> None:
    await storage.set_job_metadata("sync-job", labels=["smoke", "nightly"])
    async with storage._connect_db() as db:
        labels = [
            r["label"]
            for r in await (
                await db.execute(
                    "SELECT label FROM job_metadata_labels WHERE job_name = 'sync-job' ORDER BY label"
                )
            ).fetchall()
        ]
    assert labels == ["nightly", "smoke"]
    await storage.delete_job_metadata("sync-job")
    async with storage._connect_db() as db:
        assert (
            await (
                await db.execute(
                    "SELECT COUNT(*) FROM job_metadata_labels WHERE job_name = 'sync-job'"
                )
            ).fetchone()
        )[0] == 0


# --- TestReanalysisForwardLinkPreserved (DO NOT CUT) & patch key presence ---


class TestReanalysisForwardLinkPreserved:
    """update_status and save_result must not erase concurrent forward-link updates."""

    async def test_completion_write_keeps_newer_forward_links_and_removals(
        self, setup_test_db: Path
    ) -> None:
        await storage.save_result(
            "origin-add",
            status="running",
            result={"request_params": {"ai_provider": "claude"}},
        )
        await storage.patch_result_json(
            "origin-add",
            lambda d: d["request_params"].__setitem__(
                "reanalyzed_to_job_ids", ["re-1", "re-2"]
            ),
        )
        await storage.update_status(
            "origin-add",
            "completed",
            {"summary": "done", "request_params": {"ai_provider": "claude"}},
        )
        assert (await storage.get_result("origin-add"))["result"]["request_params"][
            "reanalyzed_to_job_ids"
        ] == ["re-1", "re-2"]

        await storage.save_result(
            "origin-del",
            status="running",
            result={"request_params": {"reanalyzed_to_job_ids": ["re-1", "re-2"]}},
        )
        await storage.patch_result_json(
            "origin-del",
            lambda d: d["request_params"].__setitem__(
                "reanalyzed_to_job_ids", ["re-1"]
            ),
        )
        await storage.update_status(
            "origin-del",
            "completed",
            {
                "summary": "done",
                "request_params": {"reanalyzed_to_job_ids": ["re-1", "re-2"]},
            },
        )
        assert (await storage.get_result("origin-del"))["result"]["request_params"][
            "reanalyzed_to_job_ids"
        ] == ["re-1"]

    async def test_save_merge_and_concurrent_append_keep_both_links(
        self, setup_test_db: Path
    ) -> None:
        for job_id, concurrent in (("origin-seq", False), ("origin-race", True)):
            await storage.save_result(
                job_id,
                status="running",
                result={"request_params": {"reanalyzed_to_job_ids": ["re-1"]}},
            )
            stale = await storage.get_result(job_id)

            async def _append(jid: str = job_id) -> None:
                await asyncio.sleep(0)
                await storage.patch_result_json(
                    jid,
                    lambda d: d["request_params"]["reanalyzed_to_job_ids"].append(
                        "re-2"
                    ),
                )

            async def _save(jid: str = job_id, payload: Any = stale["result"]) -> None:
                await asyncio.sleep(0)
                await storage.save_result(jid, status="running", result=payload)

            if concurrent:
                await asyncio.gather(_save(), _append())
            else:
                await _append()
                await _save()
            assert (await storage.get_result(job_id))["result"]["request_params"][
                "reanalyzed_to_job_ids"
            ] == ["re-1", "re-2"]

    async def test_patch_skipped_when_required_job_is_missing(
        self, setup_test_db: Path
    ) -> None:
        await storage.save_result(
            "origin-guard",
            status="running",
            result={"request_params": {"reanalyzed_to_job_ids": []}},
        )
        await storage.save_result(
            "re-1", status="running", result={"request_params": {}}
        )
        await storage.patch_result_json(
            "origin-guard",
            lambda d: d["request_params"]["reanalyzed_to_job_ids"].append("re-1"),
            require_job_id="re-1",
        )
        assert (await storage.get_result("origin-guard"))["result"]["request_params"][
            "reanalyzed_to_job_ids"
        ] == ["re-1"]

        await storage.delete_job("re-1")
        await storage.patch_result_json(
            "origin-guard",
            lambda d: d["request_params"]["reanalyzed_to_job_ids"].append("re-1"),
            require_job_id="re-1",
        )
        assert (await storage.get_result("origin-guard"))["result"]["request_params"][
            "reanalyzed_to_job_ids"
        ] == ["re-1"]


async def test_patch_result_json_preserves_and_updates_denorm_columns(
    setup_test_db: Path,
) -> None:
    await storage.save_result(
        "patch-k",
        status="completed",
        result={
            "job_name": "orig",
            "build_number": 42,
            "build_id": "bid-1",
            "tags": ["old"],
        },
    )
    await storage.patch_result_json("patch-k", lambda d: d.__setitem__("tags", ["new"]))
    async with storage._connect_db() as db:
        row = await (
            await db.execute(
                "SELECT job_name, build_number, build_id, result_json FROM results WHERE job_id='patch-k'"
            )
        ).fetchone()
    assert (row["job_name"], row["build_number"], row["build_id"]) == (
        "orig",
        42,
        "bid-1",
    )
    assert storage.parse_result_json(row["result_json"])["tags"] == ["new"]

    await storage.patch_result_json(
        "patch-k", lambda d: d.__setitem__("job_name", "renamed")
    )
    async with storage._connect_db() as db:
        row = await (
            await db.execute(
                "SELECT job_name, build_number, build_id FROM results WHERE job_id='patch-k'"
            )
        ).fetchone()
    assert (row["job_name"], row["build_number"], row["build_id"]) == (
        "renamed",
        42,
        "bid-1",
    )


# --- schema/settings migrations & TestServerSettingsBatchWrite (DO NOT CUT) -


async def test_migrations_applied_includes_applied_at_on_fresh_and_legacy_db(
    tmp_path: Path,
) -> None:
    for name, create_legacy in (("fresh.db", False), ("legacy.db", True)):
        db_path = tmp_path / name
        if create_legacy:
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "CREATE TABLE _migrations_applied (key TEXT PRIMARY KEY)"
                )
                await db.commit()
        with patch.object(storage, "DB_PATH", db_path):
            await storage.init_db()
        async with aiosqlite.connect(db_path) as db:
            cols = {
                r[1]
                for r in await (
                    await db.execute("PRAGMA table_info(_migrations_applied)")
                ).fetchall()
            }
        assert {"key", "applied_at"} <= cols


async def test_jira_oauth_secret_rename_migration(tmp_path: Path) -> None:
    # 1. Copies old key, keeps old row, and does not resurrect after delete.
    db1 = tmp_path / "oauth1.db"
    await _insert_setting_before_init(db1, "jira_oauth_access_token", "enc:old")
    with patch.object(storage, "DB_PATH", db1):
        await storage.init_db()
        assert (await storage.get_server_setting("jira_oauth_client_secret"))[
            "value"
        ] == "enc:old"
        assert (await storage.get_server_setting("jira_oauth_access_token"))[
            "value"
        ] == "enc:old"
        await storage.delete_server_setting("jira_oauth_client_secret")
        await storage.init_db()
        assert await storage.get_server_setting("jira_oauth_client_secret") is None

    # 2. Existing new key wins; absent old key creates nothing.
    db2, db3 = tmp_path / "oauth2.db", tmp_path / "oauth3.db"
    await _insert_setting_before_init(db2, "jira_oauth_access_token", "enc:old")
    await _insert_setting_before_init(db2, "jira_oauth_client_secret", "enc:new")
    with patch.object(storage, "DB_PATH", db2):
        await storage.init_db()
        assert (await storage.get_server_setting("jira_oauth_client_secret"))[
            "value"
        ] == "enc:new"
    with patch.object(storage, "DB_PATH", db3):
        await storage.init_db()
        assert await storage.get_server_setting("jira_oauth_client_secret") is None


class TestServerSettingsBatchWrite:
    """Atomic multi-key server settings writes (settings import, #361)."""

    async def test_batch_write_is_atomic_on_mid_batch_failure(
        self, setup_test_db: Path
    ) -> None:
        await storage.set_server_settings_batch(
            {"ai_call_timeout": "25", "log_level": "DEBUG"}, updated_by="admin"
        )
        original_connect = storage._connect_db

        @asynccontextmanager
        async def failing_connect():
            async with original_connect() as db:
                real_execute = db.execute

                async def execute(sql, parameters=()):
                    if parameters and parameters[0] == "log_level":
                        raise RuntimeError("boom")
                    return await real_execute(sql, parameters)

                db.execute = execute
                yield db

        with (
            patch.object(storage, "_connect_db", failing_connect),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await storage.set_server_settings_batch(
                {"jenkins_url": "https://x", "log_level": "INFO"}, updated_by="admin"
            )

        settings = await storage.get_server_settings()
        assert (
            set(settings) == {"ai_call_timeout", "log_level"}
            and settings["log_level"]["value"] == "DEBUG"
        )
        async with aiosqlite.connect(setup_test_db) as db:
            row = await (
                await db.execute(
                    "SELECT COUNT(*) FROM server_settings_history WHERE key IN ('jenkins_url', 'log_level') AND value = 'INFO'"
                )
            ).fetchone()
        assert row == (0,)


async def test_jira_url_per_method_split_migration(tmp_path: Path) -> None:
    db1 = tmp_path / "split1.db"
    await _insert_setting_before_init(db1, "jira_url", "https://jira.example.com")
    await _insert_setting_before_init(db1, "jira_ssl_verify", "false")
    with patch.object(storage, "DB_PATH", db1):
        await storage.init_db()
        for k in ("jira_cloud_url", "jira_server_url", "jira_url"):
            assert (await storage.get_server_setting(k))[
                "value"
            ] == "https://jira.example.com"
        for k in (
            "jira_oauth_ssl_verify",
            "jira_cloud_ssl_verify",
            "jira_server_ssl_verify",
            "jira_ssl_verify",
        ):
            assert (await storage.get_server_setting(k))["value"] == "false"
        await storage.delete_server_setting("jira_cloud_url")
        await storage.init_db()
        assert await storage.get_server_setting("jira_cloud_url") is None

    db2, db3 = tmp_path / "split2.db", tmp_path / "split3.db"
    for k, v in (
        ("jira_url", "https://shared"),
        ("jira_cloud_url", "https://cloud"),
        ("jira_server_url", "https://server"),
        ("jira_ssl_verify", "true"),
        ("jira_server_ssl_verify", "false"),
    ):
        await _insert_setting_before_init(db2, k, v)
    with patch.object(storage, "DB_PATH", db2):
        await storage.init_db()
        assert (await storage.get_server_setting("jira_cloud_url"))[
            "value"
        ] == "https://cloud"
        assert (await storage.get_server_setting("jira_server_url"))[
            "value"
        ] == "https://server"
        assert (await storage.get_server_setting("jira_oauth_ssl_verify"))[
            "value"
        ] == "true"
        assert (await storage.get_server_setting("jira_server_ssl_verify"))[
            "value"
        ] == "false"

    with patch.object(storage, "DB_PATH", db3):
        await storage.init_db()
        for k in (
            "jira_cloud_url",
            "jira_server_url",
            "jira_oauth_ssl_verify",
            "jira_cloud_ssl_verify",
            "jira_server_ssl_verify",
        ):
            assert await storage.get_server_setting(k) is None


# --- TestUnreadableResultJson (trimmed, deduped vs test_storage_compression) -


def _one_failure_result(
    job_name: str,
    *,
    pattern: str | None = None,
    classification: str = "PRODUCT BUG",
    children: list[dict[str, Any]] | None = None,
) -> str:
    analysis: dict[str, Any] = {"classification": classification, "details": "..."}
    if pattern is not None:
        analysis["pattern"] = pattern
    return json.dumps(
        {
            "job_name": job_name,
            "build_number": 1,
            "build_id": "",
            "failures": [
                {
                    "test_name": f"{job_name}.test_a",
                    "error": "boom",
                    "error_signature": f"sig-{job_name}",
                    "analysis": analysis,
                }
            ],
            "child_job_analyses": children or [],
        }
    )


async def _insert_completed_result(
    db_path: Path, job_id: str, result_json: str | bytes
) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO results (job_id, build_url, status, result_json) VALUES (?, 'https://j/1', 'completed', ?)",
            (job_id, result_json),
        )
        await db.commit()


async def _seed_mirrored_override(
    db_path: Path, job_id: str, classification: str = "CODE ISSUE"
) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO failure_history (job_id, job_name, build_number, test_name, classification, error_message, analyzed_at)"
            " VALUES (?, ?, 1, ?, ?, 'e', datetime('now'))",
            (job_id, job_id, f"{job_id}.test_a", classification),
        )
        await db.execute(
            "INSERT INTO test_classifications (test_name, job_name, classification, created_by, job_id)"
            " VALUES (?, ?, ?, 'user', ?)",
            (f"{job_id}.test_a", job_id, classification, job_id),
        )
        await db.commit()


async def _fh_row_ids(db_path: Path) -> dict[str, list[int]]:
    async with aiosqlite.connect(db_path) as db:
        rows: dict[str, list[int]] = {}
        for jid, rid in await (
            await db.execute(
                "SELECT job_id, id FROM failure_history ORDER BY job_id, id"
            )
        ).fetchall():
            rows.setdefault(jid, []).append(rid)
        return rows


class TestUnreadableResultJson:
    """Unreadable result_json degrades cleanly on startup/migrations without swallowing real bugs."""

    async def test_init_db_and_backfill_survive_unreadable_rows_and_propagate_bugs(
        self, temp_db_path: Path, storage_logs: Any
    ) -> None:
        storage._undecodable_result_ids.clear()
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await _insert_completed_result(temp_db_path, "frame-1", _DAMAGED_FRAME)
            await _insert_completed_result(temp_db_path, "corrupt-1", b"not json")
            await _insert_completed_result(
                temp_db_path, "good-1", _one_failure_result("job-1")
            )

            await storage.init_db()  # must not raise
            assert (await storage.get_result("frame-1"))["result"] is None
            assert storage.undecodable_result_count() == 1

            async with aiosqlite.connect(temp_db_path) as db:
                fh_jobs = {
                    r[0]
                    for r in await (
                        await db.execute("SELECT DISTINCT job_id FROM failure_history")
                    ).fetchall()
                }
                raw = (
                    await (
                        await db.execute(
                            "SELECT result_json FROM results WHERE job_id='frame-1'"
                        )
                    ).fetchone()
                )[0]
            assert fh_jobs == {"good-1"} and raw == _DAMAGED_FRAME

            # Genuine parse bug is not swallowed.
            await _insert_completed_result(
                temp_db_path, "good-2", _one_failure_result("job-2")
            )
            with (
                patch.object(
                    storage, "parse_result_json", side_effect=ValueError("genuine bug")
                ),
                pytest.raises(ValueError, match="genuine bug"),
            ):
                await storage.backfill_failure_history()

    @pytest.mark.parametrize(
        ("blob", "expected_status", "expect_completed_at"),
        [
            pytest.param(_DAMAGED_FRAME, "failed", True, id="damaged-frame-failed"),
            pytest.param(
                b"\xff\xfe\x00newer",
                "waiting",
                False,
                id="newer-encoding-stays-waiting",
            ),
        ],
    )
    async def test_waiting_job_unreadable_damaged_vs_newer_encoding(
        self,
        setup_test_db: Path,
        blob: bytes,
        expected_status: str,
        expect_completed_at: bool,
    ) -> None:
        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json) VALUES ('w-u', 'http://j/1', 'waiting', ?)",
                (blob,),
            )
            await db.commit()
        waiting, recovered = await storage.mark_stale_results_failed()
        assert waiting == [] and recovered == []
        async with aiosqlite.connect(setup_test_db) as db:
            status, error, completed_at, raw = await (
                await db.execute(
                    "SELECT status, error, completed_at, result_json FROM results WHERE job_id='w-u'"
                )
            ).fetchone()
        assert status == expected_status and raw == blob
        assert (completed_at is not None) is expect_completed_at
        if expected_status == "failed":
            assert (
                "truncated or corrupt" in error and error != storage.RESTART_ERROR_MSG
            )
        else:
            assert error == ""

    async def test_restore_ai_and_pattern_migrations_retry_and_settle_once(
        self, temp_db_path: Path
    ) -> None:
        ai_key, pat_key = "restore_ai_classifications_v1", "backfill_pattern_axis_v1"
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            for jid, payload in (
                ("equal-1", _one_failure_result("equal-1")),
                ("equal-new", _one_failure_result("equal-new", pattern="NEW")),
            ):
                await _insert_completed_result(temp_db_path, jid, payload)
                await _seed_mirrored_override(
                    temp_db_path, jid, classification="PRODUCT BUG"
                )
            await _insert_completed_result(temp_db_path, "frame-1", _DAMAGED_FRAME)
            await _seed_mirrored_override(
                temp_db_path, "frame-1", classification="REGRESSION"
            )
            async with aiosqlite.connect(temp_db_path) as db:
                await db.execute(
                    "DELETE FROM _migrations_applied WHERE key IN (?, ?)",
                    (ai_key, pat_key),
                )
                await db.commit()
            storage._undecodable_result_ids.clear()
            ids_before = await _fh_row_ids(temp_db_path)

            # Boot 1 repairs readable rows; frame-1 stays deferred so neither gate key records.
            await storage.init_db()
            ids_1 = await _fh_row_ids(temp_db_path)
            assert (
                ids_1["equal-1"] != ids_before["equal-1"]
                and ids_1["equal-new"] != ids_before["equal-new"]
            )
            assert storage.undecodable_result_count() == 1

            # Boots 2 & 3 do not rewrite settled rows while frame-1 remains undecodable.
            for _ in range(2):
                await storage.init_db()
                assert await _fh_row_ids(temp_db_path) == ids_1
            async with aiosqlite.connect(temp_db_path) as db:
                applied = {
                    r[0]
                    for r in await (
                        await db.execute(
                            "SELECT key FROM _migrations_applied WHERE key IN (?, ?)",
                            (ai_key, pat_key),
                        )
                    ).fetchall()
                }
            assert applied == set()

            # Once frame-1 becomes readable, the next boot restores it and records both keys.
            async with aiosqlite.connect(temp_db_path) as db:
                await db.execute(
                    "UPDATE results SET result_json = ? WHERE job_id = 'frame-1'",
                    (_one_failure_result("frame-1"),),
                )
                await db.commit()
            storage._undecodable_result_ids.clear()
            await storage.init_db()
            async with aiosqlite.connect(temp_db_path) as db:
                applied = {
                    r[0]
                    for r in await (
                        await db.execute(
                            "SELECT key FROM _migrations_applied WHERE key IN (?, ?)",
                            (ai_key, pat_key),
                        )
                    ).fetchall()
                }
                cls = (
                    await (
                        await db.execute(
                            "SELECT classification FROM failure_history WHERE job_id='frame-1'"
                        )
                    ).fetchone()
                )[0]
            assert applied == {ai_key, pat_key} and cls == "PRODUCT BUG"

    async def test_history_disagrees_with_payload_columns_and_pattern_markers(
        self, setup_test_db: Path
    ) -> None:
        differing: dict[str, Any] = {
            "job_name": "other",
            "build_number": 7,
            "build_id": "9",
            "test_name": "job-a.test_b",
            "error_message": "diff",
            "error_signature": "sig-o",
            "error_signature_v2": "sig2-o",
            "classification": "CODE ISSUE",
            "pattern": "REGRESSION",
            "child_job_name": "child",
            "child_build_number": 7,
        }
        payload = json.loads(_one_failure_result("job-a"))
        for col in storage._HISTORY_COMPARED_COLUMNS:
            await storage.populate_failure_history("job-a", payload)
            assert (
                await storage._history_disagrees_with_payload("job-a", payload) is False
            )
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    f"UPDATE failure_history SET {col} = ? WHERE job_id = 'job-a'",
                    (differing[col],),
                )
                await db.commit()
            assert (
                await storage._history_disagrees_with_payload("job-a", payload) is True
            )

        # Pattern marker equivalence when classified vs non-equivalence when classification is empty.
        await storage.populate_failure_history(
            "marker-a", json.loads(_one_failure_result("marker-a"))
        )
        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "UPDATE failure_history SET pattern = 'NEW' WHERE job_id = 'marker-a'"
            )
            await db.commit()
        assert (
            await storage._history_disagrees_with_payload(
                "marker-a", json.loads(_one_failure_result("marker-a"))
            )
            is False
        )

        blank = json.loads(_one_failure_result("blank-job", classification=""))
        await storage.populate_failure_history("blank-job", blank)
        async with aiosqlite.connect(setup_test_db) as db:
            await db.execute(
                "UPDATE failure_history SET classification = '', pattern = 'NEW' WHERE job_id = 'blank-job'"
            )
            await db.commit()
        assert await storage._history_disagrees_with_payload("blank-job", blank) is True


# --- stale retry, db pin, deletion spec & bulk delete guards (DO NOT CUT) ---


class TestStaleRetryStartsFromTheCallersPayload:
    """A stale retry must not re-write what a newer stored payload dropped."""

    async def test_retry_does_not_carry_a_field_the_newer_payload_dropped(
        self, setup_test_db: Path, monkeypatch
    ) -> None:
        await storage.save_result(
            "job-retry",
            status="running",
            result={"summary": "older", "progress_phase": "cloning"},
        )
        real_guard, attempts = storage._begin_guarded_write, 0

        async def _lose_first(db: Any, job_id: str, expect: Any) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts > 1:
                return await real_guard(db, job_id, expect)
            async with storage._connect_db() as rival:
                await rival.execute(
                    "UPDATE results SET result_json = ? WHERE job_id = ?",
                    (json.dumps({"summary": "newer"}), job_id),
                )
                await rival.commit()
            return False

        monkeypatch.setattr(storage, "_begin_guarded_write", _lose_first)
        payload: dict[str, Any] = {"summary": "final"}
        assert (
            await storage.update_status("job-retry", "completed", payload)
            and attempts == 2
        )
        stored = await storage.get_result("job-retry")
        assert (
            "progress_phase" not in stored["result"] and "progress_phase" not in payload
        )


async def test_pin_db_path_without_a_path_keeps_the_inherited_pin(
    tmp_path: Path,
) -> None:
    started_on, moved_to = tmp_path / "started-on.db", tmp_path / "moved-to.db"
    storage.pin_db_path(started_on)
    with patch.object(storage, "DB_PATH", moved_to):
        storage.pin_db_path()
        assert storage.current_db_path() == started_on


async def test_delete_job_rows_removes_tracked_in_links(setup_test_db: Path) -> None:
    await storage.save_result("job-til", status="completed", result={"summary": "s"})
    await storage.add_tracked_in_link(
        "job-til", "t1", "https://tracker.example.com/1", tracked_type="jira"
    )
    assert await storage.delete_job("job-til") is True
    async with storage._connect_db() as db:
        assert (
            await (
                await db.execute(
                    "SELECT COUNT(*) FROM tracked_in_links WHERE job_id = 'job-til'"
                )
            ).fetchone()
        )[0] == 0


async def test_every_job_scoped_table_is_in_the_deletion_spec(
    setup_test_db: Path,
) -> None:
    allowed = {"results"}
    exempt = {
        "mention_reads",
        "ai_session_sources",
        "job_metadata",
        "job_metadata_labels",
    }
    async with storage._connect_db() as db:
        tables = [
            r[0]
            for r in await (
                await db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
        ]
        job_scoped = {
            t
            for t in tables
            if any(
                col[1] == "job_id"
                for col in await (
                    await db.execute(f"PRAGMA table_info({t})")
                ).fetchall()
            )
        }
    spec = {table for table, _ in storage._JOB_SCOPED_DELETES}
    assert not (job_scoped - spec - allowed - exempt), (
        f"missing: {job_scoped - spec - allowed - exempt}"
    )
    assert not (spec - set(tables)), f"stale: {spec - set(tables)}"


@pytest.mark.parametrize(
    ("status", "kwargs", "expect_deleted", "expect_reason"),
    [
        pytest.param(
            "running",
            {"require_ended": True},
            False,
            "not ended",
            id="require-ended-skips-running",
        ),
        pytest.param("running", {}, True, None, id="default-deletes-running"),
        pytest.param(
            "completed",
            {"is_protected": lambda jid: jid == "job-g"},
            False,
            "busy",
            id="is-protected-skips",
        ),
    ],
)
async def test_delete_jobs_bulk_guards(
    setup_test_db: Path,
    status: str,
    kwargs: dict[str, Any],
    expect_deleted: bool,
    expect_reason: str | None,
) -> None:
    await storage.save_result("job-g", status=status, result={"a": 1})
    result = await storage.delete_jobs_bulk(["job-g"], **kwargs)
    if expect_deleted:
        assert (
            result["deleted"] == ["job-g"] and await storage.get_result("job-g") is None
        )
    else:
        assert result["deleted"] == [] and result["failed"] == [
            {"job_id": "job-g", "reason": expect_reason}
        ]
        assert await storage.get_result("job-g") is not None


# --- TestResumableAnalysisQueue & TestPendingSurvivesShutdown (DO NOT CUT) --


class TestResumableAnalysisQueue:
    """``pending`` is resumable, so a queued analysis survives a restart (#544)."""

    async def test_the_resume_list_is_oldest_first_and_carries_its_state(
        self, setup_test_db: Path
    ) -> None:
        stamps = {
            "oldest": "2026-01-01 09:00:00",
            "middle": "2026-01-01 10:00:00",
            "newest": "2026-01-01 11:00:00",
        }
        for job_id in ("newest", "middle", "oldest"):
            await storage.save_result(
                job_id,
                "http://ci/1",
                "pending",
                {"job_name": job_id, "request_params": {"type": "raw"}},
            )
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    "UPDATE results SET created_at = ? WHERE job_id = ?",
                    (stamps[job_id], job_id),
                )
                await db.commit()
        await storage.save_result("live", "http://ci/2", "running")

        resumable, recovered = await storage.mark_stale_results_failed()
        assert [j["job_id"] for j in resumable] == ["oldest", "middle", "newest"]
        assert recovered == [{"job_id": "live", "previous_status": "running"}]
        assert (
            resumable[0]["status"],
            resumable[0]["analysis_state"],
            resumable[0]["analysis_started_at"],
        ) == ("pending", "analyzed", None)
        assert (await storage.get_result("live"))["status"] == "failed"

    async def test_a_waiting_row_still_needs_its_build_number(
        self, setup_test_db: Path
    ) -> None:
        await storage.save_result(
            "w-nobuild",
            "http://ci/1",
            "waiting",
            {"job_name": "j", "request_params": {"type": "raw"}},
        )
        resumable, _ = await storage.mark_stale_results_failed()
        assert (
            resumable == []
            and (await storage.get_result("w-nobuild"))["status"] == "failed"
        )


class TestPendingSurvivesShutdown:
    """A job still queued at SIGTERM is resumed, not failed (#544, #458)."""

    async def test_a_pending_row_is_not_marked_failed_for_restart(
        self, setup_test_db: Path
    ) -> None:
        await storage.save_result(
            "queued",
            "",
            "pending",
            {"job_name": "q", "request_params": {"type": "raw"}},
        )
        await storage.save_result("live", "", "running")
        assert await storage.mark_jobs_failed_for_restart(["queued", "live"]) == [
            "live"
        ]
        assert (await storage.get_result("queued"))["status"] == "pending"
        live = await storage.get_result("live")
        assert live["status"] == "failed" and live["error"] == storage.RESTART_ERROR_MSG


# --- username validation (#607) & user lifecycle isolation (#603, #619) -----


class TestUsernameValidationIssue607:
    @pytest.mark.parametrize("username", ["alice_1", "alice.1", "alice-1", "ALICE.1"])
    def test_valid_usernames_accepted(self, username: str) -> None:
        storage._validate_username(username)

    @pytest.mark.parametrize("username", ["alice..1", "a..b", "alice...1", "ALICE..1"])
    def test_consecutive_dots_rejected(self, username: str) -> None:
        with pytest.raises(ValueError, match="Consecutive dots"):
            storage._validate_username(username)


class TestUserLifecycleIsolation:
    """Account deletion purge (#603) and disabled-account completion gates (#619)."""

    async def test_delete_user_purges_username_scoped_state_and_preserves_server_presets(
        self, setup_test_db: Path
    ) -> None:
        await storage.create_user("alice", role="operator")
        await storage.create_user("bob", role="operator")
        await storage.add_chat_message(
            "job-1", "user", "ALICE_PRIVATE", username="alice"
        )
        await storage.add_chat_message(
            "__admin_chat__", "assistant", "ALICE_ADMIN", username="alice"
        )
        await storage.add_chat_message("job-1", "user", "BOB_PRIVATE", username="bob")
        await storage.create_filter_preset(
            "alice", "dashboard", "user", "AlicePrivate", {"q": "secret"}
        )
        await storage.create_filter_preset(
            "alice", "dashboard", "server", "SharedServer", {"q": "shared"}
        )
        await storage.create_filter_preset(
            "bob", "dashboard", "user", "BobPrivate", {"q": "bob"}
        )
        await storage.save_push_subscription(
            "alice", "https://push.example.com/alice", "k1", "a1"
        )
        await storage.save_push_subscription(
            "bob", "https://push.example.com/bob", "k2", "a2"
        )
        await storage.mark_mentions_read("alice", [101, 102])
        await storage.mark_mentions_read("bob", [101])

        assert await storage.delete_user("alice") is True
        await storage.create_user("alice", role="reviewer")
        assert await storage.get_chat_messages("job-1", username="alice") == []
        assert await storage.get_chat_messages("__admin_chat__", username="alice") == []
        assert [
            (p["scope"], p["name"])
            for p in await storage.list_filter_presets("alice", "dashboard")
        ] == [("server", "SharedServer")]
        assert await storage.get_push_subscriptions_for_users(["alice"]) == []

        async with storage._connect_db() as db:
            alice_reads = await (
                await db.execute(
                    "SELECT comment_id FROM mention_reads WHERE username = 'alice'"
                )
            ).fetchall()
            bob_reads = await (
                await db.execute(
                    "SELECT comment_id FROM mention_reads WHERE username = 'bob'"
                )
            ).fetchall()
        assert alice_reads == [] and [r["comment_id"] for r in bob_reads] == [101]
        assert [
            m["content"]
            for m in await storage.get_chat_messages("job-1", username="bob")
        ] == ["BOB_PRIVATE"]
        assert {
            (p["scope"], p["name"])
            for p in await storage.list_filter_presets("bob", "dashboard")
        } == {
            ("user", "BobPrivate"),
            ("server", "SharedServer"),
        }
        assert len(await storage.get_push_subscriptions_for_users(["bob"])) == 1

    async def test_complete_chat_message_blocks_disabled_user_and_admin(
        self, setup_test_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ENABLE_FREE_MODELS", "true")
        from rootcoz.config import clear_settings_cache

        clear_settings_cache()
        try:
            await storage.create_user(
                "alice", role="reviewer", can_use_server_providers=True
            )
            await storage.create_user("freebie", role="reviewer")
            await storage.create_admin_user("boss", can_use_server_providers=True)
            await storage.create_admin_user("backup-admin")
            await storage.update_user_ai_credential("alice", "openai", "sk-key-1")
            gen = await storage.get_user_ai_credential_generation("alice", "openai")
            await storage.set_free_ai_models([("openai", "gpt-free")], "admin")

            _, p_uk = await storage.add_chat_message_pair(
                "job-uk", "q", username="alice"
            )
            _, p_un = await storage.add_chat_message_pair(
                "job-un", "q", username="alice"
            )
            _, p_sv = await storage.add_chat_message_pair(
                "job-sv", "q", username="alice"
            )
            _, p_fr = await storage.add_chat_message_pair(
                "job-fr", "q", username="freebie"
            )
            _, p_adm = await storage.add_chat_message_pair(
                "__admin_chat__", "q", username="boss"
            )
            _, p_boot = await storage.add_chat_message_pair(
                "__admin_chat__", "q", username="admin"
            )

            for u in ("alice", "freebie", "boss"):
                assert (await storage.set_user_disabled(u, True))["refused"] is None

            for msg_id, model, sid, cgen, srv in (
                (p_uk, "gpt-4o", "s1", gen, False),
                (p_un, "gpt-4o", "s2", None, False),
                (p_sv, "gpt-4o", "s3", None, True),
                (p_fr, "gpt-free", "s4", None, True),
                (p_adm, "gpt-4o", "s5", None, True),
            ):
                assert not await storage.complete_chat_message_if_generation(
                    msg_id,
                    content="reply",
                    ai_provider="openai",
                    ai_model=model,
                    session_id=sid,
                    credential_generation=cgen,
                    server_source=srv,
                )

            assert await storage.complete_chat_message_if_generation(
                p_boot,
                content="bootstrap-ok",
                ai_provider="openai",
                ai_model="gpt-4o",
                session_id="s6",
                credential_generation=None,
                server_source=True,
            )
            await storage.set_user_disabled("boss", False)
            assert await storage.complete_chat_message_if_generation(
                p_adm,
                content="boss-ok",
                ai_provider="openai",
                ai_model="gpt-4o",
                session_id="s5",
                credential_generation=None,
                server_source=True,
            )
            _, p_sso = await storage.add_chat_message_pair(
                "job-1", "q", username="sso-guest"
            )
            assert await storage.complete_chat_message_if_generation(
                p_sso,
                content="sso-ok",
                ai_provider="openai",
                ai_model="gpt-4o",
                session_id="s7",
                credential_generation=None,
                server_source=False,
            )
        finally:
            clear_settings_cache()


# --- push subscriptions (folded from test_storage_push.py) ------------------


class TestPushSubscriptions:
    """Push subscription CRUD, cap enforcement, stale cleanup, and user exclusion (#603)."""

    async def test_save_upsert_and_multiple_subscriptions(
        self, setup_test_db: Path
    ) -> None:
        for u in ("alice", "bob"):
            await storage.track_user(u)
        ep_shared = "https://push.example.com/sub/shared"
        await storage.save_push_subscription(
            "alice",
            ep_shared,
            p256dh_key="old-key",  # pragma: allowlist secret  # gitleaks:allow
            auth_key="old-auth",  # pragma: allowlist secret  # gitleaks:allow
        )
        await storage.save_push_subscription(
            "bob",
            ep_shared,
            p256dh_key="new-key",  # pragma: allowlist secret  # gitleaks:allow
            auth_key="new-auth",  # pragma: allowlist secret  # gitleaks:allow
        )
        assert await storage.get_push_subscriptions_for_users(["alice"]) == []
        bob_subs = await storage.get_push_subscriptions_for_users(["bob"])
        assert len(bob_subs) == 1 and bob_subs[0]["p256dh_key"] == "new-key"

        await storage.save_push_subscription(
            "alice", "https://push.example.com/a1", "k1", "a1"
        )
        await storage.save_push_subscription(
            "alice", "https://push.example.com/a2", "k2", "a2"
        )
        assert len(await storage.get_push_subscriptions_for_users(["alice"])) == 2

    async def test_delete_push_subscription_owner_missing_and_wrong_user(
        self, setup_test_db: Path
    ) -> None:
        for u in ("alice", "bob"):
            await storage.track_user(u)
        ep = "https://push.example.com/sub/alice-owned"
        await storage.save_push_subscription("alice", ep, "k", "a")
        assert (
            await storage.delete_push_subscription(
                "https://push.example.com/none", "alice"
            )
            is False
        )
        assert await storage.delete_push_subscription(ep, "bob") is False
        assert len(await storage.get_push_subscriptions_for_users(["alice"])) == 1
        assert await storage.delete_push_subscription(ep, "alice") is True
        assert await storage.get_push_subscriptions_for_users(["alice"]) == []

    async def test_subscription_limit_evicts_oldest(self, setup_test_db: Path) -> None:
        await storage.track_user("alice")
        limit = storage.MAX_PUSH_SUBSCRIPTIONS_PER_USER
        for i in range(limit + 1):
            await storage.save_push_subscription(
                "alice", f"https://push.example.com/sub/alice-{i}", f"k-{i}", f"a-{i}"
            )
        subs = await storage.get_push_subscriptions_for_users(["alice"])
        endpoints = {s["endpoint"] for s in subs}
        assert len(subs) == limit
        assert "https://push.example.com/sub/alice-0" not in endpoints
        assert f"https://push.example.com/sub/alice-{limit}" in endpoints

    async def test_get_subscriptions_excludes_deleted_disabled_pending_and_rejected_users(
        self, setup_test_db: Path
    ) -> None:
        """Deleted, disabled, pending, and rejected users never receive push (#603)."""
        await storage.track_user("alice")
        await storage.create_user("disabled-u", role="reviewer", status="active")
        await storage.set_user_disabled("disabled-u", True)
        await storage.create_user("pending-u", role="reviewer", status="pending")
        await storage.create_user("rejected-u", role="reviewer", status="rejected")
        names = [
            "alice",
            "admin",
            "deleted-ghost",
            "disabled-u",
            "pending-u",
            "rejected-u",
        ]
        for name in names:
            await storage.save_push_subscription(
                name, f"https://push.example.com/{name}", "k", "a"
            )

        assert await storage.get_push_subscriptions_for_users([]) == []
        assert await storage.get_push_subscriptions_for_users(["nobody"]) == []
        subs = await storage.get_push_subscriptions_for_users(names)
        assert {s["username"] for s in subs} == {"alice", "admin"}

    async def test_delete_stale_push_subscriptions_removes_and_empty_noop(
        self, setup_test_db: Path
    ) -> None:
        for u in ("alice", "bob", "carol"):
            await storage.track_user(u)
        ep1, ep2, ep3 = (
            "https://push.example.com/s1",
            "https://push.example.com/s2",
            "https://push.example.com/v",
        )
        await storage.save_push_subscription("alice", ep1, "k1", "a1")
        await storage.save_push_subscription("bob", ep2, "k2", "a2")
        await storage.save_push_subscription("carol", ep3, "k3", "a3")

        await storage.delete_stale_push_subscriptions([])
        assert (
            len(
                await storage.get_push_subscriptions_for_users(
                    ["alice", "bob", "carol"]
                )
            )
            == 3
        )
        await storage.delete_stale_push_subscriptions([ep1, ep2])
        subs = await storage.get_push_subscriptions_for_users(["alice", "bob", "carol"])
        assert [s["username"] for s in subs] == ["carol"]


class TestUserTokensGitlabBinding:
    """Single-query token read and unbound gitlab_token warning in storage."""

    @pytest.mark.asyncio
    async def test_get_user_tokens_with_gitlab_state_and_unbound_warning(
        self, setup_test_db: Path, storage_logs: pytest.LogCaptureFixture
    ) -> None:
        await storage.create_user("gl-warn-user", role="reviewer", status="active")
        secret = (
            "glpat-unbound-secret-xyz"  # pragma: allowlist secret  # gitleaks:allow
        )

        # Saving non-empty gitlab_token without gitlab_token_url warns without leaking secret.
        await storage.save_user_tokens(
            "gl-warn-user",
            github_token="ghp_test_tok",  # pragma: allowlist secret
            gitlab_token=secret,
        )
        assert any(
            r.levelno == logging.WARNING
            and "without gitlab_token_url" in r.getMessage()
            and secret not in r.getMessage()
            for r in storage_logs.records
        )

        tokens, bound_url, unreadable = await storage.get_user_tokens_with_gitlab_state(
            "gl-warn-user"
        )
        assert tokens["github_token"] == "ghp_test_tok"
        assert tokens["gitlab_token"] == secret
        assert bound_url == ""
        assert unreadable is False

        # Saving with a binding URL or clearing emits no warning.
        storage_logs.clear()
        await storage.save_user_tokens(
            "gl-warn-user",
            gitlab_token=secret,
            gitlab_token_url="https://gitlab.example.com",
        )
        await storage.save_user_tokens("gl-warn-user", gitlab_token="")
        assert not [
            r
            for r in storage_logs.records
            if "without gitlab_token_url" in r.getMessage()
        ]

        # Unknown user returns empty tokens, empty URL, and unreadable=False.
        (
            missing_tokens,
            missing_url,
            missing_unreadable,
        ) = await storage.get_user_tokens_with_gitlab_state("no-such-user")
        assert all(v == "" for v in missing_tokens.values())
        assert missing_url == ""
        assert missing_unreadable is False

    @pytest.mark.asyncio
    async def test_unreadable_gitlab_token_enc_never_returns_ciphertext(
        self, setup_test_db: Path
    ) -> None:
        from cryptography.fernet import Fernet

        from rootcoz.encryption import _ENCRYPTED_PREFIX

        username = "gl-unreadable-user"
        await storage.create_user(username, role="reviewer", status="active")
        await storage.save_user_tokens(
            username,
            github_token="ghp_intact_tok",  # pragma: allowlist secret
            gitlab_token="glpat-initial",  # pragma: allowlist secret  # gitleaks:allow
            gitlab_token_url="https://gitlab.example.com",
        )
        rotated_secret = (
            b"glpat-rotated-key-secret"  # pragma: allowlist secret  # gitleaks:allow
        )
        other_cipher = (
            _ENCRYPTED_PREFIX
            + Fernet(Fernet.generate_key()).encrypt(rotated_secret).decode()
        )
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE users SET gitlab_token_enc = ?, gitlab_token_url = ? WHERE username = ?",
                (other_cipher, "https://gitlab.example.com", username),
            )
            await db.commit()

        (
            tokens,
            bound_url,
            unreadable,
        ) = await storage.get_user_tokens_with_gitlab_state(username)
        assert tokens["github_token"] == "ghp_intact_tok"
        assert tokens["gitlab_token"] == ""
        assert bound_url == "https://gitlab.example.com"
        assert unreadable is True

        # Other token helpers never leak raw ciphertext either.
        assert (await storage.get_user_tokens(username))["gitlab_token"] == ""
        assert await storage.get_user_gitlab_token_state(username) == (
            "",
            "https://gitlab.example.com",
            True,
        )

        # Missing user returns unreadable=False.
        _, _, missing_unreadable = await storage.get_user_tokens_with_gitlab_state(
            "no-such-user"
        )
        assert missing_unreadable is False
