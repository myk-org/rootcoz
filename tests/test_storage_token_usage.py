"""Tests for storage token usage functions."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from rootcoz import storage
from rootcoz.models import AnalysisResult, FailureAnalysis
from rootcoz.token_tracking import (
    attach_failure_usage,
    build_token_usage_summary,
    child_usage_scope,
    failure_group_usage,
    reanalysis_usage_scope,
    record_ai_usage,
)


@pytest.fixture
def _storage(temp_db_path):
    """Initialize DB and patch storage.DB_PATH for the test."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield


def _usage_ns(
    input_tokens: int, cost_usd: float | None = 0.05, output_tokens: int = 1
) -> SimpleNamespace:
    return SimpleNamespace(
        provider="claude",
        model="test",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=cost_usd,
        duration_ms=10,
    )


async def _seed_primary(
    job_id: str,
    input_tokens: int,
    *,
    error_signature: str = "same",
    child_job_name: str = "",
    child_build_number: int = 0,
    cost_usd: float | None = None,
) -> None:
    await storage.record_token_usage(
        job_id,
        "claude",
        "test",
        "primary",
        input_tokens=input_tokens,
        cost_usd=cost_usd,
        error_signature=error_signature,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
    )


async def _seed_summary_records() -> None:
    for kwargs in (
        {
            "job_id": "job-1",
            "ai_provider": "claude",
            "ai_model": "opus-4",
            "call_type": "analysis",
            "input_tokens": 100,
            "output_tokens": 50,
            "cost_usd": 0.05,
            "duration_ms": 1000,
        },
        {
            "job_id": "job-2",
            "ai_provider": "gemini",
            "ai_model": "2.5-pro",
            "call_type": "peer_review",
            "input_tokens": 200,
            "output_tokens": 80,
            "cost_usd": 0.03,
            "duration_ms": 800,
        },
        {
            "job_id": "job-1",
            "ai_provider": "claude",
            "ai_model": "opus-4",
            "call_type": "jira_filter",
            "input_tokens": 50,
            "output_tokens": 20,
            "cost_usd": 0.01,
            "duration_ms": 300,
        },
    ):
        await storage.record_token_usage(**kwargs)


# --- attribution, child scoping & reanalysis --------------------------------


@pytest.mark.asyncio
async def test_group_usage_correlates_concurrent_primary_calls_only(_storage) -> None:
    async def call(signature: str, tokens: int) -> None:
        with failure_group_usage("group-job", signature):
            await asyncio.sleep(0)
            await record_ai_usage(
                "group-job",
                SimpleNamespace(
                    success=True, usage=_usage_ns(tokens, tokens / 100), text="ok"
                ),
                "primary",
                prompt_chars=tokens,
            )
            await storage.record_token_usage(
                "group-job",
                "claude",
                "test",
                "agent_routing",
                input_tokens=300,
                cost_usd=3,
            )

    await asyncio.gather(call("a", 10), call("b", 20))
    records = await storage.get_token_usage_for_job("group-job")
    assert sorted(
        (r["call_type"], r["error_signature"]) for r in records if r["prompt_chars"]
    ) == [
        ("primary", "a"),
        ("primary", "b"),
    ]
    assert all(
        r["error_signature"] == "" for r in records if r["call_type"] == "agent_routing"
    )

    result = AnalysisResult(
        job_id="group-job", status="completed", summary="ok"
    ).model_dump(mode="json")
    result["failures"] = [
        FailureAnalysis(
            test_name=n, error="oops", analysis="ok", error_signature=sig
        ).model_dump(mode="json")
        for n, sig in (("one", "a"), ("two", "a"), ("three", "b"), ("old", "c"))
    ]
    await storage.save_result("group-job", status="completed", result=result)
    saved = (await storage.get_result("group-job"))["result"]
    assert [
        f["token_usage"]["total_calls"] if f["token_usage"] else None
        for f in saved["failures"]
    ] == [1, 1, 1, None]
    assert saved["token_usage"]["total_calls"] == len(records)
    assert saved["token_usage"]["total_cost_usd"] == pytest.approx(6.3)
    assert saved["failures"][0]["token_usage"]["total_cost_usd"] == pytest.approx(0.1)
    assert saved["failures"][2]["token_usage"]["total_cost_usd"] == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_child_failures_share_group_usage_and_stale_values_are_cleared(
    _storage,
) -> None:
    await _seed_primary("child", 7, cost_usd=0.07)
    child = {
        "failures": [
            {"error_signature": "same", "token_usage": {"total_calls": 999}},
            {"error_signature": "other", "token_usage": {"total_calls": 999}},
        ],
        "failed_children": [{"failures": [{"error_signature": "same"}]}],
    }
    await storage.save_result(
        "child", status="completed", result={"child_job_analyses": [child]}
    )
    saved_child = (await storage.get_result("child"))["result"]["child_job_analyses"][0]
    assert saved_child["failures"][0]["token_usage"]["total_calls"] == 1
    assert saved_child["failures"][1]["token_usage"] is None
    assert (
        saved_child["failed_children"][0]["failures"][0]["token_usage"][
            "total_cost_usd"
        ]
        == 0.07
    )


