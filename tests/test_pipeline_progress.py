"""Pipeline stage boundaries persist without duplicate phase entries."""

from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest

from rootcoz import issue_matching, storage
from rootcoz.config import Settings
from rootcoz.models import (
    AdditionalRepo,
    AnalysisDetail,
    BaseTestEntry,
    ChildJobAnalysis,
    FailedTest,
    FailureAnalysis,
    ProductBugReport,
    UnifiedAnalyzeRequest,
)
from rootcoz.sources.base import CISourceResult, WorkspaceSetupResult

_PLACEHOLDER = "Analysis failed; check server logs for details"


def _amock(return_value: Any = None, *, side_effect: Any = None) -> AsyncMock:
    return (
        AsyncMock(side_effect=side_effect)
        if side_effect is not None
        else AsyncMock(return_value=return_value)
    )


def _fa(
    name: str = "good",
    *,
    error: str = "boom",
    sig: str = "same",
    failed: bool = False,
    keywords: list[str] | None = None,
) -> FailureAnalysis:
    report = (
        ProductBugReport(jira_search_keywords=keywords)
        if keywords is not None
        else None
    )
    return FailureAnalysis(
        test_name=name,
        error=error,
        error_signature=sig,
        analysis=AnalysisDetail(
            details=_PLACEHOLDER if failed else "diagnosed",
            placeholder=failed,
            product_bug_report=report,
        ),
    )


