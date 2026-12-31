"""Tests for GitHub Issues integration.

Two questions, two destinations: the code-fix search (``tests_repo_filter`` →
``CodeFix.tests_repo_matches``) and the duplicate search
(``github_duplicate_filter`` → ``ProductBugReport.github_matches``).
"""

import asyncio
import itertools
import json
import logging
import os
import re
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pi_sidecar_client import AIResult

from rootcoz.config import Settings
from rootcoz.github_issues import (
    _CODE_ISSUE_CLASSIFICATIONS,
    GITHUB_SEARCH_MAX_QUERY_LENGTH,
    GitHubRateLimitError,
    GitHubSearchError,
    _collect_code_fix_reports,
    build_github_search_query,
    duplicate_search_blocker,
    enrich_with_github_duplicate_matches,
    enrich_with_tests_repo_matches,
    github_search_run_scope,
    parse_github_repo_url,
    run_repo_urls,
    search_github_issues,
)
from rootcoz.models import (
    AdditionalRepo,
    AnalysisDetail,
    CodeFix,
    FailureAnalysis,
    ProductBugReport,
)
from tests.conftest import capture_main_logs

_TEST_GITHUB_TOKEN = "ghp_test_token_123"  # pragma: allowlist secret
_SEARCH_URL = "https://api.github.com/search/issues"
_BASE_ENV = {
    "JENKINS_URL": "https://jenkins.example.com",
    "JENKINS_USER": "testuser",
    "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
}


def _settings(extra_env: dict[str, str] | None = None) -> Settings:
    with patch.dict(os.environ, {**_BASE_ENV, **(extra_env or {})}, clear=True):
        return Settings(_env_file=None)


def _gh_item(
    number: int, repo: str = "org/repo", title: str | None = None
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title or f"Issue {number}",
        "body": "desc",
        "state": "open",
        "html_url": f"https://github.com/{repo}/issues/{number}",
    }


def _gh_resp(
    status: int = 200,
    *,
    json_body: dict[str, Any] | None = None,
    text: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    req = httpx.Request("GET", _SEARCH_URL)
    if text is not None:
        return httpx.Response(status, text=text, headers=headers, request=req)
    return httpx.Response(
        status,
        json={"items": []} if json_body is None else json_body,
        headers=headers,
        request=req,
    )


def _mock_httpx_client(*, response: Any = None, side_effect: Any = None) -> AsyncMock:
    client = AsyncMock()
    client.get = (
        AsyncMock(side_effect=side_effect)
        if side_effect is not None
        else AsyncMock(return_value=_gh_resp() if response is None else response)
    )
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


def _candidate(
    number: int, repo: str = "org/test-repo", title: str | None = None
) -> dict[str, Any]:
    title = title or f"Issue {number}"
    return {
        "key": str(number),
        "title": title,
        "summary": title,
        "description": "details",
        "status": "open",
        "url": f"https://github.com/{repo}/issues/{number}",
        "number": number,
    }


def _code_failure(
    keywords: list[str] | None = None,
    *,
    test_name: str = "test_login_form",
    file: str = "tests/test_login.py",
    classification: str = "CODE ISSUE",
    include_fix: bool = True,
) -> FailureAnalysis:
    return FailureAnalysis(
        test_name=test_name,
        error="AssertionError: element not found",
        analysis=AnalysisDetail(
            classification=classification,
            details="Test selector is outdated",
            code_fix=(
                CodeFix(
                    file=file,
                    line="42",
                    change="Update CSS selector",
                    tests_repo_search_keywords=keywords or [],
                )
                if include_fix
                else None
            ),
        ),
    )


def _bug_failure(
    keywords: list[str] | None = None,
    *,
    test_name: str = "test_api",
    title: str = "API returns 500 on login",
    include_report: bool = True,
) -> FailureAnalysis:
    return FailureAnalysis(
        test_name=test_name,
        error="HTTP 500",
        analysis=AnalysisDetail(
            classification="PRODUCT BUG",
            details="API broken",
            product_bug_report=(
                ProductBugReport(
                    title=title,
                    description="The login endpoint returns 500",
                    jira_search_keywords=keywords or [],
                )
                if include_report
                else None
            ),
        ),
    )


@pytest.fixture
def settings_with_tests_repo() -> Settings:
    return _settings(
        {
            "TESTS_REPO_URL": "https://github.com/org/test-repo",
            "GITHUB_TOKEN": _TEST_GITHUB_TOKEN,
        }
    )


@pytest.fixture
def code_issue_failure() -> FailureAnalysis:
    return _code_failure(
        ["login form selector", "element not found login", "CSS selector update"]
    )


@pytest.fixture
def product_bug_with_keywords() -> FailureAnalysis:
    return _bug_failure(["login 500", "api error"])


class TestParseGitHubRepoUrl:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://github.com/org/my-repo", ("org", "my-repo")),
            ("https://github.com/org/my-repo.git", ("org", "my-repo")),
            ("https://github.com/org/my-repo/", ("org", "my-repo")),
            ("https://github.com:443/owner/repo", ("owner", "repo")),
            ("https://GitHub.com:443/Owner/Repo.git", ("Owner", "Repo")),
            ("http://github.com:80/owner/repo", ("owner", "repo")),
            (
                "https://user:pass@github.com:443/owner/repo?token=x#frag",  # pragma: allowlist secret
                ("owner", "repo"),
            ),
            ("git://github.com/org/my-repo.git", ("org", "my-repo")),
            ("https://github.com:8443/owner/repo", None),
            ("https://github.com:80/owner/repo", None),
            ("http://github.com:443/owner/repo", None),
            ("git://github.com:443/owner/repo", None),
            ("https://github.com:/owner/repo", None),
            ("https://gitlab.com/org/repo", None),
            ("not-a-url", None),
            ("https://github.com/org/repo OR org:secret", None),
            ("https://github.com/org/\x1b[31mrepo\r\n", None),
            ("https://github.com/./..", None),
            ("https://github.com/org/..", None),
            ("https://github.com/org/.", None),
            ("https://github.com/-bad/repo", None),
            ("https://github.com/org/-repo", ("org", "-repo")),
            ("https://github.com/org/.git", None),
        ],
    )
    def test_parse_github_repo_url(
        self, url: str, expected: tuple[str, str] | None
    ) -> None:
        if expected is None:
            with pytest.raises(ValueError, match="Cannot parse"):
                parse_github_repo_url(url)
        else:
            assert parse_github_repo_url(url) == expected