@pytest.mark.asyncio
async def test_legacy_primary_usage_is_not_attributed(_storage) -> None:
    result = AnalysisResult(
        job_id="legacy",
        status="completed",
        summary="ok",
        failures=[
            FailureAnalysis(
                test_name="old", error="error", analysis="ok", error_signature="a"
            )
        ],
    ).model_dump(mode="json")
    await storage.record_token_usage(
        "legacy", "claude", "test", "primary", cost_usd=2, input_tokens=10
    )
    await storage.save_result("legacy", status="completed", result=result)
    saved = (await storage.get_result("legacy"))["result"]
    assert saved["failures"][0]["token_usage"] is None
    assert saved["token_usage"]["total_cost_usd"] == 2


@pytest.mark.asyncio
async def test_child_usage_is_scoped_by_child_build_and_signature(_storage) -> None:
    async def record(name: str, build: int) -> None:
        with child_usage_scope(name, build), failure_group_usage("pipeline", "same"):
            await asyncio.sleep(0)
            await record_ai_usage(
                "pipeline",
                SimpleNamespace(success=True, usage=_usage_ns(5, 0.05), text="ok"),
                "primary",
            )

    await asyncio.gather(record("alpha", 1), record("beta", 1), record("alpha", 2))
    records = await storage.get_token_usage_for_job("pipeline")
    assert {(r["child_job_name"], r["child_build_number"]) for r in records} == {
        ("alpha", 1),
        ("beta", 1),
        ("alpha", 2),
    }
    result = {
        "failures": [{"error_signature": "same"}],
        "child_job_analyses": [
            {
                "job_name": n,
                "build_number": b,
                "failures": [{"error_signature": "same"}, {"error_signature": "same"}],
            }
            for n, b in (("alpha", 1), ("beta", 1), ("alpha", 2))
        ],
    }
    await storage.save_result("pipeline", status="completed", result=result)
    saved = (await storage.get_result("pipeline"))["result"]
    assert saved["failures"][0]["token_usage"] is None
    for child in saved["child_job_analyses"]:
        assert [f["token_usage"]["total_calls"] for f in child["failures"]] == [1, 1]
    assert saved["token_usage"]["total_calls"] == 3

    # Pure-function check: shared signature usage for child "a" never leaks into child "b".
    in_mem = {
        "child_job_analyses": [
            {
                "job_name": "a",
                "build_number": 1,
                "failures": [{"error_signature": "same"}],
            },
            {
                "job_name": "b",
                "build_number": 1,
                "failures": [{"error_signature": "same"}],
            },
        ]
    }
    attach_failure_usage(
        in_mem,
        [
            {
                "call_type": "primary",
                "error_signature": "same",
                "child_job_name": "a",
                "child_build_number": 1,
                "ai_provider": "test",
                "ai_model": "test",
                "input_tokens": 2,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 2,
                "cost_usd": None,
                "duration_ms": None,
            }
        ],
    )
    assert (
        in_mem["child_job_analyses"][0]["failures"][0]["token_usage"]["total_calls"]
        == 1
    )
    assert in_mem["child_job_analyses"][1]["failures"][0]["token_usage"] is None


