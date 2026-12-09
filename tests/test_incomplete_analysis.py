"""Tests for surfacing failures with no usable classification (issue #397)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest
from fastapi.testclient import TestClient

from rootcoz import storage
from rootcoz.result_fields import RESULT_FIELD_PATHS
from tests.conftest import make_app_client

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN_KEY}"}


def _failure(
    test_name: str,
    *,
    classification: str = "",
    analysis_error: str = "",
    analysis: Any = None,
) -> dict[str, Any]:
    failure: dict[str, Any] = {
        "id": f"id-{test_name}",
        "test_name": test_name,
        "error": "boom",
        "analysis": (
            {"classification": classification, "details": "d"}
            if analysis is None
            else analysis
        ),
    }
    if analysis_error:
        failure["analysis_error"] = analysis_error
    return failure


def _result_payload(failures: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "job_id": "job-1",
        "job_name": "example-job",
        "build_number": 7,
        "status": "completed",
        "summary": "done",
        "failures": failures,
        **extra,
    }


async def _seed_result(
    job_id: str,
    failures: list[dict[str, Any]],
    *,
    build_url: str | None = None,
    **extra: Any,
) -> None:
    await storage.save_result(
        job_id=job_id,
        build_url=f"https://ci.example.com/job/example-job/{job_id}/"
        if build_url is None
        else build_url,
        status="completed",
        result=_result_payload(failures, **extra),
    )


def _get_json(client: TestClient, path: str, **params: Any) -> Any:
    resp = client.get(path, params=params or None, headers=_ADMIN_HEADERS)
    assert resp.status_code == 200
    return resp.json()


@pytest.fixture
def _init_db(temp_db_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(storage, "DB_PATH", temp_db_path)
    asyncio.run(storage.init_db())
    yield


@pytest.fixture
def client(_init_db, temp_db_path: Path):
    yield from make_app_client(temp_db_path)


_NESTED_CHILD_PAYLOAD = _result_payload(
    [_failure("t1", classification="CODE ISSUE")],
    child_job_analyses=[
        {
            "job_name": "child",
            "build_number": 1,
            "failures": [_failure("t2")],
            "failed_children": [
                {"job_name": "leaf", "build_number": 2, "failures": [_failure("t3")]}
            ],
        }
    ],
)
_CHILD_BUILD5_PAYLOAD = _result_payload(
    [],
    child_job_analyses=[
        {"job_name": "child", "build_number": 5, "failures": [_failure("t1")]}
    ],
)


@pytest.mark.parametrize(
    ("payload", "overrides", "expected"),
    [
        (_result_payload([_failure("t1")]), None, ["t1"]),
        (
            _result_payload([_failure("t1", analysis_error="no usable analysis")]),
            None,
            ["t1"],
        ),
        (_result_payload([_failure("t1", classification="PRODUCT BUG")]), None, []),
        (
            _result_payload([_failure("t1", analysis="free text analysis")]),
            None,
            ["t1"],
        ),
        (_NESTED_CHILD_PAYLOAD, None, ["t2", "t3"]),
        (
            _result_payload(
                [_failure("t1"), _failure("t2")], analysis_state="submitted"
            ),
            None,
            [],
        ),
        (
            _result_payload(
                [_failure("t1", classification="CODE ISSUE")], analysis_state="analyzed"
            ),
            None,
            [],
        ),
        (_CHILD_BUILD5_PAYLOAD, {("t1", "child", 0): "CODE ISSUE"}, []),
    ],
    ids=[
        "empty",
        "analysis-error-only",
        "classified",
        "legacy-string",
        "nested-children",
        "submitted-skipped",
        "analyzed-classified",
        "build-zero-wildcard-override",
    ],
)
def test_incomplete_failures_predicate(
    payload: dict[str, Any],
    overrides: dict[tuple[str, str, int], str] | None,
    expected: list[str],
) -> None:
    assert storage.incomplete_failures(payload, overrides) == expected


def test_effective_override_exact_then_wildcard_rule() -> None:
    """Shared override lookup (#399): exact build wins; build-0 wildcard applies to concrete builds."""
    assert (
        storage.effective_override({("t1", "child", 0): "CODE ISSUE"}, "t1", "child", 5)
        == "CODE ISSUE"
    )
    assert (
        storage.effective_override(
            {("t1", "child", 5): "PRODUCT BUG", ("t1", "child", 0): "CODE ISSUE"},
            "t1",
            "child",
            5,
        )
        == "PRODUCT BUG"
    )
    assert storage.effective_override(None, "t1", "child", 5) == ""
    assert storage.effective_override({}, "t1", "child", 0) == ""
    assert (
        storage.effective_override(
            {("t1", "child", 5): "PRODUCT BUG"}, "t1", "child", 0
        )
        == ""
    )


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([("CODE ISSUE", 0)], "CODE ISSUE"),
        ([("CODE ISSUE", 0), ("PRODUCT BUG", 5)], "PRODUCT BUG"),
    ],
    ids=["build-zero-wildcard", "exact-build-wins"],
)
async def test_report_wildcard_and_exact_child_override(
    client: TestClient, temp_db_path: Path, rows: list[tuple[str, int]], expected: str
) -> None:
    await _seed_result(
        "job-1",
        [],
        child_job_analyses=[
            {"job_name": "child", "build_number": 5, "failures": [_failure("t1")]}
        ],
    )
    async with aiosqlite.connect(temp_db_path) as db:
        await db.executemany(
            "INSERT INTO test_classifications "
            "(job_id, test_name, job_name, classification, visible, child_build_number) "
            "VALUES ('job-1', 't1', 'child', ?, 1, ?)",
            rows,
        )
        await db.commit()

    result = _get_json(client, "/results/job-1")["result"]
    assert (
        result["child_job_analyses"][0]["failures"][0]["analysis"]["classification"]
        == expected
    )
    assert result["incomplete_count"] == 0


