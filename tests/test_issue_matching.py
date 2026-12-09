"""Tests for shared issue matching (AI relevance filtering + the search loop)."""

from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pi_sidecar_client import AIResult

from rootcoz.issue_matching import (
    MAX_FILTER_PROMPT_CHARS,
    TrackerSearchSpec,
    collect_product_bug_reports,
    filter_issue_matches_with_ai,
    group_targets_by_keywords,
    run_tracker_search,
    tracker_search,
)
from rootcoz.models import AnalysisDetail, FailureAnalysis, ProductBugReport


def _product_bug(title: str = "Login fails") -> FailureAnalysis:
    return FailureAnalysis(
        test_name="test_login",
        error="HTTP 500",
        analysis=AnalysisDetail(
            classification="PRODUCT BUG",
            details="Auth service broken",
            product_bug_report=ProductBugReport(title=title),
        ),
    )


def _code_issue() -> FailureAnalysis:
    return FailureAnalysis(
        test_name="test_config",
        error="ImportError",
        analysis=AnalysisDetail(classification="CODE ISSUE", details="Missing import"),
    )


def _candidate(key: str, *, use_title: bool = False) -> dict[str, Any]:
    base = {"key": key, "description": "details", "status": "open"}
    return (
        {**base, "title": f"issue {key}"}
        if use_title
        else {**base, "summary": f"issue {key}"}
    )


async def _run_filter(
    ai_response: AIResult, candidates: list[dict[str, Any]], **kwargs: Any
) -> tuple[list[dict[str, Any]] | None, AsyncMock]:
    with (
        patch(
            "rootcoz.issue_matching.call_ai_once",
            new_callable=AsyncMock,
            return_value=ai_response,
        ),
        patch(
            "rootcoz.token_tracking.record_ai_usage", new_callable=AsyncMock
        ) as mock_record,
    ):
        results = await filter_issue_matches_with_ai(
            bug_title="Login fails",
            bug_description="Login returns 500",
            candidates=candidates,
            ai_provider="claude",
            ai_model="test-model",
            **kwargs,
        )
    return results, mock_record


class TestCollectAndGroupHelpers:
    @pytest.mark.parametrize(
        ("failures", "expected_titles"),
        [
            ([_product_bug()], ["Login fails"]),
            ([_code_issue()], []),
            ([_product_bug(), _code_issue()], ["Login fails"]),
            ([], []),
        ],
    )
    def test_collect_product_bug_reports(
        self, failures: list[FailureAnalysis], expected_titles: list[str]
    ) -> None:
        assert [
            r.title for r in collect_product_bug_reports(failures)
        ] == expected_titles

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            (
                {"reason": "because"},
                {
                    "searched": False,
                    "reason": "because",
                    "scope": [],
                    "keyword_sets": 0,
                    "candidates": 0,
                    "matches": 0,
                },
            ),
            (
                {
                    "searched": True,
                    "scope": ["https://github.com/org/repo"],
                    "keyword_sets": 2,
                    "candidates": 3,
                    "matches": 1,
                },
                {
                    "searched": True,
                    "reason": "",
                    "scope": ["https://github.com/org/repo"],
                    "keyword_sets": 2,
                    "candidates": 3,
                    "matches": 1,
                },
            ),
        ],
    )
    def test_tracker_search_builder(
        self, kwargs: dict[str, Any], expected: dict[str, Any]
    ) -> None:
        assert tracker_search(**kwargs) == expected

    @pytest.mark.parametrize(
        ("keyword_lists", "expected_groups"),
        [
            (
                [["login", "auth"], ["auth", "login"]],
                [(("auth", "login"), ["R0", "R1"])],
            ),
            ([[], ["login"]], [(("login",), ["R1"])]),
            ([["z"], ["a"], ["z"]], [(("z",), ["R0", "R2"]), (("a",), ["R1"])]),
        ],
    )
    def test_group_targets_by_keywords(
        self,
        keyword_lists: list[list[str]],
        expected_groups: list[tuple[tuple[str, ...], list[str]]],
    ) -> None:
        reports = [
            ProductBugReport(title=f"R{i}", jira_search_keywords=kws)
            for i, kws in enumerate(keyword_lists)
        ]
        grouped = group_targets_by_keywords(reports, lambda r: r.jira_search_keywords)
        assert [
            (k, [r.title for r in v]) for k, v in grouped.items()
        ] == expected_groups