@pytest.mark.asyncio
async def test_reanalysis_replaces_only_target_card_usage_and_keeps_job_totals(
    _storage,
) -> None:
    await _seed_primary(
        "pipeline", 10, cost_usd=0.1, child_job_name="child", child_build_number=1
    )
    result = {
        "failures": [{"id": "parent-id", "error_signature": "same"}],
        "child_job_analyses": [
            {
                "job_name": "child",
                "build_number": 1,
                "failures": [
                    {
                        "id": "changed",
                        "error_signature": "same",
                        "previous_analyses": [{"analysis": "old"}],
                    },
                    {"id": "untouched", "error_signature": "same"},
                ],
            }
        ],
    }
    attempts = []
    for tokens in (20, 30):
        with (
            child_usage_scope("child", 1),
            reanalysis_usage_scope("changed") as attempt,
            failure_group_usage("pipeline", "same"),
        ):
            await record_ai_usage(
                "pipeline",
                SimpleNamespace(
                    success=True,
                    usage=_usage_ns(tokens, 0.2, output_tokens=0),
                    text="ok",
                ),
                "primary",
            )
            attempts.append(attempt)

    assert attempts[0] != attempts[1]
    records = await storage.get_token_usage_for_job("pipeline")
    assert [
        (r["call_type"], r["child_job_name"], r["child_build_number"]) for r in records
    ] == [
        ("primary", "child", 1),
        ("reanalysis", "child", 1),
        ("reanalysis", "child", 1),
    ]
    result["child_job_analyses"][0]["failures"][0]["usage_attempt"] = attempts[1]
    await storage.save_result("pipeline", status="completed", result=result)
    saved = (await storage.get_result("pipeline"))["result"]
    child_failures = saved["child_job_analyses"][0]["failures"]
    assert saved["failures"][0]["token_usage"] is None
    assert (
        child_failures[0]["token_usage"]["total_input_tokens"] == 30
        and child_failures[0]["token_usage"]["total_calls"] == 1
    )
    assert child_failures[1]["token_usage"]["total_input_tokens"] == 10
    assert (
        saved["token_usage"]["total_input_tokens"] == 60
        and saved["token_usage"]["total_calls"] == 3
    )


@pytest.mark.asyncio
async def test_failed_reanalysis_keeps_prior_card_usage(_storage) -> None:
    await _seed_primary("job", 10, error_signature="signature")
    with reanalysis_usage_scope("failure-id") as attempt:
        await storage.record_token_usage(
            "job",
            "claude",
            "test",
            "reanalysis",
            input_tokens=30,
            error_signature="signature",
            failure_id="failure-id",
            usage_attempt=attempt,
        )
    await storage.save_result(
        "job",
        status="completed",
        result={"failures": [{"id": "failure-id", "error_signature": "signature"}]},
    )
    saved = (await storage.get_result("job"))["result"]
    assert saved["failures"][0]["token_usage"]["total_input_tokens"] == 10
    assert saved["token_usage"]["total_input_tokens"] == 40


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "job_id",
        "seeds",
        "result_payload",
        "expected_top",
        "expected_child",
        "expected_total",
    ),
    [
        pytest.param(
            "legacy-mixed",
            [("", 0, 10), ("runner", 7, 20), ("", 0, 30)],
            {
                "failures": [
                    {
                        "id": "top",
                        "error_signature": "same",
                        "token_usage": {"total_input_tokens": 999},
                    },
                    {"id": "sibling", "error_signature": "same"},
                ],
                "child_job_analyses": [
                    {
                        "job_name": "runner",
                        "build_number": 7,
                        "failures": [
                            {
                                "id": "old",
                                "error_signature": "same",
                                "previous_analyses": [
                                    {
                                        "analysis": "old",
                                        "token_usage": {"total_input_tokens": 20},
                                    }
                                ],
                            },
                            {"id": "child-sibling", "error_signature": "same"},
                        ],
                    }
                ],
            },
            [None, None],
            [20, 20],
            60,
            id="mixed-primary-withholds-top",
        ),
        pytest.param(
            "failed-legacy",
            [("", 0, 10), ("", 0, 20)],
            {"failures": [{"id": "original", "error_signature": "same"}]},
            [None],
            None,
            30,
            id="failed-legacy-retry",
        ),
        pytest.param(
            "scoped-history",
            [("", 0, 10), ("runner", 7, 17)],
            {
                "failures": [
                    {
                        "error_signature": "same",
                        "previous_analyses": [{"analysis": "old"}],
                    }
                ],
                "child_job_analyses": [
                    {
                        "job_name": "runner",
                        "build_number": 7,
                        "failures": [{"error_signature": "same"}],
                    }
                ],
            },
            [None],
            [17],
            27,
            id="top-history-keeps-child",
        ),
        pytest.param(
            "child-history",
            [("", 0, 20), ("runner", 7, 17)],
            {
                "failures": [{"error_signature": "same"}],
                "child_job_analyses": [
                    {
                        "job_name": "runner",
                        "build_number": 7,
                        "failures": [
                            {
                                "error_signature": "same",
                                "previous_analyses": [{"analysis": "older"}],
                            }
                        ],
                    }
                ],
            },
            [None],
            [17],
            37,
            id="child-history-contaminates-unscoped-top-only",
        ),
    ],
)
async def test_legacy_reanalysis_attribution_scoping(
    _storage,
    job_id,
    seeds,
    result_payload,
    expected_top,
    expected_child,
    expected_total,
) -> None:
    for child_name, child_build, tokens in seeds:
        await _seed_primary(
            job_id, tokens, child_job_name=child_name, child_build_number=child_build
        )
    await storage.save_result(job_id, status="completed", result=result_payload)
    saved = (await storage.get_result(job_id))["result"]
    assert [f["token_usage"] for f in saved["failures"]] == expected_top
    if expected_child is not None:
        assert [
            f["token_usage"]["total_input_tokens"]
            for f in saved["child_job_analyses"][0]["failures"]
        ] == expected_child
    assert saved["token_usage"]["total_input_tokens"] == expected_total
    assert saved["token_usage"]["total_calls"] == len(seeds)