@pytest.fixture
def _run_pipeline(temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(storage, "DB_PATH", temp_db_path)

    async def _run(
        job_id: str,
        source_result: CISourceResult,
        *,
        body: UnifiedAnalyzeRequest | None = None,
        merged: Settings | None = None,
        display_name: str = "parent",
        children: list[ChildJobAnalysis] | None = None,
        additional_repos: list[AdditionalRepo] | None = None,
        orchestrate: Any = None,
        overrides: dict[str, Any] | None = None,
        patches: Sequence[Any] = (),
    ) -> dict[str, Any]:
        from rootcoz.main import _process_ci_source_analysis

        mocks: dict[str, Any] = {
            "setup_analysis_workspace": _amock(
                (WorkspaceSetupResult(tmp_path, {}), "")
            ),
            "_preflight_sidecar_check": _amock(True),
            "_validate_catalog_pair": _amock(("claude", "model")),
            "_auto_review_matching_failures": _amock(),
            "_auto_assign_metadata": _amock(),
            "storage.make_classifications_visible": _amock(),
        }
        if orchestrate is not None:
            mocks["run_orchestrated_analysis"] = (
                _amock(side_effect=orchestrate)
                if callable(orchestrate) or isinstance(orchestrate, BaseException)
                else _amock(orchestrate)
            )
        mocks.update(overrides or {})

        with ExitStack() as stack:
            source = stack.enter_context(
                patch("rootcoz.main.create_source_from_request")
            )
            for target, obj in mocks.items():
                full = (
                    target
                    if target.startswith("rootcoz.")
                    else f"rootcoz.main.{target}"
                )
                stack.enter_context(patch(full, obj))
            for extra in patches:
                stack.enter_context(extra)

            src = source.return_value
            src.raw_xml = None
            src.requires_pre_fetch.return_value = False
            src.prepare_workspace = _amock([])
            src.fetch = _amock(source_result)
            src.analyze_children = _amock((children or [], []))
            src.persist_fetch_metadata = _amock()
            src.apply_workspace_files = _amock(side_effect=lambda *_args: _args[2])

            await storage.init_db()
            await storage.save_result(job_id, "", "pending", {})
            await _process_ci_source_analysis(
                job_id=job_id,
                body=body
                or UnifiedAnalyzeRequest(type="raw", failures=source_result.failures),
                merged=merged or Settings(),
                display_name=display_name,
                ai_provider="claude",
                ai_model="model",
                peer_ai_configs=None,
                tests_repo_url="",
                tests_repo_ref="",
                resolved_tests_repo_token="",
                additional_repos_list=additional_repos or [],
                base_url="",
            )
            return await storage.get_result(job_id)

    return _run


@pytest.mark.asyncio
@pytest.mark.parametrize("direct_failed, expected", [(False, 2), (True, 3)])
async def test_direct_and_child_failures_persist_scoped_group_count(
    _run_pipeline, direct_failed: bool, expected: int
) -> None:
    failed, good = _fa("bad", failed=True), _fa("good")
    children = [
        ChildJobAnalysis(
            job_name="leaf",
            build_number=number,
            all_groups_failed=True,
            failures=[
                failed.model_copy(update={"test_name": "a"}),
                failed.model_copy(update={"test_name": "b"}),
            ],
        )
        for number in (1, 2)
    ]
    source_result = CISourceResult(
        failures=[FailedTest(test_name="direct", error_message="boom")],
        child_job_infos=[("leaf", 1), ("leaf", 2)],
    )
    row = await _run_pipeline(
        "direct-child",
        source_result,
        children=children,
        orchestrate=([good, failed] if direct_failed else [good], []),
    )
    assert row["status"] == "completed", row["result"]
    assert row["result"]["failed_analysis_groups"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("child_success", [True, False, None])
@pytest.mark.parametrize("fallback_crashes", [True, False])
async def test_all_direct_groups_fail_preserves_child_report(
    _run_pipeline, child_success: bool | None, fallback_crashes: bool
) -> None:
    failures = [FailedTest(test_name="direct", error_message="boom")]
    children = (
        []
        if child_success is None
        else [
            ChildJobAnalysis(
                job_name="leaf",
                build_number=7,
                all_groups_failed=not child_success,
                failures=[_fa("child", sig="child-sig", failed=not child_success)],
            )
        ]
    )
    review, enrich, history = (
        _amock(),
        _amock(issue_matching.tracker_search()),
        _amock(),
    )
    overrides: dict[str, Any] = {
        "analyze_failure_group": _amock(
            side_effect=RuntimeError("secret-provider-response")
        ),
        "_auto_review_matching_failures": review,
        "_enrich_result_with_jira": enrich,
        "populate_failure_history": history,
    }
    if fallback_crashes:
        overrides["_run_per_group_analysis"] = _amock(
            side_effect=RuntimeError("fallback crashed")
        )

    row = await _run_pipeline(
        "direct-child-failure",
        CISourceResult(
            failures=failures, child_job_infos=[("leaf", 7)] if children else []
        ),
        children=children,
        orchestrate=RuntimeError("orchestrator failed"),
        overrides=overrides,
    )
    assert row["status"] == ("completed" if child_success else "failed"), row["result"]
    result = row["result"]
    assert result["failed_analysis_groups"] == (
        1 if child_success or not children else 2
    )
    assert len(result["failures"]) == 1
    assert result["failures"][0]["analysis"]["details"] == _PLACEHOLDER
    if children:
        assert result["child_job_analyses"][0]["failures"][0]["analysis"][
            "details"
        ] == ("diagnosed" if child_success else _PLACEHOLDER)
    if child_success:
        assert "1 group(s) could not be analyzed" in result["summary"]
        assert "re-analyze the job" in result["summary"]
        assert "check server logs" not in result["summary"]
        assert "error" not in result
        review.assert_awaited_once()
    else:
        assert "All failure group(s) failed during analysis" in result["error"]
        enrich.assert_not_awaited()
        history.assert_not_awaited()
        review.assert_not_awaited()
    assert "secret-provider-response" not in str(result)


@pytest.mark.asyncio
async def test_child_only_failure_summary_names_the_refusal(_run_pipeline) -> None:
    """A refused child names the cause in both summary and error."""
    from rootcoz.ai_client import SESSION_REFUSAL_MARKER

    sentence = (
        f"{SESSION_REFUSAL_MARKER}: the AI credential for claude/model was"
        " rejected (sidecar HTTP 401)."
    )
    row = await _run_pipeline(
        "child-refusal",
        CISourceResult(failures=[], child_job_infos=[("leaf", 1)]),
        body=UnifiedAnalyzeRequest(
            type="raw", passed_tests=[BaseTestEntry(test_name="ok", status="passed")]
        ),
        children=[
            ChildJobAnalysis(
                job_name="leaf", build_number=1, all_groups_failed=True, note=sentence
            )
        ],
    )
    assert row["status"] == "failed", row["result"]
    assert row["result"]["summary"] == sentence
    assert row["result"]["error"] == sentence


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "jira_enabled, keywords, partial, dedup, all_failed",
    [
        (False, True, False, False, False),
        (True, True, False, False, False),
        (True, False, False, False, False),
        (False, True, True, False, False),
        (False, True, True, True, False),
        (False, True, False, False, True),
        (True, True, False, False, True),
    ],
)
async def test_pipeline_jira_and_saving_stages(
    _run_pipeline,
    jira_enabled: bool,
    keywords: bool,
    partial: bool,
    dedup: bool,
    all_failed: bool,
) -> None:
    body = UnifiedAnalyzeRequest(
        type="raw",
        failures=[FailedTest(test_name="test", error_message="err")],
        ai_provider="claude",
        ai_model="model",
    )
    analysis = _fa("test", error="err", sig="", keywords=["bug"] if keywords else [])
    failed = _fa("bad", error="err", sig="", failed=True)
    source_result = CISourceResult(
        failures=body.failures,
        passed_tests=[BaseTestEntry(test_name="passed", status="passed")],
        console_context="context",
    )
    if dedup:
        source_result.failures = [
            FailedTest(test_name=n, error_message=e)
            for n, e in (
                ("good1", "good"),
                ("good2", "good"),
                ("bad1", "bad"),
                ("bad2", "bad"),
            )
        ]
        analysis.error_signature, failed.error_signature = "good-sig", "bad-sig"
        orch = (
            [
                analysis,
                analysis.model_copy(update={"test_name": "good2"}),
                failed,
                failed.model_copy(update={"test_name": "bad2"}),
            ],
            [],
        )
    else:
        orch = (
            [analysis, failed] if partial else [failed] if all_failed else [analysis],
            [],
        )

    def _phase_checker(expected: str):
        async def _check(*_args, **_kwargs) -> None:
            row = await storage.get_result("progress-pipeline")
            assert row["result"]["progress_phase"] == expected

        return _check

    mint = _amock("")
    jira_mock = _amock(side_effect=_phase_checker("enriching_jira"))
    history = _amock(side_effect=_phase_checker("saving"))
    review = _amock()
    row = await _run_pipeline(
        "progress-pipeline",
        source_result,
        body=body,
        display_name="test",
        orchestrate=orch,
        overrides={
            "_create_ai_auth_header": mint,
            "enrich_with_jira_matches": jira_mock,
            "populate_failure_history": history,
            "_auto_review_matching_failures": review,
        },
        patches=[
            patch("rootcoz.main._resolve_enable_jira", return_value=jira_enabled),
            patch.object(
                Settings,
                "jira_enabled",
                new_callable=PropertyMock,
                return_value=jira_enabled,
            ),
        ],
    )
    assert row["status"] == ("failed" if all_failed else "completed")
    assert row["result"]["status"] == row["status"]
    if not all_failed:
        assert row["result"]["passed_count"] == 1
    if partial or all_failed:
        assert len(row["result"]["failures"]) == (
            4 if dedup else 1 if all_failed else 2
        )
        assert row["result"]["failed_analysis_groups"] == 1
        if all_failed:
            assert (
                "All failure group(s) failed during analysis" in row["result"]["error"]
            )
        else:
            assert "1 group(s) could not be analyzed" in row["result"]["summary"]
            assert (
                f"{2 if dedup else 1} analyzed successfully" in row["result"]["summary"]
            )
        if dedup:
            assert (
                "Analyzed 4 test failures (2 unique errors)" in row["result"]["summary"]
            )
    phases = [entry["phase"] for entry in row["result"]["progress_log"]]
    assert phases == ["fetching", "analyzing"] + (
        ["enriching_jira"] if jira_enabled and keywords and not all_failed else []
    ) + ([] if all_failed else ["saving"])
    assert jira_mock.await_count == int(jira_enabled and keywords and not all_failed)
    assert history.await_count == int(not all_failed)
    assert review.await_count == int(not all_failed)
    assert mint.await_args.kwargs == {"is_ai_session": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("persist_fails", [False, True])
async def test_fully_failed_analysis_test_entry_persistence(
    _run_pipeline, persist_fails: bool
) -> None:
    """Regressions #306/#307: persist entries on all-failed; never cache phantom counts."""
    source_result = CISourceResult(
        failures=[FailedTest(test_name="boom.Test", error_message="kaboom")],
        passed_tests=[
            BaseTestEntry(test_name="ok.Test", duration=0.5, status="passed")
        ],
        skipped_tests=[
            BaseTestEntry(test_name="skip.Test", duration=0.0, status="skipped")
        ],
    )
    write_mock = _amock(side_effect=RuntimeError("db write failed"))
    overrides: dict[str, Any] = {
        "analyze_failure_group": _amock(side_effect=RuntimeError("group failed")),
        "_enrich_result_with_jira": _amock(issue_matching.tracker_search()),
        "populate_failure_history": _amock(),
    }
    if persist_fails:
        overrides["replace_job_test_entries"] = write_mock

    job_id = "persist-fail" if persist_fails else "all-failed"
    row = await _run_pipeline(
        job_id,
        source_result,
        orchestrate=RuntimeError("orchestrator failed"),
        overrides=overrides,
    )
    entries = (await storage.get_test_entries(job_id, limit=100))["entries"]

    assert row["status"] == "failed"
    assert "All failure group(s) failed during analysis" in row["result"]["error"]
    result = row["result"]
    if persist_fails:
        assert write_mock.await_count >= 1
        persisted: dict[str, int] = {}
        for entry in entries:
            persisted[entry["status"]] = persisted.get(entry["status"], 0) + 1
        assert (
            result.get("passed_count", 0),
            result.get("skipped_count", 0),
            result.get("failed_count", 0),
        ) == (
            persisted.get("passed", 0),
            persisted.get("skipped", 0),
            persisted.get("failed", 0),
        )
    else:
        assert {e["test_name"]: e["status"] for e in entries} == {
            "boom.Test": "failed",
            "ok.Test": "passed",
            "skip.Test": "skipped",
        }
        assert (
            result["passed_count"],
            result["skipped_count"],
            result["failed_count"],
        ) == (1, 1, 1)


@pytest.mark.asyncio
async def test_failed_additional_repo_clone_continues_and_warns_the_user(
    _run_pipeline, tmp_path: Path
) -> None:
    """One repo fails to clone: analysis still runs and progress_log exposes per-repo state."""
    from git import GitCommandError

    def clone_into(_self, _url, target, **_kwargs):
        if target.name == "two":
            raise GitCommandError(["git", "clone"], 128, b"denied", b"denied")
        target.mkdir(parents=True, exist_ok=True)
        return target

    analyses: list[str] = []

    async def orchestrate(**_kwargs):
        analyses.append("ran")
        return [_fa()], []

    row = await _run_pipeline(
        "repo-clone-fails",
        CISourceResult(failures=[FailedTest(test_name="direct", error_message="boom")]),
        additional_repos=[
            AdditionalRepo(name="one", url="https://example.com/one"),
            AdditionalRepo(name="two", url="https://example.com/two"),
        ],
        orchestrate=orchestrate,
        overrides={"rootcoz.repository.RepositoryManager.clone_into": clone_into},
    )
    assert row["status"] == "completed", row["result"]
    assert analyses == ["ran"]
    assert (tmp_path / "one").is_dir()
    assert not (tmp_path / "two").exists()
    final_state = {
        e["repo"]: e["state"]
        for e in row["result"]["progress_log"]
        if e.get("phase") == "cloning" and e.get("repo")
    }
    assert final_state == {"one": "cloned", "two": "failed"}


@pytest.mark.asyncio
async def test_additional_repos_are_all_cloned_before_the_first_ai_call(
    _run_pipeline, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cloning is eager: every declared repo is on disk before AI work starts (#402 C4)."""
    monkeypatch.setattr(
        "rootcoz.engine.core.get_settings",
        lambda: Settings(max_concurrent_repo_clones=2, max_concurrent_ai_calls=2),
    )
    events: list[str] = []

    def clone_into(_self, _url, target, **_kwargs):
        target.mkdir(parents=True, exist_ok=True)
        events.append(f"clone:{target.name}")
        return target

    async def orchestrate(**_kwargs):
        events.append("ai")
        return [_fa()], []

    repos = [
        AdditionalRepo(name=f"repo{i}", url=f"https://example.com/repo{i}")
        for i in range(6)
    ]
    row = await _run_pipeline(
        "eager-clones",
        CISourceResult(failures=[FailedTest(test_name="direct", error_message="boom")]),
        additional_repos=repos,
        orchestrate=orchestrate,
        overrides={"rootcoz.repository.RepositoryManager.clone_into": clone_into},
    )
    assert row["status"] == "completed", row["result"]
    assert events[-1] == "ai"
    assert sorted(events[:-1]) == sorted(f"clone:{r.name}" for r in repos)
    assert all((tmp_path / r.name).is_dir() for r in repos)


@pytest.mark.asyncio
async def test_github_duplicate_search_has_its_own_phase(_run_pipeline) -> None:
    """A search the user can see is a phase, not a silent gap (D10, T21)."""
    body = UnifiedAnalyzeRequest(
        type="raw",
        failures=[FailedTest(test_name="test", error_message="err")],
        ai_provider="claude",
        ai_model="model",
    )
    deployment = Settings(
        tests_repo_url="https://github.com/org/product",
        github_token="deployment-token",  # pragma: allowlist secret
    )
    row = await _run_pipeline(
        "dup-phase",
        CISourceResult(
            failures=body.failures,
            passed_tests=[BaseTestEntry(test_name="passed", status="passed")],
        ),
        body=body,
        merged=Settings(tests_repo_url="https://github.com/org/product"),
        display_name="test",
        orchestrate=([_fa("test", error="err", sig="", keywords=["bug"])], []),
        overrides={
            "_create_ai_auth_header": _amock(""),
            "enrich_with_jira_matches": _amock(
                issue_matching.tracker_search(searched=True, scope=["PROJ"])
            ),
            "populate_failure_history": _amock(),
            "rootcoz.github_issues.search_github_issues": _amock([]),
        },
        patches=[
            patch("rootcoz.main.get_settings", return_value=deployment),
            patch.object(
                Settings, "jira_enabled", new_callable=PropertyMock, return_value=True
            ),
        ],
    )
    phases = [entry["phase"] for entry in row["result"]["progress_log"]]
    assert phases == [
        "fetching",
        "analyzing",
        "enriching_jira",
        "enriching_github_search",
        "saving",
    ]
    assert row["result"]["tracker_search"]["github"]["searched"] is True