async def test_incomplete_counts_surface_across_result_dashboard_and_listing(
    client: TestClient,
) -> None:
    assert "result.incomplete_count" in RESULT_FIELD_PATHS
    await _seed_result(
        "job-bad", [_failure("t1"), _failure("t2", classification="CODE ISSUE")]
    )
    await _seed_result("job-good", [_failure("t3", classification="CODE ISSUE")])

    assert _get_json(client, "/results/job-bad")["result"]["incomplete_count"] == 1
    assert _get_json(client, "/results/job-bad", fields="result.incomplete_count") == {
        "result": {"incomplete_count": 1}
    }

    rows = {r["job_id"]: r for r in _get_json(client, "/api/dashboard")}
    assert rows["job-bad"]["incomplete_count"] == 1
    assert "incomplete_count" not in rows["job-good"]

    body = _get_json(client, "/api/results/incomplete")
    assert body["truncated"] is False
    assert [j["job_id"] for j in body["jobs"]] == ["job-bad"]
    assert body["jobs"][0]["job_name"] == "example-job"
    assert body["jobs"][0]["build_number"] == 7
    assert body["jobs"][0]["incomplete_count"] == 1
    assert body["jobs"][0]["test_names"] == ["t1"]


async def test_page_opens_one_extra_query_for_all_jobs(_init_db) -> None:
    """A page of unclassified jobs opens one overrides query, not one per job."""
    for i in range(3):
        await _seed_result(f"job-{i}", [_failure(f"t{i}")])

    real_connect = storage._connect_db
    connections = 0

    def counting_connect():
        nonlocal connections
        connections += 1
        return real_connect()

    with patch.object(storage, "_connect_db", counting_connect):
        rows = await storage.list_results_for_dashboard(limit=10)

    assert [row["incomplete_count"] for row in rows] == [1, 1, 1]
    assert connections == 2