class TestFilterIssueMatchesWithAi:
    @pytest.mark.parametrize(
        ("candidates", "ai_text", "expected"),
        [
            ([], "[]", []),
            (
                [_candidate("PROJ-1"), _candidate("PROJ-2")],
                '[{"key": "PROJ-1", "relevant": true, "score": 0.9}, {"key": "PROJ-2", "relevant": false, "score": 0.1}]',
                [("PROJ-1", 0.9)],
            ),
            (
                [_candidate("X-1")],
                '```json\n[{"key": "X-1", "relevant": true, "score": 0.7}]\n```',
                [("X-1", 0.7)],
            ),
            (
                [_candidate("A"), _candidate("B"), _candidate("C")],
                '[{"key": "A", "relevant": true, "score": 0.5}, {"key": "B", "relevant": true, "score": 0.9}, {"key": "C", "relevant": true, "score": 0.7}]',
                [("B", 0.9), ("C", 0.7), ("A", 0.5)],
            ),
            (
                [_candidate("1", use_title=True)],
                '[{"key": "1", "relevant": true, "score": 0.8}]',
                [("1", 0.8)],
            ),
            (
                [_candidate("X-1")],
                '[{"key": "X-1", "relevant": true, "score": "invalid"}]',
                [("X-1", 0.0)],
            ),
            (
                [_candidate("X-1")],
                '["invalid_entry", {"key": "X-1", "relevant": true, "score": 0.5}]',
                [("X-1", 0.5)],
            ),
        ],
    )
    async def test_filter_returns_relevant_sorted_candidates(
        self,
        candidates: list[dict[str, Any]],
        ai_text: str,
        expected: list[tuple[str, float]],
    ) -> None:
        results, _ = await _run_filter(AIResult(success=True, text=ai_text), candidates)
        assert results is not None
        assert [(r["key"], r["score"]) for r in results] == expected
        assert all(r["relevant"] is True for r in results)

    @pytest.mark.parametrize(
        "ai_response",
        [
            AIResult(success=False, text="AI error"),
            AIResult(success=True, text="not valid json at all"),
            AIResult(success=True, text='```json\n[{"key": "X-1"}'),
            AIResult(success=True, text='```\n[{"key": "X-1"}'),
        ],
    )
    async def test_filter_returns_none_on_failure_or_malformed_reply(
        self, ai_response: AIResult
    ) -> None:
        results, _ = await _run_filter(ai_response, [_candidate("X-1")], job_id="job-1")
        assert results is None

    @pytest.mark.parametrize(
        ("job_id", "should_record"), [("job-123", True), (None, False)]
    )
    async def test_token_usage_recording(
        self, job_id: str | None, should_record: bool
    ) -> None:
        extra = {"job_id": job_id, "call_type": "test_filter"} if job_id else {}
        _, mock_record = await _run_filter(
            AIResult(
                success=True, text='[{"key": "X-1", "relevant": false, "score": 0.1}]'
            ),
            [_candidate("X-1")],
            **extra,
        )
        if should_record:
            mock_record.assert_called_once()
            assert mock_record.call_args.kwargs["job_id"] == "job-123"
            assert mock_record.call_args.kwargs["call_type"] == "test_filter"
        else:
            mock_record.assert_not_called()


@dataclass
class _Target:
    name: str


class _FakeSpec:
    """Builds a TrackerSearchSpec whose callbacks record every call."""

    def __init__(self) -> None:
        self.searches: list[tuple[tuple[str, ...], str]] = []
        self.filtered: list[tuple[str, str, list[dict[str, Any]]]] = []
        self.attached: list[tuple[_Target, list[str]]] = []
        self.search_returns: dict[str, list[dict[str, Any]]] = {}
        self.search_raises: set[str] = set()
        self.filter_returns: list[str] | None = ["kept"]
        self.filter_side_effect: list[Any] = []
        self.no_filter = False
        self.namespace_prefix = False
        self.bug_title = "Bug title"
        self.bug_description = "Bug description"
        self.filter_label = "Fake relevance filter"
        self.scope: tuple[str, ...] = ("SCOPE",)
        self.search_targets: tuple[str, ...] = ("",)

    async def _search(
        self, keywords: tuple[str, ...], target: str
    ) -> list[dict[str, Any]]:
        self.searches.append((keywords, target))
        if target in self.search_raises:
            raise RuntimeError("search broke")
        return self.search_returns.get(target, [_candidate("1")])

    async def _filter(
        self, bug_title: str, bug_description: str, candidates: list[dict[str, Any]]
    ) -> list[str] | None:
        self.filtered.append((bug_title, bug_description, candidates))
        if self.filter_side_effect:
            outcome = self.filter_side_effect.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return self.filter_returns

    def _namespace(
        self, candidates: list[dict[str, Any]], target: str
    ) -> list[dict[str, Any]]:
        return (
            [{**c, "key": f"{target}:{c['key']}"} for c in candidates]
            if self.namespace_prefix
            else candidates
        )

    def spec(self) -> TrackerSearchSpec:
        return TrackerSearchSpec(
            label="Fake search",
            search_label="Fake search(es)",
            filter_label=self.filter_label,
            scope=self.scope,
            search_targets=self.search_targets,
            search_one=self._search,
            namespace=self._namespace,
            bug_context=lambda _t: (self.bug_title, self.bug_description),
            filter_matches=None if self.no_filter else self._filter,  # type: ignore[arg-type]
            all_matches=lambda cands: [f"all:{c['key']}" for c in cands],
            attach=lambda target, matches: self.attached.append((target, matches)),
        )