@pytest.mark.asyncio
async def test_archived_snapshots_survive_and_are_not_rewritten_on_read(
    _storage,
) -> None:
    for job_id, failure in (
        (
            "archived-known",
            {
                "error_signature": "same",
                "previous_analyses": [
                    {"analysis": "old", "token_usage": {"total_input_tokens": 4}}
                ],
            },
        ),
        (
            "archived-mixed",
            {
                "id": "existing-id",
                "error_signature": "same",
                "usage_attempt": "modern",
                "previous_analyses": [
                    {"analysis": "old", "token_usage": {"total_input_tokens": 30}}
                ],
            },
        ),
    ):
        for tokens in (10, 20):
            await _seed_primary(job_id, tokens)
        await storage.save_result(
            job_id, status="completed", result={"failures": [failure]}
        )

    saved_known = (await storage.get_result("archived-known"))["result"]
    assert saved_known["failures"][0]["token_usage"] is None
    assert (
        saved_known["failures"][0]["previous_analyses"][0]["token_usage"][
            "total_input_tokens"
        ]
        == 4
    )

    async with storage._connect_db() as db:
        before = (
            await (
                await db.execute(
                    "SELECT result_json FROM results WHERE job_id = ?",
                    ("archived-mixed",),
                )
            ).fetchone()
        )["result_json"]
    saved_mixed = (await storage.get_result("archived-mixed"))["result"]
    assert (
        saved_mixed["failures"][0]["previous_analyses"][0]["token_usage"][
            "total_input_tokens"
        ]
        == 30
    )
    async with storage._connect_db() as db:
        after = (
            await (
                await db.execute(
                    "SELECT result_json FROM results WHERE job_id = ?",
                    ("archived-mixed",),
                )
            ).fetchone()
        )["result_json"]
    assert after == before


# --- CRUD, credential_source & snapshot isolation ---------------------------


@pytest.mark.asyncio
async def test_record_and_get_token_usage_crud(_storage) -> None:
    record_id = await storage.record_token_usage(
        job_id="job-a",
        ai_provider="gemini",
        ai_model="2.5-pro",
        call_type="peer_review",
        input_tokens=200,
        output_tokens=80,
        cache_read_tokens=15,
        cache_write_tokens=3,
        cost_usd=0.03,
        duration_ms=800,
        prompt_chars=1000,
        response_chars=400,
    )
    assert isinstance(record_id, str) and len(record_id) == 36
    await storage.record_token_usage(
        job_id="job-a",
        ai_provider="claude",
        ai_model="opus",
        call_type="analysis",
        input_tokens=100,
        output_tokens=50,
    )
    await storage.record_token_usage(
        job_id="job-b",
        ai_provider="claude",
        ai_model="opus",
        call_type="analysis",
        input_tokens=300,
        output_tokens=150,
    )

    records_a = await storage.get_token_usage_for_job("job-a")
    assert len(records_a) == 2 and all(r["job_id"] == "job-a" for r in records_a)
    rec = next(r for r in records_a if r["call_type"] == "peer_review")
    assert (
        rec["ai_provider"],
        rec["ai_model"],
        rec["input_tokens"],
        rec["output_tokens"],
    ) == ("gemini", "2.5-pro", 200, 80)
    assert (
        rec["cache_read_tokens"],
        rec["cache_write_tokens"],
        rec["total_tokens"],
    ) == (15, 3, 280)
    assert rec["cost_usd"] == pytest.approx(0.03)
    assert (rec["duration_ms"], rec["prompt_chars"], rec["response_chars"]) == (
        800,
        1000,
        400,
    )

    assert (await storage.get_token_usage_for_job("job-b"))[0]["total_tokens"] == 450
    assert await storage.get_token_usage_for_job("nonexistent-job") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        ([], None),
        (["user"], "user"),
        (["server"], "server"),
        (["user", "server"], "mixed"),
        (["user", "server", "unknown"], "mixed"),
        (["user", "unknown"], "unknown"),
        (["server", "unknown"], "unknown"),
        (["unknown"], "unknown"),
        ([""], "unknown"),
        (["unexpected"], "unknown"),
    ],
)
async def test_job_totals_credential_source(_storage, sources, expected) -> None:
    for source in sources:
        await storage.record_token_usage(
            "credential-job", "gemini", "test", "analysis", credential_source=source
        )
    totals = await storage.get_job_token_usage_totals("credential-job")
    if expected is None:
        assert totals is None
    else:
        assert totals is not None and totals["credential_source"] == expected
        detailed = await build_token_usage_summary("credential-job")
        assert detailed is not None and detailed.credential_source == expected