async def test_only_unclassified_jobs_are_queried(_init_db) -> None:
    """Overrides are queried only for jobs with an unclassified failure."""
    await _seed_result("job-bad", [_failure("t1")], build_url="")
    await _seed_result(
        "job-good", [_failure("t2", classification="CODE ISSUE")], build_url=""
    )
    seen: list[list[str]] = []
    real_lookup = storage.get_effective_classifications_bulk

    async def _recording_lookup(job_ids: list[str]):
        seen.append(list(job_ids))
        return await real_lookup(job_ids)

    with patch.object(storage, "get_effective_classifications_bulk", _recording_lookup):
        rows = await storage.list_results_for_dashboard(limit=10)
        filtered = await storage.list_results_for_dashboard_filtered(limit=10)

    assert {r["job_id"] for r in rows} == {"job-bad", "job-good"}
    assert {r["job_id"] for r in filtered["jobs"]} == {"job-bad", "job-good"}
    assert [sorted(ids) for ids in seen] == [["job-bad"], ["job-bad"]]


@pytest.mark.parametrize(
    ("state", "failure", "expected"),
    [
        ("submitted", _failure("t1"), 0),
        (
            "analyzed",
            _failure("t1", analysis_error="model returned no usable analysis"),
            1,
        ),
    ],
    ids=["submitted", "fruitless-analyzed"],
)
async def test_submitted_vs_fruitless_analyzed_across_endpoints(
    client: TestClient, state: str, failure: dict[str, Any], expected: int
) -> None:
    await _seed_result("job-1", [failure], analysis_state=state)

    assert _get_json(client, "/results/job-1")["result"]["incomplete_count"] == expected
    row = {r["job_id"]: r for r in _get_json(client, "/api/dashboard")}["job-1"]
    assert row["analysis_state"] == state
    assert (
        (row.get("incomplete_count") == expected)
        if expected
        else ("incomplete_count" not in row)
    )
    assert [
        j["job_id"] for j in _get_json(client, "/api/results/incomplete")["jobs"]
    ] == (["job-1"] if expected else [])


async def test_bulk_overrides_lookup_is_chunked(_init_db, temp_db_path: Path) -> None:
    """Chunked lookups return all ids and handle >32,766 ids without SQLite error."""
    job_ids = [f"job-{i}" for i in range(5)]
    async with aiosqlite.connect(temp_db_path) as db:
        await db.executemany(
            "INSERT INTO test_classifications (job_id, test_name, classification, visible) "
            "VALUES (?, ?, ?, 1)",
            [(job_id, "t1", "CODE ISSUE") for job_id in job_ids],
        )
        await db.commit()

    with patch.object(storage, "_JOB_ID_QUERY_CHUNK", 2):
        overrides = await storage.get_effective_classifications_bulk(job_ids)
    assert set(overrides) == set(job_ids)
    assert overrides["job-4"] == {("t1", "", 0): "CODE ISSUE"}
    assert (
        await storage.get_effective_classifications_bulk(
            [f"bulk-{i}" for i in range(40000)]
        )
        == {}
    )


async def test_listing_limit_validation_and_truncation(client: TestClient) -> None:
    """limit=0 is rejected; oversized limits clamp; cut listings report truncated."""
    for job_id in ("job-a", "job-b", "job-c"):
        await _seed_result(job_id, [_failure(f"t-{job_id}")])

    assert (
        client.get(
            "/api/results/incomplete", params={"limit": 0}, headers=_ADMIN_HEADERS
        ).status_code
        == 422
    )
    unclamped = _get_json(
        client,
        "/api/results/incomplete",
        limit=storage.MAX_INCOMPLETE_LIST_LIMIT + 1000,
    )
    assert {j["job_id"] for j in unclamped["jobs"]} == {"job-a", "job-b", "job-c"}
    assert unclamped["truncated"] is False

    cut = _get_json(client, "/api/results/incomplete", limit=2)
    assert len(cut["jobs"]) == 2
    assert cut["truncated"] is True
    assert cut["scanned"] >= 2