class TestSearchGitHubIssues:
    async def test_returns_candidates_sends_auth_and_strips_repo_creds(self) -> None:
        resp = _gh_resp(
            json_body={"items": [_gh_item(42, title="Login selector broken")]}
        )
        mock_client = _mock_httpx_client(response=resp)
        with patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client):
            candidates = await search_github_issues(
                ["login selector"],
                "https://user:dummy-gh-secret@github.com/org/repo?token=dummy-query-secret",  # pragma: allowlist secret
                _TEST_GITHUB_TOKEN,
            )
        assert len(candidates) == 1
        assert (
            candidates[0]["key"],
            candidates[0]["number"],
            candidates[0]["title"],
            candidates[0]["status"],
        ) == ("42", 42, "Login selector broken", "open")
        assert candidates[0]["url"] == "https://github.com/org/repo/issues/42"
        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert "repo:org/repo" in query and "is:issue" in query
        assert "dummy-gh-secret" not in query and "dummy-query-secret" not in query
        assert (
            mock_client.get.call_args.kwargs["headers"]["Authorization"]
            == f"Bearer {_TEST_GITHUB_TOKEN}"
        )

    @pytest.mark.parametrize(
        ("keywords", "repo_url", "check_masked_warning"),
        [
            ([], "https://github.com/org/repo", False),
            (["test"], "https://gitlab.com/org/repo", False),
            (
                ["timeout"],
                "https://user:dummy-gh-secret@gitlab.com/org/repo?token=dummy-query-secret",  # pragma: allowlist secret
                True,
            ),
        ],
    )
    async def test_empty_or_unparseable_inputs_skip_http_and_mask_warnings(
        self, caplog, keywords: list[str], repo_url: str, check_masked_warning: bool
    ) -> None:
        with capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"):
            assert await search_github_issues(keywords, repo_url) == []
        if check_masked_warning:
            logged = "\n".join(r.getMessage() for r in caplog.records)
            assert (
                "***" in logged
                and "dummy-gh-secret" not in logged
                and "dummy-query-secret" not in logged
            )

    @pytest.mark.parametrize(
        ("side_effect", "match"),
        [
            ([_gh_resp(403, json_body={"message": "rate limit exceeded"})], "403"),
            (httpx.ConnectError("Connection refused"), None),
        ],
    )
    async def test_api_and_network_errors_raise(
        self, side_effect: Any, match: str | None
    ) -> None:
        mock_client = _mock_httpx_client(side_effect=side_effect)
        with (
            patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client),
            pytest.raises(GitHubSearchError, match=match),
        ):
            await search_github_issues(["test"], "https://github.com/org/repo")
        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert "repo:org/repo" in query and "is:issue" in query

    async def test_neutralizes_qualifiers_boolean_operators_and_url_credentials(
        self,
    ) -> None:
        """Injected GitHub qualifiers, boolean operators, and URL secrets are neutralized (#602, #608)."""
        mock_client = _mock_httpx_client()
        with patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client):
            await search_github_issues(
                [
                    "OR",
                    "AND",
                    "NOT",
                    "repo:private-org/secret-repo",
                    "-repo:private-org/other-repo",
                    'repo:"private-org/quoted-secret"',
                    "org:other-org",
                    "is:pr",
                    "user:alice",
                    "author:bob",
                    'timeout" OR repo:private-org/breakout "',
                    "https://user:kw-secret@example.com/api?token=kw-query-secret",  # pragma: allowlist secret
                ],
                "https://github.com/org/allowed-repo",
                _TEST_GITHUB_TOKEN,
            )
        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert query.endswith("repo:org/allowed-repo is:issue")
        prefix = query.removesuffix("repo:org/allowed-repo is:issue").strip()
        assert "timeout" in prefix and '"https://example.com/api"' in prefix
        assert not (set(prefix.split()) & {"OR", "AND", "NOT"})
        for sub in (
            "private-org",
            "other-org",
            "is:pr",
            "user:alice",
            "author:bob",
            "kw-secret",
            "kw-query-secret",
        ):
            assert sub not in query

    async def test_preserves_benign_colon_tokens_and_skips_when_all_sanitized(
        self, caplog
    ) -> None:
        """Benign error strings stay quoted literals; all-sanitized queries skip HTTP and warn (#608)."""
        mock_client = _mock_httpx_client()
        with patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client):
            await search_github_issues(
                ["status:500", "error:timeout", "element not found login"],
                "https://github.com/org/repo",
                _TEST_GITHUB_TOKEN,
            )
        assert (
            mock_client.get.call_args.kwargs["params"]["q"]
            == '"status:500" "error:timeout" element not found login repo:org/repo is:issue'
        )

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            assert (
                await search_github_issues(
                    ["OR", "repo:private-org/secret-repo", "org:other-org", "is:pr"],
                    "https://github.com/org/repo",
                    _TEST_GITHUB_TOKEN,
                )
                == []
            )
        mock_cls.assert_not_called()
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert (
            "org/repo" in logged
            and "removed by search-query sanitization" in logged
            and "secret-repo" not in logged
        )