class TestRunTrackerSearch:
    @pytest.mark.parametrize(
        (
            "no_filter",
            "filter_returns",
            "targets",
            "expected_matches",
            "expected_attached",
        ),
        [
            (
                False,
                ["matched"],
                ["t1", "t2"],
                1,
                [("t1", ["matched"]), ("t2", ["matched"])],
            ),
            (False, [], ["t1"], 0, [("t1", [])]),
            (True, [], ["t1"], 2, [("t1", ["all:1", "all:2"])]),
        ],
    )
    async def test_success_outcomes(
        self,
        no_filter: bool,
        filter_returns: list[str],
        targets: list[str],
        expected_matches: int,
        expected_attached: list[tuple[str, list[str]]],
    ) -> None:
        fake = _FakeSpec()
        fake.no_filter, fake.filter_returns = no_filter, filter_returns
        fake.search_targets = ("repo-a", "repo-b")
        fake.search_returns = {"repo-a": [_candidate("1")], "repo-b": [_candidate("2")]}

        record = await run_tracker_search(
            {("kw",): [_Target(n) for n in targets]}, fake.spec(), "job-1"
        )
        assert record == {
            "searched": True,
            "reason": "",
            "scope": ["SCOPE"],
            "keyword_sets": 1,
            "candidates": 2,
            "matches": expected_matches,
        }
        assert [(t.name, m) for t, m in fake.attached] == expected_attached

    @pytest.mark.parametrize(
        (
            "raises",
            "expected_searched",
            "expected_candidates",
            "reason_sub",
            "attached_count",
        ),
        [
            ({"repo-a"}, True, 1, "1 of 2", 1),
            ({"repo-a", "repo-b"}, False, 0, "all 2", 0),
        ],
    )
    async def test_search_unit_failures(
        self,
        raises: set[str],
        expected_searched: bool,
        expected_candidates: int,
        reason_sub: str,
        attached_count: int,
    ) -> None:
        fake = _FakeSpec()
        fake.search_targets = ("repo-a", "repo-b")
        fake.search_raises = raises
        fake.search_returns = {"repo-b": [_candidate("2")]}

        record = await run_tracker_search({("kw",): [_Target("t1")]}, fake.spec())
        assert record["searched"] is expected_searched
        assert record["candidates"] == expected_candidates
        assert reason_sub in record["reason"] and len(fake.attached) == attached_count

    @pytest.mark.parametrize(
        ("mode", "expected_attached", "must_include", "must_exclude"),
        [
            ("raises", ["t2"], ["call(s) failed", "1 Fake relevance filter"], []),
            ("none_verdict", [], ["call(s) failed"], ["not run"]),
            ("oversized", [], ["not run: prompt too large"], ["call(s) failed"]),
        ],
    )
    async def test_filter_failure_and_skip_modes(
        self,
        mode: str,
        expected_attached: list[str],
        must_include: list[str],
        must_exclude: list[str],
    ) -> None:
        fake = _FakeSpec()
        if mode == "raises":
            fake.filter_side_effect = [RuntimeError("usage recording failed"), ["kept"]]
            groups = {("a",): [_Target("t1")], ("b",): [_Target("t2")]}
        elif mode == "none_verdict":
            fake.filter_returns = None
            groups = {("kw",): [_Target("t1")]}
        else:
            fake.bug_description = "x" * (MAX_FILTER_PROMPT_CHARS + 1)
            groups = {("kw",): [_Target("t1")]}

        record = await run_tracker_search(groups, fake.spec())
        assert record["searched"] is True
        assert [t.name for t, _ in fake.attached] == expected_attached
        for sub in must_include:
            assert sub in record["reason"]
        for sub in must_exclude:
            assert sub not in record["reason"]
        if mode == "oversized":
            assert fake.filtered == []

    async def test_namespace_and_bug_context_hooks(self) -> None:
        fake = _FakeSpec()
        fake.namespace_prefix = True
        fake.search_targets = ("repo-a", "repo-b")
        fake.search_returns = {"repo-a": [_candidate("1")], "repo-b": [_candidate("1")]}
        fake.bug_title, fake.bug_description = "VM start fails", "Migration times out"

        with patch(
            "rootcoz.issue_matching.build_filter_prompt", return_value="prompt"
        ) as build:
            await run_tracker_search({("kw",): [_Target("t1")]}, fake.spec())

        candidates = fake.filtered[0][2]
        assert [c["key"] for c in candidates] == ["repo-a:1", "repo-b:1"]
        build.assert_called_once_with(
            "VM start fails", "Migration times out", candidates
        )
        assert fake.filtered[0][:2] == ("VM start fails", "Migration times out")

    async def test_tracker_labels_and_scope_metadata(self) -> None:
        reasons = []
        for label in ("Jira relevance filter", "GitHub relevance filter"):
            fake = _FakeSpec()
            fake.filter_label, fake.scope, fake.search_targets = label, ("PROJ",), ("",)
            fake.filter_side_effect = [RuntimeError("boom")]
            record = await run_tracker_search({("kw",): [_Target("t1")]}, fake.spec())
            assert (
                fake.searches == [(("kw",), "")]
                and record["scope"] == ["PROJ"]
                and record["keyword_sets"] == 1
            )
            reasons.append(record["reason"])
        assert "Jira relevance filter" in reasons[0] and "GitHub" not in reasons[0]
        assert "GitHub relevance filter" in reasons[1]