@pytest.mark.asyncio
async def test_detailed_usage_keeps_snapshot_during_concurrent_insert(_storage) -> None:
    await storage.record_token_usage(
        job_id="snapshot",
        ai_provider="gemini",
        ai_model="test",
        call_type="analysis",
        input_tokens=3,
        output_tokens=1,
    )
    original = storage._get_job_token_usage_totals

    async def insert_after_totals(db, job_id):
        totals = await original(db, job_id)
        await storage.record_token_usage(
            job_id="snapshot",
            ai_provider="gemini",
            ai_model="test",
            call_type="analysis",
            input_tokens=10,
            output_tokens=2,
        )
        return totals

    with patch.object(storage, "_get_job_token_usage_totals", insert_after_totals):
        summary = await build_token_usage_summary("snapshot")
    assert summary is not None and summary.total_calls == len(summary.calls) == 1
    assert summary.total_tokens == sum(c.total_tokens for c in summary.calls) == 4
    assert len(await storage.get_token_usage_for_job("snapshot")) == 2


# --- summary aggregations, pricing floor vs free zero, filters, dashboard ---


@pytest.mark.asyncio
async def test_summary_empty_and_populated_totals(_storage) -> None:
    empty = await storage.get_token_usage_summary()
    assert (
        empty["total_calls"],
        empty["total_input_tokens"],
        empty["total_cost_usd"],
    ) == (0, 0, 0)

    await _seed_summary_records()
    summary = await storage.get_token_usage_summary()
    assert (
        summary["total_calls"] == 3
        and summary["total_input_tokens"] == 350
        and summary["total_output_tokens"] == 150
    )
    assert summary["total_cost_usd"] == pytest.approx(0.09)
    assert summary["breakdown"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seed_base", "cost_usd", "exp_cost", "exp_priced", "exp_calls", "exp_partial"),
    [
        pytest.param(False, None, 0.0, 0, 1, 1, id="unknown-only-is-floor"),
        pytest.param(True, None, 0.09, 3, 4, 1, id="mixed-keeps-known-spend"),
        pytest.param(False, 0.0, 0.0, 1, 1, 0, id="free-model-is-complete-zero"),
        pytest.param(False, 0.02, 0.02, 1, 1, 0, id="complete-priced-not-partial"),
    ],
)
async def test_unknown_cost_floor_vs_free_model_zero(
    _storage, seed_base, cost_usd, exp_cost, exp_priced, exp_calls, exp_partial
) -> None:
    """Missing price (None) reports a floor (cost_partial=1); free model (0.0) is complete (cost_partial=0)."""
    if seed_base:
        await _seed_summary_records()
    await storage.record_token_usage(
        job_id="job-cost",
        ai_provider="gemini",
        ai_model="test-model",
        call_type="analysis",
        input_tokens=100,
        output_tokens=50,
        cost_usd=cost_usd,
        duration_ms=1000,
    )
    summary = await storage.get_token_usage_summary()
    assert summary["total_cost_usd"] == pytest.approx(exp_cost)
    assert summary["priced_calls"] == exp_priced and summary["total_calls"] == exp_calls
    assert summary["cost_partial"] == exp_partial
    assert summary["total_input_tokens"] == (450 if seed_base else 100)

    dashboard = await storage.get_token_usage_dashboard_summary()
    assert dashboard["today"]["cost_usd"] == pytest.approx(exp_cost)
    assert dashboard["today"]["priced_calls"] == exp_priced
    assert dashboard["today"]["calls"] == exp_calls
    assert dashboard["today"]["cost_partial"] == exp_partial