class TestTestsRepoEnrichmentAndHelpers:
    @pytest.mark.parametrize(
        ("failures", "expected_count"),
        [
            ([_code_failure(["kw"])], 1),
            ([_bug_failure(include_report=False)], 0),
            ([_code_failure(["kw"]), _bug_failure(include_report=False)], 1),
            ([], 0),
            ([_code_failure(include_fix=False)], 0),
            ([_code_failure(["kw"], classification="code issue")], 1),
        ],
    )
    def test_collect_code_fix_reports(
        self, failures: list[FailureAnalysis], expected_count: int
    ) -> None:
        assert "CODE ISSUE" in _CODE_ISSUE_CLASSIFICATIONS
        assert len(_collect_code_fix_reports(failures)) == expected_count

    @pytest.mark.parametrize(
        ("has_tests_repo", "failure_factory"),
        [
            (False, lambda: _code_failure(["kw"])),
            (True, lambda: _bug_failure(include_report=False)),
            (True, lambda: _code_failure([])),
        ],
    )
    async def test_tests_repo_skips_when_unconfigured_or_no_targets(
        self,
        settings_with_tests_repo: Settings,
        has_tests_repo: bool,
        failure_factory: Any,
    ) -> None:
        failure = failure_factory()
        with patch("rootcoz.github_issues.search_github_issues") as mock_search:
            await enrich_with_tests_repo_matches(
                [failure], settings_with_tests_repo if has_tests_repo else _settings()
            )
            mock_search.assert_not_called()
        if failure.analysis.code_fix:
            assert failure.analysis.code_fix.tests_repo_matches == []

    async def test_tests_repo_enriches_ai_fallback_dedup_and_never_raises(
        self, code_issue_failure: FailureAnalysis, settings_with_tests_repo: Settings
    ) -> None:
        with (
            patch(
                "rootcoz.github_issues.search_github_issues",
                new_callable=AsyncMock,
                return_value=[_candidate(42, title="Login selector broken")],
            ),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=[
                    {"key": "org/test-repo#42", "relevant": True, "score": 0.85}
                ],
            ),
        ):
            await enrich_with_tests_repo_matches(
                [code_issue_failure], settings_with_tests_repo, "claude", "test-model"
            )
        assert [
            m.number for m in code_issue_failure.analysis.code_fix.tests_repo_matches
        ] == [42]

        f1, f2 = (
            _code_failure(["login", "selector"], test_name="a"),
            _code_failure(["selector", "login"], test_name="b"),
        )
        with patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=[_candidate(5)],
        ) as mock_search:
            await enrich_with_tests_repo_matches([f1, f2], settings_with_tests_repo)
        assert mock_search.call_count == 1
        assert [m.number for m in f1.analysis.code_fix.tests_repo_matches] == [5]
        assert [m.number for m in f2.analysis.code_fix.tests_repo_matches] == [5]

        f3 = _code_failure(["kw"], test_name="err")
        with patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("Connection refused"),
        ):
            await enrich_with_tests_repo_matches([f3], settings_with_tests_repo)
        assert f3.analysis.code_fix.tests_repo_matches == []

    async def test_tests_repo_sanitizes_keywords_and_credentialed_url(self) -> None:
        settings = _settings(
            {
                "TESTS_REPO_URL": "https://user:repo-secret@github.com/org/test-repo?token=query-secret",  # pragma: allowlist secret
                "GITHUB_TOKEN": _TEST_GITHUB_TOKEN,
            }
        )  # pragma: allowlist secret
        failure = _code_failure(
            [
                "org:private-org",
                "OR",
                "repo:private-org/secret-repo",
                "status:500",
                "selector",
            ]
        )
        mock_client = _mock_httpx_client()
        with patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client):
            await enrich_with_tests_repo_matches([failure], settings)
        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert query == 'selector "status:500" repo:org/test-repo is:issue'
        assert (
            "repo-secret" not in query
            and "query-secret" not in query
            and "private-org" not in query
        )