async def test_the_cap_is_applied_not_just_accepted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin the clamp: without it an oversized limit returns every match."""
    for job_id in ("job-a", "job-b", "job-c"):
        await _seed_result(job_id, [_failure(f"t-{job_id}")])
    monkeypatch.setattr("rootcoz.main.MAX_INCOMPLETE_LIST_LIMIT", 2)

    body = _get_json(client, "/api/results/incomplete", limit=100)
    assert len(body["jobs"]) == 2
    assert body["truncated"] is True


async def test_override_clears_incompleteness_across_all_endpoints(
    client: TestClient,
) -> None:
    """A reviewer override clears incompleteness on /results, /dashboard, and /incomplete."""
    await _seed_result("job-1", [_failure("t1")])
    assert _get_json(client, "/results/job-1")["result"]["incomplete_count"] == 1

    await storage.override_classification(
        job_id="job-1", test_name="t1", classification="CODE ISSUE", username="alice"
    )
    assert _get_json(client, "/results/job-1")["result"]["incomplete_count"] == 0
    rows = {r["job_id"]: r for r in _get_json(client, "/api/dashboard")}
    assert "incomplete_count" not in rows["job-1"]
    assert _get_json(client, "/api/results/incomplete")["jobs"] == []


@pytest.mark.parametrize(
    ("failure", "classification", "expected_details"),
    [
        (_failure("t1", analysis_error="no usable classification"), "PRODUCT BUG", "d"),
        (
            _failure("t1", analysis="free text legacy analysis"),
            "CODE ISSUE",
            "free text legacy analysis",
        ),
    ],
    ids=["analysis-error", "legacy-plain-text"],
)
async def test_override_clears_analysis_error_and_legacy_text(
    client: TestClient,
    failure: dict[str, Any],
    classification: str,
    expected_details: str,
) -> None:
    await _seed_result("job-1", [failure])
    await storage.override_classification(
        job_id="job-1", test_name="t1", classification=classification, username="alice"
    )
    result = _get_json(client, "/results/job-1")["result"]
    assert result["incomplete_count"] == 0
    assert result["failures"][0]["analysis"]["classification"] == classification
    assert result["failures"][0]["analysis"]["details"] == expected_details
    assert _get_json(client, "/api/results/incomplete")["jobs"] == []


async def test_one_undecodable_row_does_not_break_the_listing(
    client: TestClient, temp_db_path: Path
) -> None:
    """A result written by a newer build must not abort the whole scan."""
    await _seed_result("job-0", [_failure("t0")])
    async with aiosqlite.connect(temp_db_path) as db:
        await db.execute(
            "INSERT INTO results (job_id, build_url, status, result_json) "
            "VALUES (?, ?, 'completed', ?)",
            (
                "job-newer-build",
                "https://ci.example.com/job/example-job/9/",
                b"\x28\xb5\x2f\xfd\x00\x01\x02\x03rest-of-frame",
            ),
        )
        await db.commit()

    assert [
        j["job_id"] for j in _get_json(client, "/api/results/incomplete")["jobs"]
    ] == ["job-0"]


@pytest.mark.parametrize(
    ("seed_count", "batch", "max_rows", "limit", "expected_by", "max_visited"),
    [(8, 3, None, 1, "limit", 4), (20, 2, 3, 500, "scan_ceiling", 5)],
    ids=["limit", "scan-ceiling"],
)
async def test_listing_scan_stops_at_bound(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    seed_count: int,
    batch: int,
    max_rows: int | None,
    limit: int,
    expected_by: str,
    max_visited: int,
) -> None:
    for i in range(seed_count):
        await _seed_result(f"job-{i}", [_failure(f"t{i}")])
    monkeypatch.setattr(storage, "_INCOMPLETE_SCAN_BATCH", batch)
    if max_rows is not None:
        monkeypatch.setattr(storage, "_INCOMPLETE_SCAN_MAX_ROWS", max_rows)

    visited: list[str] = []
    real_parse = storage.parse_result_json

    def _counting(raw: str, **kwargs: Any) -> dict[str, Any] | None:
        visited.append(str(kwargs.get("job_id", "")))
        return real_parse(raw, **kwargs)

    monkeypatch.setattr(storage, "parse_result_json", _counting)

    body = _get_json(client, "/api/results/incomplete", limit=limit)
    assert body["truncated"] is True
    assert body["truncated_by"] == expected_by
    if expected_by == "limit":
        assert len(body["jobs"]) == 1
    assert len(body["jobs"]) < seed_count
    assert len(visited) <= max_visited


async def test_no_truncation_when_the_listing_ends_at_the_bound(
    _init_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing whose last match is the bound has no next page (#399)."""
    for i in range(3):
        await _seed_result(f"job-{i}", [_failure(f"t{i}")])

    exact_limit = await storage.list_incomplete_analyses(limit=3)
    assert (
        len(exact_limit["jobs"]),
        exact_limit["truncated"],
        exact_limit["truncated_by"],
    ) == (
        3,
        False,
        None,
    )
    monkeypatch.setattr(storage, "_INCOMPLETE_SCAN_MAX_ROWS", 3)
    exact_ceiling = await storage.list_incomplete_analyses(limit=500)
    assert (
        len(exact_ceiling["jobs"]),
        exact_ceiling["truncated"],
        exact_ceiling["truncated_by"],
    ) == (3, False, None)