@pytest.mark.asyncio
async def test_breakdown_marks_unpriced_groups_and_sorts_them_last(_storage) -> None:
    await _seed_summary_records()
    await storage.record_token_usage(
        job_id="job-3",
        ai_provider="gemini",
        ai_model="key-discovered",
        call_type="analysis",
        input_tokens=10,
        cost_usd=None,
        duration_ms=100,
    )
    summary = await storage.get_token_usage_summary(group_by="model")
    rows = {row["group_key"]: row for row in summary["breakdown"]}
    unknown = rows["gemini / key-discovered"]
    assert unknown["cost_usd"] == pytest.approx(0.0) and unknown["priced_calls"] == 0
    assert unknown["call_count"] == 1 and unknown["cost_partial"] == 1
    assert list(rows).index("gemini / key-discovered") == len(rows) - 1


@pytest.mark.asyncio
async def test_partial_prompt_cost_flagged_across_job_summary_and_dashboard(
    _storage,
) -> None:
    await storage.record_token_usage(
        job_id="job-1",
        ai_provider="gemini",
        ai_model="pro",
        call_type="analysis",
        input_tokens=100,
        output_tokens=50,
        cost_usd=0.02,
        duration_ms=1000,
        cost_partial=True,
    )
    totals = await storage.get_job_token_usage_totals("job-1")
    assert (
        totals is not None
        and totals["cost_partial"] == 1
        and totals["priced_calls"] == 1
    )
    assert totals["total_cost_usd"] == pytest.approx(0.02)

    summary = await storage.get_token_usage_summary(group_by="call_type")
    assert summary["cost_partial"] == 1 and summary["total_cost_usd"] == pytest.approx(
        0.02
    )
    assert summary["breakdown"][0]["cost_partial"] == 1 and summary["breakdown"][0][
        "cost_usd"
    ] == pytest.approx(0.02)

    dashboard = await storage.get_token_usage_dashboard_summary()
    assert dashboard["today"]["cost_partial"] == 1
    assert dashboard["top_models"][0]["cost_partial"] == 1
    assert dashboard["top_jobs"][0]["cost_partial"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "expected_calls", "expected_input"),
    [
        ({"ai_provider": "claude"}, 2, 150),
        ({"call_type": "analysis"}, 1, 100),
        ({"ai_model": "2.5-pro"}, 1, 200),
    ],
)
async def test_summary_filters(
    _storage, kwargs, expected_calls, expected_input
) -> None:
    await _seed_summary_records()
    summary = await storage.get_token_usage_summary(**kwargs)
    assert summary["total_calls"] == expected_calls
    assert summary["total_input_tokens"] == expected_input


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("group_by", "expected_keys"),
    [
        ("provider", {"claude", "gemini"}),
        ("call_type", {"analysis", "peer_review", "jira_filter"}),
        ("job", {"job-1", "job-2"}),
    ],
)
async def test_summary_group_by(_storage, group_by, expected_keys) -> None:
    await _seed_summary_records()
    summary = await storage.get_token_usage_summary(group_by=group_by)
    assert {row["group_key"] for row in summary["breakdown"]} == expected_keys


@pytest.mark.asyncio
async def test_dashboard_summary_empty_and_populated(_storage) -> None:
    empty = await storage.get_token_usage_dashboard_summary()
    assert {"today", "this_week", "this_month", "top_models", "top_jobs"} <= set(empty)
    assert (
        empty["today"]["calls"],
        empty["this_week"]["calls"],
        empty["this_month"]["calls"],
    ) == (0, 0, 0)
    assert empty["top_models"] == [] and empty["top_jobs"] == []

    await storage.record_token_usage(
        job_id="job-dash",
        ai_provider="claude",
        ai_model="opus-4",
        call_type="analysis",
        input_tokens=100,
        output_tokens=50,
        cost_usd=0.05,
    )
    populated = await storage.get_token_usage_dashboard_summary()
    assert (
        populated["today"]["calls"],
        populated["this_week"]["calls"],
        populated["this_month"]["calls"],
    ) == (1, 1, 1)
    assert populated["top_models"][0]["model"] == "claude / opus-4"
    assert populated["top_jobs"][0]["job_id"] == "job-dash"