class TestRunRepoUrlsAndBlocker:
    @pytest.mark.parametrize(
        ("primary", "additional", "expected_urls", "expected_skipped"),
        [
            (
                "https://user:tok@github.com/org/repo",  # pragma: allowlist secret
                [],
                ["https://github.com/org/repo"],
                0,
            ),  # pragma: allowlist secret
            (
                "",
                [
                    AdditionalRepo(
                        name="other",
                        url="https://user:tok@github.com/org/other-repo",  # pragma: allowlist secret
                    )
                ],
                ["https://github.com/org/other-repo"],
                0,
            ),
            (
                "https://github.com/org/repo:develop",
                [],
                ["https://github.com/org/repo"],
                0,
            ),
            ("git://github.com/org/repo", [], ["https://github.com/org/repo"], 0),
            (
                "https://gitlab.com/org/repo",
                [
                    AdditionalRepo(name="o", url="https://git.example.com/org/other"),
                    {"url": "/local/path"},
                ],
                [],
                3,
            ),
            (
                "https://github.com/org/repo",
                [
                    AdditionalRepo(name="same", url="https://github.com/org/repo.git"),
                    AdditionalRepo(name="other", url="https://github.com/org/other"),
                ],
                ["https://github.com/org/repo", "https://github.com/org/other"],
                0,
            ),
            ("", [], [], 0),
            (
                "https://[bad/x",
                [AdditionalRepo(name="ok", url="https://github.com/org/repo")],
                ["https://github.com/org/repo"],
                1,
            ),
        ],
    )
    def test_run_repo_urls(
        self,
        primary: str,
        additional: list[Any],
        expected_urls: list[str],
        expected_skipped: int,
    ) -> None:
        assert run_repo_urls(primary, additional) == (expected_urls, expected_skipped)

    @pytest.mark.parametrize(
        "bad_url", ["https://[bad/repo?token=tok", "github.com/org/repo?token=tok"]
    )
    def test_run_repo_urls_skip_log_masks_credentials(
        self, caplog, bad_url: str
    ) -> None:
        with capture_main_logs(caplog, logging.DEBUG, "rootcoz.github_issues"):
            assert run_repo_urls(bad_url, []) == ([], 1)
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "?***" in logged and "tok" not in logged

    @pytest.mark.parametrize(
        ("extra_env", "token", "urls", "skipped", "expected_subs"),
        [
            (
                {
                    "TESTS_REPO_URL": "https://github.com/org/repo",
                    "GITHUB_TOKEN": _TEST_GITHUB_TOKEN,
                },
                _TEST_GITHUB_TOKEN,
                ["https://github.com/org/repo"],
                0,
                [],
            ),
            (
                {
                    "TESTS_REPO_URL": "https://github.com/org/repo",
                    "GITHUB_TOKEN": _TEST_GITHUB_TOKEN,
                },
                _TEST_GITHUB_TOKEN,
                [],
                2,
                ["2", "not GitHub URLs"],
            ),
            ({}, "", ["https://github.com/org/repo"], 0, ["GITHUB_TOKEN"]),
            (
                {"ENABLE_GITHUB_ISSUES": "false", "GITHUB_TOKEN": _TEST_GITHUB_TOKEN},
                _TEST_GITHUB_TOKEN,
                ["https://github.com/org/repo"],
                0,
                ["ENABLE_GITHUB_ISSUES"],
            ),
        ],
    )
    def test_duplicate_search_blocker(
        self,
        extra_env: dict[str, str],
        token: str,
        urls: list[str],
        skipped: int,
        expected_subs: list[str],
    ) -> None:
        reason = duplicate_search_blocker(
            _settings(extra_env), token, urls, skipped_repos=skipped
        )
        assert (
            (reason == "")
            if not expected_subs
            else all(sub in reason for sub in expected_subs)
        )