async def test_override_lookups_are_batched(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One chunked lookup for the batch, never one query per job."""
    for i in range(3):
        await _seed_result(f"job-{i}", [_failure(f"t{i}")])

    async def _per_job_query(_job_id: str):
        raise AssertionError("listing must not query overrides per job")

    monkeypatch.setattr(storage, "get_all_effective_classifications", _per_job_query)
    jobs = _get_json(client, "/api/results/incomplete")["jobs"]
    assert {j["job_id"] for j in jobs} == {"job-0", "job-1", "job-2"}


async def test_unclassified_group_still_explains_itself(_init_db) -> None:
    """The per-group path must not drop the reason the outer one keeps."""
    from rootcoz.engine.core import AnalysisIncompleteError
    from rootcoz.main import _run_per_group_analysis
    from rootcoz.models import FailedTest, is_failed_analysis

    reason = "AI analysis incomplete: response has no usable classification"
    with patch(
        "rootcoz.main.analyze_failure_group",
        new_callable=AsyncMock,
        side_effect=AnalysisIncompleteError(reason, error_signature="sig"),
    ):
        analyses = await _run_per_group_analysis(
            groups={"sig": [FailedTest(test_name="t1", error_message="boom")]},
            console_context="",
            repo_path=None,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="job-1",
            additional_repos=None,
            max_concurrent_ai_calls=1,
            auth_header="",
        )
    assert len(analyses) == 1
    assert analyses[0].analysis.classification == ""
    assert analyses[0].analysis_error == reason
    assert is_failed_analysis(analyses[0])


@pytest.mark.parametrize(
    ("classification", "analysis_error", "expected_failed"),
    [
        ("", "AI analysis incomplete: no usable classification", True),
        ("CODE ISSUE", "stale reason that must not win", False),
    ],
    ids=["error-only-is-failed", "classified-is-not-failed"],
)
def test_is_failed_analysis_predicate(
    classification: str, analysis_error: str, expected_failed: bool
) -> None:
    from rootcoz.models import AnalysisDetail, FailureAnalysis, is_failed_analysis

    failure = FailureAnalysis(
        test_name="t1",
        error="boom",
        analysis=AnalysisDetail(classification=classification),
        analysis_error=analysis_error,
    )
    assert is_failed_analysis(failure) is expected_failed