class TestEnrichWithGithubDuplicateMatches:
    """GitHub duplicate-search contract (generic search loop covered in test_issue_matching.py)."""

    async def test_attaches_to_product_bug_report_and_namespaces_across_repos(
        self,
        product_bug_with_keywords: FailureAnalysis,
        settings_with_tests_repo: Settings,
    ) -> None:
        repo_a = _candidate(42, repo="org/test-repo", title="A issue")
        repo_b = _candidate(42, repo="org/other-repo", title="B issue")

        async def search(_keywords, repo_url, _token=""):
            return [repo_a] if repo_url.endswith("/test-repo") else [repo_b]

        with (
            patch(
                "rootcoz.github_issues.search_github_issues", side_effect=search
            ) as search_mock,
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=[
                    {"key": "org/test-repo#42", "relevant": True, "score": 0.9},
                    {"key": "org/other-repo#42", "relevant": True, "score": 0.9},
                ],
            ) as filter_mock,
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=[
                    "https://github.com/org/test-repo",
                    "https://github.com/org/other-repo",
                ],
            )

        assert search_mock.await_count == 2
        assert filter_mock.call_args.kwargs["call_type"] == "github_duplicate_filter"
        assert {c["key"] for c in filter_mock.call_args.kwargs["candidates"]} == {
            "org/test-repo#42",
            "org/other-repo#42",
        }
        report = product_bug_with_keywords.analysis.product_bug_report
        assert {m.url for m in report.github_matches} == {
            "https://github.com/org/test-repo/issues/42",
            "https://github.com/org/other-repo/issues/42",
        }
        assert (
            not product_bug_with_keywords.analysis.code_fix
            and record["searched"] is True
            and record["matches"] == 2
        )

    @pytest.mark.parametrize(
        ("extra_env", "token", "repo_urls", "has_keywords", "reason_sub"),
        [
            ({}, "", ["https://github.com/org/test-repo"], True, "GITHUB_TOKEN"),
            ({}, _TEST_GITHUB_TOKEN, [], True, "repository"),
            (
                {},
                _TEST_GITHUB_TOKEN,
                ["https://github.com/org/test-repo"],
                False,
                "keywords",
            ),
            (
                {"ENABLE_GITHUB_ISSUES": "false"},
                _TEST_GITHUB_TOKEN,
                ["https://github.com/org/test-repo"],
                True,
                "ENABLE_GITHUB_ISSUES",
            ),
        ],
    )
    async def test_duplicate_search_refusal_reasons(
        self,
        extra_env: dict[str, str],
        token: str,
        repo_urls: list[str],
        has_keywords: bool,
        reason_sub: str,
    ) -> None:
        failure = (
            _bug_failure(["login 500"])
            if has_keywords
            else _bug_failure(include_report=False)
        )
        with patch(
            "rootcoz.github_issues.search_github_issues", new_callable=AsyncMock
        ) as search_mock:
            record = await enrich_with_github_duplicate_matches(
                [failure],
                _settings(extra_env),
                token,
                "claude",
                "test-model",
                repo_urls=repo_urls,
            )
        assert record["searched"] is False and reason_sub in record["reason"]
        search_mock.assert_not_called()

    async def test_malformed_ai_key_does_not_abandon_the_record(
        self,
        product_bug_with_keywords: FailureAnalysis,
        settings_with_tests_repo: Settings,
    ) -> None:
        other = _bug_failure(
            ["vm start"], test_name="test_other", title="VM start fails"
        )
        with (
            patch(
                "rootcoz.github_issues.search_github_issues",
                new_callable=AsyncMock,
                return_value=[_candidate(1)],
            ),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                side_effect=[
                    [{"key": ["unhashable"], "relevant": True, "score": 0.9}],
                    [{"key": "org/test-repo#1", "relevant": True, "score": 0.9}],
                ],
            ),
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords, other],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )
        assert record["searched"] is True and "filter" in record["reason"]
        assert other.analysis.product_bug_report.github_matches[0].number == 1

    async def test_no_write_request_is_made(
        self,
        product_bug_with_keywords: FailureAnalysis,
        settings_with_tests_repo: Settings,
    ) -> None:
        """The search is read-only: one GET to the search API, zero write requests (D9)."""
        requests: list[tuple[str, str]] = []

        class _RecordingClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc) -> bool:
                return False

            async def get(self, url, **kwargs):
                requests.append(("GET", url))
                return httpx.Response(
                    200, json={"items": []}, request=httpx.Request("GET", url)
                )

        with (
            patch("rootcoz.github_issues.httpx.AsyncClient", _RecordingClient),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
            ),
        ):
            await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )
        assert requests == [("GET", _SEARCH_URL)]

    async def test_oversized_prompt_excerpts_and_caps_cleanly(
        self,
        product_bug_with_keywords: FailureAnalysis,
        settings_with_tests_repo: Settings,
    ) -> None:
        other = _bug_failure(
            ["vm start"], test_name="test_other", title="VM start fails"
        )
        repos = [f"https://github.com/org/repo{i}" for i in range(30)]
        body, prompts = "x" * 5000, []

        async def search(keywords, repo_url, _token=""):
            if "login" in " ".join(keywords):
                return [
                    {**_candidate(n), "description": body}
                    for n in range(1, 6 if repo_url == repos[0] else 1)
                ]
            name = repo_url.rsplit("/", 1)[-1]
            return [
                {**_candidate(n, repo=name), "description": body} for n in range(1, 11)
            ]

        async def fake_call_ai(prompt, **_kwargs):
            prompts.append(prompt)
            if len(prompt) > 20_000:
                return AIResult(success=False, text="maximum context length exceeded")
            keys = re.findall(r"^\d+\. (\S+) \[", prompt, re.MULTILINE)
            return AIResult(
                success=True,
                text=json.dumps(
                    [{"key": k, "relevant": True, "score": 0.9} for k in keys]
                ),
            )

        with (
            patch("rootcoz.github_issues.search_github_issues", side_effect=search),
            patch("rootcoz.issue_matching.call_ai_once", side_effect=fake_call_ai),
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords, other],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=repos,
            )
        assert [
            m.number
            for m in product_bug_with_keywords.analysis.product_bug_report.github_matches
        ] == [1, 2, 3, 4, 5]
        assert (
            "[... truncated, 5000 chars total]" in prompts[0]
            and record["candidates"] == 305
        )
        assert other.analysis.product_bug_report.github_matches == []
        assert (
            "not run: prompt too large" in record["reason"]
            and "filter call(s) failed" not in record["reason"]
        )

    async def test_sanitizes_injected_keywords_end_to_end(
        self, settings_with_tests_repo: Settings
    ) -> None:
        """End-to-end: duplicate search neutralizes qualifiers and redacts URLs (#602, #608)."""
        failure = _bug_failure(
            [
                "OR",
                "repo:private-org/secret-repo",
                "is:pr",
                "error:timeout",
                "https://user:kw-secret@example.com/login?token=tok",  # pragma: allowlist secret
            ]
        )
        mock_client = _mock_httpx_client()
        with patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client):
            record = await enrich_with_github_duplicate_matches(
                [failure],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=[
                    "https://user:repo-secret@github.com/org/allowed-repo?token=tok",  # pragma: allowlist secret
                ],
            )
        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert (
            query
            == '"error:timeout" "https://example.com/login" repo:org/allowed-repo is:issue'
        )
        assert (
            "private-org" not in query
            and "kw-secret" not in query
            and "repo-secret" not in query
        )
        assert record["scope"] == ["https://github.com/org/allowed-repo"]


class TestBuildGitHubSearchQueryLimits:
    """Tests for 256-char query bounding and owner/repo validation (#706)."""

    def test_enforces_256_char_limit_quotes_dedup_and_oversized_tokens(self) -> None:
        keywords = [
            f"descriptive_keyword_token_{i:02d} extra_context_{i:02d}"
            for i in range(15)
        ]
        query = build_github_search_query(keywords, "org", "repo")
        assert (
            query
            and len(query) <= GITHUB_SEARCH_MAX_QUERY_LENGTH
            and query.endswith(" repo:org/repo is:issue")
            and query.count('"') % 2 == 0
        )
        all_expected = {tok for kw in keywords for tok in kw.split()}
        prefix_tokens = query.removesuffix(" repo:org/repo is:issue").split()
        assert prefix_tokens and all(tok in all_expected for tok in prefix_tokens)

        suffix = " repo:org/repo is:issue"
        filler = "a" * (GITHUB_SEARCH_MAX_QUERY_LENGTH - len(suffix) - 6)
        bounded = build_github_search_query([filler, "status:500"], "org", "repo")
        assert bounded == f"{filler}{suffix}" and bounded.count('"') == 0
        assert (
            build_github_search_query(
                ["Login timeout error", "ERROR login retry", "Timeout selector"],
                "org",
                "repo",
            )
            == "Login timeout error retry selector repo:org/repo is:issue"
        )
        assert (
            build_github_search_query(["x" * 300, "timeout", "login"], "org", "repo")
            == "timeout login repo:org/repo is:issue"
        )

    async def test_fails_closed_when_no_token_fits_or_slug_is_hostile(
        self, caplog
    ) -> None:
        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            assert build_github_search_query(["x" * 300], "org", "repo") == ""
            assert build_github_search_query(["ok"], "a" * 130, "b" * 130) == ""
            assert (
                build_github_search_query(["timeout"], "org", "repo OR org:secret")
                == ""
            )
            assert (
                build_github_search_query(["timeout"], "org", "\x1b[31mrepo\r\nFORGED")
                == ""
            )
            assert (
                await search_github_issues(
                    ["x" * 300], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )
                == []
            )
        mock_cls.assert_not_called()
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert (
            "256-char query limit" in logged
            and "\x1b" not in logged
            and "\r" not in logged
        )
        assert all("\n" not in r.getMessage() for r in caplog.records)


class TestGitHubSearchRateLimitingAndDiagnostics:
    """Pacing, Retry-After / X-RateLimit-Reset, short-circuiting, and sanitized logs (#706)."""

    @pytest.mark.parametrize(
        ("scenario", "expected_calls", "expected_sleep", "raises_match"),
        [
            ("short_retry_after_recovers", 2, 1.0, None),
            ("http_date_retry_after_recovers", 2, 2.0, None),
            ("short_x_ratelimit_reset_recovers", 2, 1.0, None),
            ("long_retry_after_fails_fast", 1, None, "403"),
            ("long_x_ratelimit_reset_fails_fast", 1, None, "403"),
            ("second_429_does_not_loop", 2, 1.0, "429"),
        ],
    )
    async def test_retry_after_and_ratelimit_reset_handling(
        self,
        caplog,
        scenario: str,
        expected_calls: int,
        expected_sleep: float | None,
        raises_match: str | None,
    ) -> None:
        fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        now_ts = fixed_now.timestamp()
        responses_map = {
            "short_retry_after_recovers": [
                _gh_resp(
                    429,
                    json_body={"message": "secondary rate limit"},
                    headers={"Retry-After": "1", "X-RateLimit-Remaining": "25"},
                ),
                _gh_resp(json_body={"items": [_gh_item(9, title="Recovered issue")]}),
            ],
            "http_date_retry_after_recovers": [
                _gh_resp(
                    403,
                    json_body={"message": "secondary rate limit"},
                    headers={
                        "Retry-After": format_datetime(
                            fixed_now + timedelta(seconds=2), usegmt=True
                        )
                    },
                ),
                _gh_resp(),
            ],
            "short_x_ratelimit_reset_recovers": [
                _gh_resp(
                    403,
                    json_body={"message": "API rate limit exceeded"},
                    headers={
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(int(now_ts + 1)),
                    },
                ),
                _gh_resp(),
            ],
            "long_retry_after_fails_fast": [
                _gh_resp(
                    403,
                    json_body={"message": "secondary rate limit"},
                    headers={"Retry-After": "60"},
                )
            ],
            "long_x_ratelimit_reset_fails_fast": [
                _gh_resp(
                    403,
                    json_body={"message": "API rate limit exceeded"},
                    headers={
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(int(now_ts + 60)),
                    },
                )
            ],
            "second_429_does_not_loop": [
                _gh_resp(
                    429,
                    json_body={"message": "secondary rate limit"},
                    headers={"Retry-After": "1"},
                ),
                _gh_resp(
                    429,
                    json_body={"message": "secondary rate limit"},
                    headers={"Retry-After": "1"},
                ),
            ],
        }
        mock_client = _mock_httpx_client(side_effect=responses_map[scenario])
        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.time.time", return_value=now_ts),
            patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client),
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            if raises_match is not None:
                with pytest.raises(GitHubRateLimitError, match=raises_match):
                    await search_github_issues(
                        ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                    )
            else:
                result = await search_github_issues(
                    ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )
                if scenario == "short_retry_after_recovers":
                    assert [c["number"] for c in result] == [
                        9
                    ] and "retrying once" in caplog.text
        assert mock_client.get.await_count == expected_calls
        if expected_sleep is None:
            mock_sleep.assert_not_awaited()
        else:
            mock_sleep.assert_awaited_once_with(expected_sleep)

    @pytest.mark.parametrize(
        "headers",
        [
            {"Retry-After": "not-a-date"},
            {"Retry-After": "9" * 100},
            {"Retry-After": "-5"},
            {"Retry-After": "NaN"},
            {"Retry-After": "inf"},
            {"Retry-After": "-inf"},
            {"Retry-After": "1e309"},
            {"Retry-After": "Mon, 01 Jan 99999 00:00:00 GMT"},
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "NaN"},
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "-10"},
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9" * 100},
        ],
    )
    async def test_malformed_oversized_nonfinite_rate_limit_headers_fail_closed(
        self, headers: dict[str, str]
    ) -> None:
        mock_client = _mock_httpx_client(
            response=_gh_resp(
                429, json_body={"message": "rate limited"}, headers=headers
            )
        )
        with (
            patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client),
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
            pytest.raises(GitHubRateLimitError, match="429"),
        ):
            await search_github_issues(
                ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
            )
        assert mock_client.get.await_count == 1
        mock_sleep.assert_not_awaited()

    async def test_non_rate_limit_403_raises_search_error_and_stays_isolated(
        self,
        product_bug_with_keywords: FailureAnalysis,
        settings_with_tests_repo: Settings,
    ) -> None:
        resp_forbidden = _gh_resp(
            403,
            json_body={"message": "Resource not accessible"},
            headers={"X-RateLimit-Remaining": "29"},
        )
        resp_ok = _gh_resp(
            json_body={
                "items": [_gh_item(55, repo="org/repo-b", title="Other repo match")]
            }
        )
        mock_client = _mock_httpx_client(response=resp_forbidden)
        with patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(GitHubSearchError) as exc_info:
                await search_github_issues(
                    ["login"], "https://github.com/org/repo-a", _TEST_GITHUB_TOKEN
                )
            assert not isinstance(exc_info.value, GitHubRateLimitError)

            mock_client.get = AsyncMock(side_effect=[resp_forbidden, resp_ok])
            with patch(
                "rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0
            ):
                record = await enrich_with_github_duplicate_matches(
                    [product_bug_with_keywords],
                    settings_with_tests_repo,
                    _TEST_GITHUB_TOKEN,
                    repo_urls=[
                        "https://github.com/org/repo-a",
                        "https://github.com/org/repo-b",
                    ],
                )
        assert (
            mock_client.get.await_count == 2
            and record["searched"] is True
            and "1 of 2" in record["reason"]
        )
        assert (
            product_bug_with_keywords.analysis.product_bug_report.github_matches[
                0
            ].number
            == 55
        )

    async def test_multi_repo_search_is_serialized_and_paced(
        self,
        product_bug_with_keywords: FailureAnalysis,
        settings_with_tests_repo: Settings,
    ) -> None:
        in_flight = max_in_flight = 0
        timestamps: list[float] = []

        class _InstrumentedClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc) -> bool:
                return False

            async def get(self, url, **kwargs):
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                timestamps.append(time.monotonic())
                await asyncio.sleep(0.01)
                in_flight -= 1
                return _gh_resp()

        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.05),
            patch("rootcoz.github_issues.httpx.AsyncClient", _InstrumentedClient),
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=[f"https://github.com/org/repo-{i}" for i in range(4)],
            )
        assert max_in_flight == 1 and len(timestamps) == 4
        assert all(curr - prev >= 0.04 for prev, curr in itertools.pairwise(timestamps))
        assert record["searched"] is True and record["reason"] == ""

    @pytest.mark.parametrize(
        "mode",
        [
            "secondary_rate_limit_no_log_flood",
            "proactive_200_quota_exhausted",
            "tests_repo_burst",
        ],
    )
    async def test_short_circuit_behavior(
        self,
        caplog,
        product_bug_with_keywords: FailureAnalysis,
        settings_with_tests_repo: Settings,
        mode: str,
    ) -> None:
        now = 1_700_000_000.0
        if mode == "secondary_rate_limit_no_log_flood":
            resp_ok = _gh_resp(
                json_body={
                    "items": [_gh_item(12, repo="org/repo-0", title="Repo 0 match")]
                }
            )
            resp_rl = _gh_resp(
                403,
                json_body={"message": "You have exceeded a secondary rate limit"},
                headers={"Retry-After": "60", "X-RateLimit-Remaining": "28"},
            )
            mock_client = _mock_httpx_client(side_effect=[resp_ok, resp_rl])
            with (
                capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
                patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
                patch(
                    "rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client
                ),
            ):
                record = await enrich_with_github_duplicate_matches(
                    [product_bug_with_keywords],
                    settings_with_tests_repo,
                    _TEST_GITHUB_TOKEN,
                    repo_urls=[f"https://github.com/org/repo-{i}" for i in range(6)],
                )
            assert (
                mock_client.get.await_count == 2
                and record["searched"] is True
                and "5 of 6" in record["reason"]
            )
            assert [
                m.number
                for m in product_bug_with_keywords.analysis.product_bug_report.github_matches
            ] == [12]
            warnings = [
                r.getMessage()
                for r in caplog.records
                if r.levelno >= logging.WARNING and r.name == "rootcoz.github_issues"
            ]
            assert len(warnings) == 2 and not any(
                "repo-3" in m or "repo-4" in m or "repo-5" in m for m in warnings
            )
        elif mode == "proactive_200_quota_exhausted":
            resp_ex = _gh_resp(
                json_body={
                    "items": [
                        _gh_item(
                            77, repo="org/repo-0", title="Found before quota hit 0"
                        )
                    ]
                },
                headers={
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(now + 60)),
                },
            )
            mock_client = _mock_httpx_client(response=resp_ex)
            with (
                capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
                patch("rootcoz.github_issues.time.time", return_value=now),
                patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
                patch(
                    "rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client
                ),
            ):
                record = await enrich_with_github_duplicate_matches(
                    [product_bug_with_keywords],
                    settings_with_tests_repo,
                    _TEST_GITHUB_TOKEN,
                    repo_urls=[f"https://github.com/org/repo-{i}" for i in range(4)],
                )
            assert (
                mock_client.get.await_count == 1
                and record["searched"] is True
                and "3 of 4" in record["reason"]
            )
            assert [
                m.number
                for m in product_bug_with_keywords.analysis.product_bug_report.github_matches
            ] == [77]
            assert "primary quota exhausted" in caplog.text
        else:
            failures = [
                _code_failure([f"unique_kw_{i}"], test_name=f"test_{i}")
                for i in range(4)
            ]
            mock_client = _mock_httpx_client(
                response=_gh_resp(
                    429,
                    json_body={"message": "secondary rate limit"},
                    headers={"Retry-After": "60"},
                )
            )
            with (
                patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
                patch(
                    "rootcoz.github_issues.httpx.AsyncClient", return_value=mock_client
                ),
            ):
                await enrich_with_tests_repo_matches(failures, settings_with_tests_repo)
            assert mock_client.get.await_count == 1

    async def test_wait_budget_and_shared_run_scope_across_phases(
        self,
        code_issue_failure: FailureAnalysis,
        product_bug_with_keywords: FailureAnalysis,
        settings_with_tests_repo: Settings,
    ) -> None:
        resp_429_5s = _gh_resp(
            429,
            json_body={"message": "secondary rate limit"},
            headers={"Retry-After": "5"},
        )
        resp_429_60s = _gh_resp(
            429,
            json_body={"message": "secondary rate limit"},
            headers={"Retry-After": "60"},
        )
        resp_200 = _gh_resp()
        seq = [
            resp_429_5s,
            resp_200,
            resp_429_5s,
            resp_200,
            resp_429_5s,
            resp_200,
            resp_429_5s,
        ]

        mock_single = _mock_httpx_client(side_effect=list(seq))
        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_single),
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            rec = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=[f"https://github.com/org/repo-{i}" for i in range(6)],
            )
        assert (
            sum(c.args[0] for c in mock_sleep.await_args_list) == 15.0
            and mock_single.get.await_count == 7
            and "3 of 6" in rec["reason"]
        )

        mock_trip = _mock_httpx_client(response=resp_429_60s)
        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_trip),
            github_search_run_scope(),
        ):
            await enrich_with_tests_repo_matches(
                [code_issue_failure], settings_with_tests_repo
            )
            rec_sc = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=[
                    "https://github.com/org/repo-a",
                    "https://github.com/org/repo-b",
                ],
            )
        assert (
            mock_trip.get.await_count == 1
            and rec_sc["searched"] is False
            and "all 2" in rec_sc["reason"]
        )

        code_failures = [
            _code_failure([f"code_kw_{i}"], test_name=f"code_{i}") for i in range(2)
        ]
        mock_shared = _mock_httpx_client(side_effect=list(seq))
        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient", return_value=mock_shared),
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
            github_search_run_scope(),
        ):
            await enrich_with_tests_repo_matches(
                code_failures, settings_with_tests_repo
            )
            rec2 = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=[f"https://github.com/org/repo-{i}" for i in ("a", "b", "c")],
            )
        assert (
            sum(c.args[0] for c in mock_sleep.await_args_list) == 15.0
            and mock_shared.get.await_count == 7
            and "2 of 3" in rec2["reason"]
        )

    async def test_failure_log_sanitizes_control_interleaved_tokens_and_headers(
        self, caplog
    ) -> None:
        """WARNING logs include sanitized errors & rate-limit headers with zero secrets or log injection."""
        interleaved_ghp = "ghp_\x00secret1234567890abcdef"  # pragma: allowlist secret
        interleaved_bearer = "Bearer\x00 my_secret_token_value"
        resp_422 = _gh_resp(
            422,
            json_body={
                "message": (
                    f"Validation Failed {interleaved_ghp} {interleaved_bearer} "
                    "https://user:urlpass@example.com/p?token=qsecret\r\n\x1b[31mFORGED_LINE"  # pragma: allowlist secret
                ),
                "errors": [
                    {
                        "resource": "Search",
                        "field": "q",
                        "code": "invalid",
                        "message": "The search query is longer than 256 characters.",
                        "nested": {"ignored": "never-rendered"},
                    },
                    *[{"message": f"extra-{i}"} for i in range(15)],
                ],
            },
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1700000000",
                "Retry-After": "60",
                "Set-Cookie": "session=cookie-secret",
                "X-Debug-Secret": "header-leaked",  # pragma: allowlist secret
            },
        )
        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch(
                "rootcoz.github_issues.httpx.AsyncClient",
                return_value=_mock_httpx_client(response=resp_422),
            ),
            pytest.raises(GitHubSearchError, match="422"),
        ):
            await search_github_issues(
                ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
            )

        logged = "\n".join(r.getMessage() for r in caplog.records)
        for required in (
            "status=422",
            "Validation Failed",
            "x-ratelimit-remaining=0",
            "x-ratelimit-reset=1700000000",
            "retry-after=60",
        ):
            assert required in logged
        for forbidden in (
            _TEST_GITHUB_TOKEN,
            "secret1234567890abcdef",
            "my_secret_token_value",
            "urlpass",
            "qsecret",
            "cookie-secret",
            "header-leaked",
            "never-rendered",
            "\x1b",
        ):
            assert forbidden not in logged
        assert all(
            "\n" not in r.getMessage() and "\r" not in r.getMessage()
            for r in caplog.records
        )

    async def test_non_json_error_body_and_at_token_suffix_never_leaked(
        self, caplog
    ) -> None:
        """Raw non-JSON upstream bodies are never echoed; @<token> suffixes are rejected and masked."""
        resp_502 = _gh_resp(
            502, text="<html>502 Bad Gateway echoed-raw-secret-body</html>"
        )
        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch(
                "rootcoz.github_issues.httpx.AsyncClient",
                return_value=_mock_httpx_client(response=resp_502),
            ),
            pytest.raises(GitHubSearchError, match="502"),
        ):
            await search_github_issues(
                ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
            )
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "status=502" in logged and "message=<none>" in logged
        assert (
            "echoed-raw-secret-body" not in logged and _TEST_GITHUB_TOKEN not in logged
        )

        caplog.clear()
        token_secret = "tok_repo_suffix_secret_987654"  # pragma: allowlist secret
        bad_url = f"https://github.com/org/repo@{token_secret}"
        with pytest.raises(ValueError, match="Cannot parse") as exc_info:
            parse_github_repo_url(bad_url)
        assert token_secret not in str(exc_info.value) and "@***" in str(exc_info.value)

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            assert (
                build_github_search_query(["timeout"], "org", f"repo@{token_secret}")
                == ""
            )
            assert (
                await search_github_issues(["timeout"], bad_url, _TEST_GITHUB_TOKEN)
                == []
            )
        mock_cls.assert_not_called()
        logged_at = "\n".join(r.getMessage() for r in caplog.records)
        assert token_secret not in logged_at and "@***" in logged_at
