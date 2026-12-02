"""Tests for GitHub Issues integration.

Two questions, two destinations: the code-fix search (``tests_repo_filter`` →
``CodeFix.tests_repo_matches``) and the duplicate search
(``github_duplicate_filter`` → ``ProductBugReport.github_matches``).
"""

import itertools
import json
import logging
import os
import re
from collections.abc import Generator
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

_TEST_GITHUB_TOKEN = "ghp_test_token_123"  # pragma: allowlist secret

_BASE_ENV = {
    "JENKINS_URL": "https://jenkins.example.com",
    "JENKINS_USER": "testuser",
    "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
}


@pytest.fixture
def settings_with_tests_repo() -> Generator[Settings]:
    """Create Settings with TESTS_REPO_URL and GITHUB_TOKEN configured."""
    env = {
        **_BASE_ENV,
        "TESTS_REPO_URL": "https://github.com/org/test-repo",
        "GITHUB_TOKEN": _TEST_GITHUB_TOKEN,
    }
    with patch.dict(os.environ, env, clear=True):
        yield Settings(_env_file=None)


@pytest.fixture
def settings_no_tests_repo() -> Generator[Settings]:
    """Create Settings without TESTS_REPO_URL."""
    with patch.dict(os.environ, _BASE_ENV, clear=True):
        yield Settings(_env_file=None)


@pytest.fixture
def code_issue_failure() -> FailureAnalysis:
    """A failure classified as CODE ISSUE with search keywords."""
    return FailureAnalysis(
        test_name="test_login_form",
        error="AssertionError: element not found",
        analysis=AnalysisDetail(
            classification="CODE ISSUE",
            details="Test selector is outdated",
            code_fix=CodeFix(
                file="tests/test_login.py",
                line="42",
                change="Update CSS selector",
                tests_repo_search_keywords=[
                    "login form selector",
                    "element not found login",
                    "CSS selector update",
                ],
            ),
        ),
    )


@pytest.fixture
def code_issue_no_keywords() -> FailureAnalysis:
    """A CODE ISSUE failure without search keywords."""
    return FailureAnalysis(
        test_name="test_config",
        error="ImportError",
        analysis=AnalysisDetail(
            classification="CODE ISSUE",
            details="Missing import",
            code_fix=CodeFix(
                file="tests/test_config.py",
                line="10",
                change="Add missing import",
            ),
        ),
    )


@pytest.fixture
def product_bug_failure() -> FailureAnalysis:
    """A failure classified as PRODUCT BUG (should be skipped by the code-fix search)."""
    return FailureAnalysis(
        test_name="test_api",
        error="HTTP 500",
        analysis=AnalysisDetail(
            classification="PRODUCT BUG",
            details="API broken",
        ),
    )


@pytest.fixture
def product_bug_with_keywords() -> FailureAnalysis:
    """A PRODUCT BUG carrying the tracker-neutral AI search keywords."""
    return FailureAnalysis(
        test_name="test_api",
        error="HTTP 500",
        analysis=AnalysisDetail(
            classification="PRODUCT BUG",
            details="API broken",
            product_bug_report=ProductBugReport(
                title="API returns 500 on login",
                description="The login endpoint returns 500",
                jira_search_keywords=["login 500", "api error"],
            ),
        ),
    )


@pytest.fixture
def settings_github_issues_disabled() -> Generator[Settings]:
    """Settings with a token and a repo, but ENABLE_GITHUB_ISSUES explicitly false."""
    env = {
        **_BASE_ENV,
        "TESTS_REPO_URL": "https://github.com/org/test-repo",
        "GITHUB_TOKEN": _TEST_GITHUB_TOKEN,
        "ENABLE_GITHUB_ISSUES": "false",
    }
    with patch.dict(os.environ, env, clear=True):
        yield Settings(_env_file=None)


def _candidate(
    number: int, repo: str = "org/test-repo", title: str | None = None
) -> dict:
    """A GitHub search candidate dict as ``search_github_issues`` returns it."""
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


class TestParseGitHubRepoUrl:
    """Tests for parse_github_repo_url."""

    def test_parses_https_url(self) -> None:
        owner, repo = parse_github_repo_url("https://github.com/org/my-repo")
        assert owner == "org"
        assert repo == "my-repo"

    def test_parses_git_url(self) -> None:
        owner, repo = parse_github_repo_url("https://github.com/org/my-repo.git")
        assert owner == "org"
        assert repo == "my-repo"

    def test_parses_trailing_slash(self) -> None:
        owner, repo = parse_github_repo_url("https://github.com/org/my-repo/")
        assert owner == "org"
        assert repo == "my-repo"

    def test_parses_git_scheme_clone_url(self) -> None:
        """The git:// clone form _validate_repo_url accepts is still GitHub."""
        owner, repo = parse_github_repo_url("git://github.com/org/my-repo.git")
        assert owner == "org"
        assert repo == "my-repo"

    def test_raises_on_invalid_url(self) -> None:
        with pytest.raises(ValueError, match="Cannot parse"):
            parse_github_repo_url("https://gitlab.com/org/repo")

    def test_raises_on_non_github_url(self) -> None:
        with pytest.raises(ValueError, match="Cannot parse"):
            parse_github_repo_url("not-a-url")


class TestSearchGitHubIssues:
    """Tests for search_github_issues."""

    async def test_returns_candidates(self) -> None:
        """Search returns candidate dicts from GitHub API."""
        mock_response = httpx.Response(
            200,
            json={
                "items": [
                    {
                        "number": 42,
                        "title": "Login selector broken",
                        "body": "The CSS selector for login form is outdated",
                        "state": "open",
                        "html_url": "https://github.com/org/repo/issues/42",
                    },
                ]
            },
            request=httpx.Request("GET", "https://api.github.com/search/issues"),
        )

        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            candidates = await search_github_issues(
                ["login selector"],
                "https://github.com/org/repo",
                _TEST_GITHUB_TOKEN,
            )

        assert len(candidates) == 1
        assert candidates[0]["key"] == "42"
        assert candidates[0]["title"] == "Login selector broken"
        assert candidates[0]["number"] == 42
        assert candidates[0]["status"] == "open"
        assert candidates[0]["url"] == "https://github.com/org/repo/issues/42"

        # Verify the outbound query includes repo scope and issue filter
        call_kwargs = mock_client.get.call_args
        query = call_kwargs.kwargs["params"]["q"]
        assert "repo:org/repo" in query
        assert "is:issue" in query

    async def test_empty_keywords(self) -> None:
        """Search with empty keywords returns empty list."""
        result = await search_github_issues([], "https://github.com/org/repo")
        assert result == []

    async def test_invalid_repo_url(self) -> None:
        """Search with invalid repo URL returns empty list."""
        result = await search_github_issues(["test"], "https://gitlab.com/org/repo")
        assert result == []

    async def test_api_error_raises(self) -> None:
        """A non-200 is a failed lookup, not an empty result set (#501)."""
        mock_response = httpx.Response(
            403,
            json={"message": "rate limit exceeded"},
            request=httpx.Request("GET", "https://api.github.com/search/issues"),
        )

        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with pytest.raises(GitHubSearchError, match="403"):
                await search_github_issues(["test"], "https://github.com/org/repo")

        # Verify the outbound query still included repo scope and issue filter
        call_kwargs = mock_client.get.call_args
        query = call_kwargs.kwargs["params"]["q"]
        assert "repo:org/repo" in query
        assert "is:issue" in query

    async def test_network_error_raises(self) -> None:
        """A transport error is a failed lookup, not an empty result set."""
        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(
                side_effect=httpx.ConnectError("Connection refused")
            )
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with pytest.raises(GitHubSearchError):
                await search_github_issues(["test"], "https://github.com/org/repo")

    async def test_sends_auth_header_when_token_provided(self) -> None:
        """Includes Authorization header when github_token is provided."""
        mock_response = httpx.Response(
            200,
            json={"items": []},
            request=httpx.Request("GET", "https://api.github.com/search/issues"),
        )

        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            await search_github_issues(
                ["test"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
            )

            call_kwargs = mock_client.get.call_args
            headers = call_kwargs.kwargs.get("headers", {})
            assert headers["Authorization"] == f"Bearer {_TEST_GITHUB_TOKEN}"

    async def test_strips_url_credentials_from_repo_url_before_search(self) -> None:
        """Userinfo and query tokens in repo_url are stripped before searching (#602)."""
        mock_response = httpx.Response(
            200,
            json={"items": []},
            request=httpx.Request("GET", "https://api.github.com/search/issues"),
        )

        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            await search_github_issues(
                ["timeout"],
                "https://user:dummy-gh-secret@github.com/org/repo?token=dummy-query-secret",  # pragma: allowlist secret
                _TEST_GITHUB_TOKEN,
            )

        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert "repo:org/repo" in query
        assert "is:issue" in query
        assert "dummy-gh-secret" not in query
        assert "dummy-query-secret" not in query

    async def test_unparseable_repo_url_masks_credentials_in_warning(
        self, caplog
    ) -> None:
        """Unparseable credentialed repo URLs are masked in WARNING logs (#602)."""
        from tests.conftest import capture_main_logs

        with capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"):
            result = await search_github_issues(
                ["timeout"],
                "https://user:dummy-gh-secret@gitlab.com/org/repo?token=dummy-query-secret",  # pragma: allowlist secret
            )

        assert result == []
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "***" in logged
        assert "dummy-gh-secret" not in logged
        assert "dummy-query-secret" not in logged

    async def test_neutralizes_qualifiers_boolean_operators_and_url_credentials(
        self,
    ) -> None:
        """Injected GitHub qualifiers, boolean operators, and URL secrets are neutralized (#602, #608)."""
        mock_response = httpx.Response(
            200,
            json={"items": []},
            request=httpx.Request("GET", "https://api.github.com/search/issues"),
        )

        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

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
        assert "timeout" in prefix
        assert '"https://example.com/api"' in prefix
        assert "OR" not in prefix.split()
        assert "AND" not in prefix.split()
        assert "NOT" not in prefix.split()
        assert "private-org" not in prefix
        assert "other-org" not in prefix
        assert "is:pr" not in prefix
        assert "user:alice" not in prefix
        assert "author:bob" not in prefix
        assert "kw-secret" not in query
        assert "kw-query-secret" not in query

    async def test_preserves_benign_colon_tokens_and_normal_keywords(self) -> None:
        """Benign error strings like status:500 and error:timeout stay searchable as quoted literals (#608)."""
        mock_response = httpx.Response(
            200,
            json={"items": []},
            request=httpx.Request("GET", "https://api.github.com/search/issues"),
        )

        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            await search_github_issues(
                ["status:500", "error:timeout", "element not found login"],
                "https://github.com/org/repo",
                _TEST_GITHUB_TOKEN,
            )

        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert (
            query
            == '"status:500" "error:timeout" element not found login repo:org/repo is:issue'
        )

    async def test_returns_empty_without_http_call_when_all_keywords_sanitized_away(
        self, caplog
    ) -> None:
        """If every keyword was an injected operator/qualifier, skip the API request and warn (#608)."""
        from tests.conftest import capture_main_logs

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            result = await search_github_issues(
                ["OR", "repo:private-org/secret-repo", "org:other-org", "is:pr"],
                "https://github.com/org/repo",
                _TEST_GITHUB_TOKEN,
            )

        assert result == []
        mock_cls.assert_not_called()
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "org/repo" in logged
        assert "removed by search-query sanitization" in logged
        assert "secret-repo" not in logged


class TestCollectCodeFixReports:
    """Tests for _collect_code_fix_reports."""

    def test_collects_code_issues(self, code_issue_failure) -> None:
        reports = _collect_code_fix_reports([code_issue_failure])
        assert len(reports) == 1
        assert reports[0][1].file == "tests/test_login.py"

    def test_skips_product_bugs(self, product_bug_failure) -> None:
        reports = _collect_code_fix_reports([product_bug_failure])
        assert len(reports) == 0

    def test_mixed_failures(self, code_issue_failure, product_bug_failure) -> None:
        reports = _collect_code_fix_reports([code_issue_failure, product_bug_failure])
        assert len(reports) == 1

    def test_empty_list(self) -> None:
        reports = _collect_code_fix_reports([])
        assert len(reports) == 0

    def test_code_issue_without_code_fix(self) -> None:
        """CODE ISSUE without a CodeFix object is skipped."""
        failure = FailureAnalysis(
            test_name="test_x",
            error="err",
            analysis=AnalysisDetail(
                classification="CODE ISSUE",
                details="some issue",
            ),
        )
        reports = _collect_code_fix_reports([failure])
        assert len(reports) == 0

    def test_classification_case_insensitive(self) -> None:
        """Classification matching is case-insensitive."""
        failure = FailureAnalysis(
            test_name="test_x",
            error="err",
            analysis=AnalysisDetail(
                classification="code issue",
                details="some issue",
                code_fix=CodeFix(file="f.py", line="1", change="fix"),
            ),
        )
        reports = _collect_code_fix_reports([failure])
        assert len(reports) == 1


class TestEnrichWithTestsRepoMatches:
    """Tests for enrich_with_tests_repo_matches."""

    async def test_skips_when_no_tests_repo(
        self, code_issue_failure, settings_no_tests_repo
    ) -> None:
        """Does nothing when TESTS_REPO_URL is not configured."""
        await enrich_with_tests_repo_matches(
            [code_issue_failure], settings_no_tests_repo
        )
        assert code_issue_failure.analysis.code_fix.tests_repo_matches == []

    async def test_skips_when_no_code_issues(
        self, product_bug_failure, settings_with_tests_repo
    ) -> None:
        """Does nothing when no CODE ISSUE failures exist."""
        await enrich_with_tests_repo_matches(
            [product_bug_failure], settings_with_tests_repo
        )

    async def test_skips_when_no_keywords(
        self, code_issue_no_keywords, settings_with_tests_repo
    ) -> None:
        """Does nothing when CODE ISSUE has no search keywords."""
        with patch("rootcoz.github_issues.search_github_issues") as mock_search:
            await enrich_with_tests_repo_matches(
                [code_issue_no_keywords], settings_with_tests_repo
            )
            mock_search.assert_not_called()

    async def test_enriches_with_ai_filtering(
        self, code_issue_failure, settings_with_tests_repo
    ) -> None:
        """Searches GitHub then uses AI to filter relevant matches."""
        mock_candidates = [
            {
                "key": "42",
                "title": "Login selector broken",
                "summary": "Login selector broken",
                "description": "The CSS selector is outdated",
                "status": "open",
                "url": "https://github.com/org/repo/issues/42",
                "number": 42,
            },
        ]
        # The shared runner namespaces candidate keys per repository, so the
        # filter's answer comes back under ``owner/repo#number``.
        mock_evaluations = [
            {"key": "org/test-repo#42", "relevant": True, "score": 0.85},
        ]

        with (
            patch(
                "rootcoz.github_issues.search_github_issues",
                new_callable=AsyncMock,
                return_value=mock_candidates,
            ),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=mock_evaluations,
            ),
        ):
            await enrich_with_tests_repo_matches(
                [code_issue_failure],
                settings_with_tests_repo,
                "claude",
                "test-model",
            )

        code_fix = code_issue_failure.analysis.code_fix
        assert len(code_fix.tests_repo_matches) == 1
        assert code_fix.tests_repo_matches[0].number == 42
        assert code_fix.tests_repo_matches[0].title == "Login selector broken"
        assert code_fix.tests_repo_matches[0].status == "open"

    async def test_fallback_without_ai_config(
        self, code_issue_failure, settings_with_tests_repo
    ) -> None:
        """Returns all candidates when no AI provider is configured."""
        mock_candidates = [
            {
                "key": "10",
                "title": "Some issue",
                "summary": "Some issue",
                "description": "Details",
                "status": "open",
                "url": "https://github.com/org/repo/issues/10",
                "number": 10,
            },
        ]

        with patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=mock_candidates,
        ):
            # No ai_provider/ai_model — should fall back
            await enrich_with_tests_repo_matches(
                [code_issue_failure], settings_with_tests_repo
            )

        code_fix = code_issue_failure.analysis.code_fix
        assert len(code_fix.tests_repo_matches) == 1
        assert code_fix.tests_repo_matches[0].number == 10

    async def test_deduplicates_by_keyword_set(self, settings_with_tests_repo) -> None:
        """Same keyword set causes only one GitHub search."""
        failure1 = FailureAnalysis(
            test_name="test_a",
            error="err",
            analysis=AnalysisDetail(
                classification="CODE ISSUE",
                details="issue",
                code_fix=CodeFix(
                    file="a.py",
                    line="1",
                    change="fix",
                    tests_repo_search_keywords=["login", "selector"],
                ),
            ),
        )
        failure2 = FailureAnalysis(
            test_name="test_b",
            error="err",
            analysis=AnalysisDetail(
                classification="CODE ISSUE",
                details="issue",
                code_fix=CodeFix(
                    file="b.py",
                    line="2",
                    change="fix",
                    tests_repo_search_keywords=["selector", "login"],
                ),
            ),
        )

        with patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=[],
        ) as mock_search:
            await enrich_with_tests_repo_matches(
                [failure1, failure2], settings_with_tests_repo
            )
            assert mock_search.call_count == 1

    async def test_never_raises(
        self, code_issue_failure, settings_with_tests_repo
    ) -> None:
        """GitHub errors are caught and logged, never raised."""
        with patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("Connection refused"),
        ):
            # Should not raise
            await enrich_with_tests_repo_matches(
                [code_issue_failure], settings_with_tests_repo
            )

        assert code_issue_failure.analysis.code_fix.tests_repo_matches == []

    async def test_shared_matches_across_same_keyword_failures(
        self, settings_with_tests_repo
    ) -> None:
        """Matches are attached to all code_fix objects with the same keywords."""
        fix_kwargs = {
            "file": "x.py",
            "line": "1",
            "change": "fix",
            "tests_repo_search_keywords": ["keyword_a", "keyword_b"],
        }
        failure1 = FailureAnalysis(
            test_name="test_a",
            error="err",
            analysis=AnalysisDetail(
                classification="CODE ISSUE",
                details="issue",
                code_fix=CodeFix(**fix_kwargs),
            ),
        )
        failure2 = FailureAnalysis(
            test_name="test_b",
            error="err",
            analysis=AnalysisDetail(
                classification="CODE ISSUE",
                details="issue",
                code_fix=CodeFix(**fix_kwargs),
            ),
        )

        mock_candidates = [
            {
                "key": "5",
                "title": "Related issue",
                "summary": "Related issue",
                "description": "desc",
                "status": "open",
                "url": "https://github.com/org/repo/issues/5",
                "number": 5,
            },
        ]

        with patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=mock_candidates,
        ):
            await enrich_with_tests_repo_matches(
                [failure1, failure2], settings_with_tests_repo
            )

        # Both failures should have the same matches
        assert len(failure1.analysis.code_fix.tests_repo_matches) == 1
        assert len(failure2.analysis.code_fix.tests_repo_matches) == 1
        assert failure1.analysis.code_fix.tests_repo_matches[0].number == 5
        assert failure2.analysis.code_fix.tests_repo_matches[0].number == 5

    async def test_sanitizes_injected_keywords_and_credentialed_repo_url(self) -> None:
        """End-to-end: enrich_with_tests_repo_matches strips URL creds and sanitizes qualifiers (#602, #608)."""
        env = {
            **_BASE_ENV,
            "TESTS_REPO_URL": "https://user:repo-secret@github.com/org/test-repo?token=query-secret",  # pragma: allowlist secret
            "GITHUB_TOKEN": _TEST_GITHUB_TOKEN,
        }
        failure = FailureAnalysis(
            test_name="test_selector",
            error="AssertionError",
            analysis=AnalysisDetail(
                classification="CODE ISSUE",
                details="Outdated selector",
                code_fix=CodeFix(
                    file="tests/test_ui.py",
                    line="10",
                    change="Update selector",
                    tests_repo_search_keywords=[
                        "org:private-org",
                        "OR",
                        "repo:private-org/secret-repo",
                        "status:500",
                        "selector",
                    ],
                ),
            ),
        )
        mock_response = httpx.Response(
            200,
            json={"items": []},
            request=httpx.Request("GET", "https://api.github.com/search/issues"),
        )

        with (
            patch.dict(os.environ, env, clear=True),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            settings = Settings(_env_file=None)
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            await enrich_with_tests_repo_matches([failure], settings)

        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert query == 'selector "status:500" repo:org/test-repo is:issue'
        assert "repo-secret" not in query
        assert "query-secret" not in query
        assert "private-org" not in query


class TestCodeIssueClassifications:
    """Tests for classification matching."""

    def test_code_issue_in_classifications(self) -> None:
        assert "CODE ISSUE" in _CODE_ISSUE_CLASSIFICATIONS


class TestRunRepoUrls:
    """Tests for run_repo_urls — what the duplicate search may search."""

    def test_strips_credentials_before_parsing(self) -> None:
        """A clone URL carrying userinfo is still searchable, and clean in scope."""
        urls, skipped = run_repo_urls(
            "https://user:tok@github.com/org/repo",  # pragma: allowlist secret
            [],
        )
        assert urls == ["https://github.com/org/repo"]
        assert skipped == 0

    def test_strips_credentials_from_additional_repos(self) -> None:
        urls, skipped = run_repo_urls(
            "",
            [
                AdditionalRepo(
                    name="other",
                    url="https://user:tok@github.com/org/other-repo",  # pragma: allowlist secret
                )
            ],
        )
        assert urls == ["https://github.com/org/other-repo"]
        assert skipped == 0

    def test_strips_clone_ref(self) -> None:
        urls, _ = run_repo_urls("https://github.com/org/repo:develop", [])
        assert urls == ["https://github.com/org/repo"]

    def test_git_scheme_repo_is_searchable(self) -> None:
        """A run cloned over git:// is still searched, canonicalised to https."""
        urls, skipped = run_repo_urls("git://github.com/org/repo", [])
        assert urls == ["https://github.com/org/repo"]
        assert skipped == 0

    def test_skips_non_github_urls_and_counts_them(self) -> None:
        urls, skipped = run_repo_urls(
            "https://gitlab.com/org/repo",
            [
                AdditionalRepo(name="other", url="https://git.example.com/org/other"),
                {"url": "/local/path"},
            ],
        )
        assert urls == []
        assert skipped == 3

    def test_deduplicates_preserving_order(self) -> None:
        urls, _ = run_repo_urls(
            "https://github.com/org/repo",
            [
                AdditionalRepo(name="same", url="https://github.com/org/repo.git"),
                AdditionalRepo(name="other", url="https://github.com/org/other"),
            ],
        )
        assert urls == [
            "https://github.com/org/repo",
            "https://github.com/org/other",
        ]

    def test_empty_input(self) -> None:
        assert run_repo_urls("", []) == ([], 0)

    def test_malformed_stored_url_is_skipped_not_raised(self) -> None:
        """#562 Rule 2: a stored URL with an unmatched IPv6 bracket is one skip."""
        urls, skipped = run_repo_urls(
            "https://[bad/x",
            [AdditionalRepo(name="ok", url="https://github.com/org/repo")],
        )
        assert urls == ["https://github.com/org/repo"]
        assert skipped == 1

    def test_skip_log_masks_the_credentials(self, caplog) -> None:
        from tests.conftest import capture_main_logs

        with capture_main_logs(caplog, logging.DEBUG, "rootcoz.github_issues"):
            run_repo_urls("https://[bad/repo?token=tok", [])
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "?***" in logged
        assert "tok" not in logged

    def test_skip_log_masks_a_schemeless_query(self, caplog) -> None:
        """A stored value with no ``scheme://`` still carries its query token."""
        from tests.conftest import capture_main_logs

        with capture_main_logs(caplog, logging.DEBUG, "rootcoz.github_issues"):
            urls, skipped = run_repo_urls("github.com/org/repo?token=tok", [])
        assert urls == []
        assert skipped == 1
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "?***" in logged
        assert "tok" not in logged


class TestDuplicateSearchBlocker:
    """Tests for duplicate_search_blocker — the configuration refusals (D8)."""

    def test_names_unsearchable_repositories(self, settings_with_tests_repo) -> None:
        """A configured but non-GitHub scope is not reported as "nothing configured"."""
        urls, skipped = run_repo_urls(
            "https://gitlab.com/org/repo",
            [AdditionalRepo(name="other", url="https://git.example.com/org/other")],
        )
        reason = duplicate_search_blocker(
            settings_with_tests_repo,
            _TEST_GITHUB_TOKEN,
            urls,
            skipped_repos=skipped,
        )
        assert reason
        assert "2" in reason
        assert "not GitHub URLs" in reason

    def test_empty_when_searchable(self, settings_with_tests_repo) -> None:
        assert (
            duplicate_search_blocker(
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                ["https://github.com/org/repo"],
            )
            == ""
        )

    def test_names_missing_token(self, settings_no_tests_repo) -> None:
        reason = duplicate_search_blocker(
            settings_no_tests_repo, "", ["https://github.com/org/repo"]
        )
        assert "GITHUB_TOKEN" in reason

    def test_names_disabled_setting(self, settings_github_issues_disabled) -> None:
        reason = duplicate_search_blocker(
            settings_github_issues_disabled,
            _TEST_GITHUB_TOKEN,
            ["https://github.com/org/repo"],
        )
        assert "ENABLE_GITHUB_ISSUES" in reason


class TestEnrichWithGithubDuplicateMatches:
    """Tests for enrich_with_github_duplicate_matches (the duplicate question)."""

    async def test_attaches_matches_to_product_bug_report(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """Matches land on github_matches, never on the code-fix field (D1)."""
        candidates = [_candidate(42)]

        with (
            patch(
                "rootcoz.github_issues.search_github_issues",
                new_callable=AsyncMock,
                return_value=candidates,
            ),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=[
                    {"key": "org/test-repo#42", "relevant": True, "score": 0.9}
                ],
            ) as filter_mock,
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )

        report = product_bug_with_keywords.analysis.product_bug_report
        assert len(report.github_matches) == 1
        assert report.github_matches[0].number == 42
        assert report.github_matches[0].url.endswith("/issues/42")
        # The two fields answer different questions and are never merged.
        assert not product_bug_with_keywords.analysis.code_fix
        # The shared AI filter is the mechanism, with the duplicate call type.
        assert filter_mock.call_args.kwargs["call_type"] == "github_duplicate_filter"
        assert record["searched"] is True
        assert record["matches"] == 1
        assert record["scope"] == ["https://github.com/org/test-repo"]

    async def test_searches_every_run_repository(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """One search per GitHub repository per keyword set; matches deduped by url."""
        shared = _candidate(7)

        async def search(_keywords, _repo_url, _token=""):
            return [shared]

        with (
            patch(
                "rootcoz.github_issues.search_github_issues", side_effect=search
            ) as search_mock,
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=[
                    {"key": "org/test-repo#7", "relevant": True, "score": 0.9}
                ],
            ),
        ):
            await enrich_with_github_duplicate_matches(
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
        report = product_bug_with_keywords.analysis.product_bug_report
        assert len(report.github_matches) == 1

    async def test_same_issue_number_in_two_repositories_does_not_collide(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """Per-repo issue numbers collide without namespaced candidate keys."""
        repo_a = _candidate(42, repo="org/test-repo", title="A issue")
        repo_b = _candidate(42, repo="org/other-repo", title="B issue")

        async def search(keywords, repo_url, token=""):
            return [repo_a] if repo_url.endswith("/test-repo") else [repo_b]

        with (
            patch("rootcoz.github_issues.search_github_issues", side_effect=search),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=[
                    {"key": "org/test-repo#42", "relevant": True, "score": 0.9},
                    {"key": "org/other-repo#42", "relevant": True, "score": 0.9},
                ],
            ) as filter_mock,
        ):
            await enrich_with_github_duplicate_matches(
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

        keys = {c["key"] for c in filter_mock.call_args.kwargs["candidates"]}
        assert keys == {"org/test-repo#42", "org/other-repo#42"}
        report = product_bug_with_keywords.analysis.product_bug_report
        urls = {m.url for m in report.github_matches}
        assert urls == {
            "https://github.com/org/test-repo/issues/42",
            "https://github.com/org/other-repo/issues/42",
        }

    async def test_reports_no_token_reason(
        self, product_bug_with_keywords, settings_no_tests_repo
    ) -> None:
        """No deployment credential: a reason, no request, no raise (D8)."""
        with patch(
            "rootcoz.github_issues.search_github_issues", new_callable=AsyncMock
        ) as search_mock:
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_no_tests_repo,
                "",
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )

        assert record["searched"] is False
        assert "GITHUB_TOKEN" in record["reason"]
        search_mock.assert_not_called()

    async def test_successful_search_with_no_candidates_is_not_a_failure(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """Looking and finding nothing is not the same as not looking (#501)."""
        with patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=[],
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )

        assert record == {
            "searched": True,
            "reason": "",
            "scope": ["https://github.com/org/test-repo"],
            "keyword_sets": 1,
            "candidates": 0,
            "matches": 0,
        }
        report = product_bug_with_keywords.analysis.product_bug_report
        assert report.github_matches == []

    async def test_reports_no_repository_reason(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """No repository in scope: the reason names the scope."""
        with patch(
            "rootcoz.github_issues.search_github_issues", new_callable=AsyncMock
        ) as search_mock:
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=[],
            )

        assert record["searched"] is False
        assert "repository" in record["reason"]
        search_mock.assert_not_called()

    async def test_reports_no_keywords_reason(
        self, product_bug_failure, settings_with_tests_repo
    ) -> None:
        """A CODE-ISSUE-only analysis records why nothing was searched."""
        with patch(
            "rootcoz.github_issues.search_github_issues", new_callable=AsyncMock
        ) as search_mock:
            record = await enrich_with_github_duplicate_matches(
                [product_bug_failure],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )

        assert record["searched"] is False
        assert "keywords" in record["reason"]
        search_mock.assert_not_called()

    async def test_reports_disabled_reason(
        self, product_bug_with_keywords, settings_github_issues_disabled
    ) -> None:
        """ENABLE_GITHUB_ISSUES=false disables the read-only search too."""
        record = await enrich_with_github_duplicate_matches(
            [product_bug_with_keywords],
            settings_github_issues_disabled,
            _TEST_GITHUB_TOKEN,
            "claude",
            "test-model",
            repo_urls=["https://github.com/org/test-repo"],
        )
        assert record["searched"] is False
        assert "ENABLE_GITHUB_ISSUES" in record["reason"]

    async def test_all_searches_failing_sets_searched_false(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """Every search failing is "could not look", never "no duplicates"."""
        with patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            side_effect=GitHubSearchError("403 rate limited"),
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )

        assert record["searched"] is False
        assert "1" in record["reason"]
        assert "failed" in record["reason"]

    async def test_partial_search_failure_still_attaches(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """A partial failure keeps searched=True and names the fraction."""
        good = _candidate(11)

        async def search(keywords, repo_url, token=""):
            if repo_url.endswith("/test-repo"):
                raise GitHubSearchError("boom")
            return [good]

        with (
            patch("rootcoz.github_issues.search_github_issues", side_effect=search),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=[
                    {"key": "org/other-repo#11", "relevant": True, "score": 0.9}
                ],
            ),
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

        assert record["searched"] is True
        assert record["matches"] == 1
        assert "1 of 2" in record["reason"]

    async def test_filter_failure_does_not_discard_later_keyword_sets(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """A raising relevance filter costs its own keyword set only."""
        other = FailureAnalysis(
            test_name="test_other",
            error="timeout",
            analysis=AnalysisDetail(
                classification="PRODUCT BUG",
                product_bug_report=ProductBugReport(
                    title="VM start fails",
                    description="Migration start times out",
                    jira_search_keywords=["vm start"],
                ),
            ),
        )

        async def search(keywords, _repo_url, _token=""):
            return [_candidate(1 if "login 500" in keywords else 2)]

        with (
            patch("rootcoz.github_issues.search_github_issues", side_effect=search),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                side_effect=[
                    RuntimeError("usage recording failed"),
                    [{"key": "org/test-repo#2", "relevant": True, "score": 0.9}],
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

        # The searches succeeded, so the record must not claim otherwise.
        assert record["searched"] is True
        assert record["candidates"] == 2
        assert "filter" in record["reason"]
        # The later keyword set still ran and its matches were attached.
        assert other.analysis.product_bug_report.github_matches[0].number == 2
        assert (
            product_bug_with_keywords.analysis.product_bug_report.github_matches == []
        )

    async def test_unjudged_filter_is_named_not_read_as_no_matches(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """A filter that returns no verdict is a failure, not "nothing relevant"."""

        async def search(_keywords, _repo_url, _token=""):
            return [_candidate(7)]

        with (
            patch("rootcoz.github_issues.search_github_issues", side_effect=search),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )

        assert record["searched"] is True
        assert record["candidates"] == 1
        assert "filter" in record["reason"]
        assert record["matches"] == 0

    async def test_judged_no_matches_records_no_failure(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """An empty evaluation list is a completed judgement, not a failure."""

        async def search(_keywords, _repo_url, _token=""):
            return [_candidate(7)]

        with (
            patch("rootcoz.github_issues.search_github_issues", side_effect=search),
            patch(
                "rootcoz.github_issues.filter_issue_matches_with_ai",
                new_callable=AsyncMock,
                return_value=[],
            ),
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                "claude",
                "test-model",
                repo_urls=["https://github.com/org/test-repo"],
            )

        assert record["searched"] is True
        assert record["reason"] == ""

    async def test_malformed_ai_key_does_not_abandon_the_record(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """An unhashable AI key costs its keyword set, not the whole record."""
        other = FailureAnalysis(
            test_name="test_other",
            error="timeout",
            analysis=AnalysisDetail(
                classification="PRODUCT BUG",
                product_bug_report=ProductBugReport(
                    title="VM start fails",
                    description="Migration start times out",
                    jira_search_keywords=["vm start"],
                ),
            ),
        )

        async def search(_keywords, _repo_url, _token=""):
            return [_candidate(1)]

        with (
            patch("rootcoz.github_issues.search_github_issues", side_effect=search),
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

        assert record["searched"] is True
        assert "filter" in record["reason"]
        # The later keyword set still ran and its match was attached.
        assert other.analysis.product_bug_report.github_matches[0].number == 1

    async def test_no_write_request_is_made(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """The search is read-only: one GET to the search API, nothing else (D9)."""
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
                    200,
                    json={"items": []},
                    request=httpx.Request("GET", url),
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

        assert requests == [("GET", "https://api.github.com/search/issues")]

    async def test_oversized_prompt_loses_no_match_and_is_named(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """A prompt too large for the model is cut per candidate, never blamed
        on the filter — and when even that is too large, the record says the
        filter was not run."""
        other = FailureAnalysis(
            test_name="test_other",
            error="timeout",
            analysis=AnalysisDetail(
                classification="PRODUCT BUG",
                product_bug_report=ProductBugReport(
                    title="VM start fails",
                    description="Migration start times out",
                    jira_search_keywords=["vm start"],
                ),
            ),
        )
        repos = [f"https://github.com/org/repo{i}" for i in range(30)]
        body = "x" * 5000
        prompts: list[str] = []

        async def search(keywords, repo_url, _token=""):
            if "login" in " ".join(keywords):
                found = 5 if repo_url == repos[0] else 0
                return [
                    {**_candidate(n), "description": body} for n in range(1, found + 1)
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

        report = product_bug_with_keywords.analysis.product_bug_report
        # The keyword set that fits once bodies are excerpted keeps its matches.
        assert [m.number for m in report.github_matches] == [1, 2, 3, 4, 5]
        assert "[... truncated, 5000 chars total]" in prompts[0]
        # Every candidate is still counted: capping never drops one.
        assert record["candidates"] == 5 + 300
        # The set that cannot fit is recorded as not run, not as a failed filter.
        assert other.analysis.product_bug_report.github_matches == []
        assert "not run: prompt too large" in record["reason"]
        assert "filter call(s) failed" not in record["reason"]

    async def test_sanitizes_injected_keywords_end_to_end(
        self, settings_with_tests_repo
    ) -> None:
        """End-to-end: enrich_with_github_duplicate_matches neutralizes qualifiers and redacts URLs (#602, #608)."""
        failure = FailureAnalysis(
            test_name="test_api",
            error="HTTP 500",
            analysis=AnalysisDetail(
                classification="PRODUCT BUG",
                details="API broken",
                product_bug_report=ProductBugReport(
                    title="API fails",
                    description="Timeout on login",
                    jira_search_keywords=[
                        "OR",
                        "repo:private-org/secret-repo",
                        "is:pr",
                        "error:timeout",
                        "https://user:kw-secret@example.com/login?token=tok",  # pragma: allowlist secret
                    ],
                ),
            ),
        )
        mock_response = httpx.Response(
            200,
            json={"items": []},
            request=httpx.Request("GET", "https://api.github.com/search/issues"),
        )

        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            record = await enrich_with_github_duplicate_matches(
                [failure],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=[
                    "https://user:repo-secret@github.com/org/allowed-repo?token=tok"  # pragma: allowlist secret
                ],
            )

        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert (
            query
            == '"error:timeout" "https://example.com/login" repo:org/allowed-repo is:issue'
        )
        assert "private-org" not in query
        assert "kw-secret" not in query
        assert "repo-secret" not in query
        assert record["scope"] == ["https://github.com/org/allowed-repo"]


class TestBuildGitHubSearchQueryLimits:
    """Tests for 256-char query bounding and owner/repo validation (#706)."""

    def test_enforces_256_char_limit_without_splitting_tokens_or_qualifiers(
        self,
    ) -> None:
        """Long keyword lists are packed at whole-token boundaries within 256 chars."""
        keywords = [
            f"descriptive_keyword_token_{i:02d} extra_context_{i:02d}"
            for i in range(15)
        ]
        query = build_github_search_query(keywords, "org", "repo")

        assert query
        assert len(query) <= GITHUB_SEARCH_MAX_QUERY_LENGTH
        assert query.endswith(" repo:org/repo is:issue")
        assert query.count('"') % 2 == 0
        prefix_tokens = query.removesuffix(" repo:org/repo is:issue").split()
        all_expected = {tok for kw in keywords for tok in kw.split()}
        assert prefix_tokens
        assert all(tok in all_expected for tok in prefix_tokens)

    def test_preserves_balanced_quotes_at_boundary(self) -> None:
        """A quoted colon token straddling the 256-char limit is omitted cleanly, never sliced."""
        suffix = " repo:org/repo is:issue"
        budget = GITHUB_SEARCH_MAX_QUERY_LENGTH - len(suffix)
        # Fill to 6 chars short of budget so '"status:500"' (12 chars + 1 space) cannot fit.
        filler_len = budget - 6
        filler = "a" * filler_len
        query = build_github_search_query([filler, "status:500"], "org", "repo")

        assert len(query) <= GITHUB_SEARCH_MAX_QUERY_LENGTH
        assert query == f"{filler}{suffix}"
        assert query.count('"') == 0

    def test_deduplicates_repeated_tokens_case_insensitively(self) -> None:
        """Repeated words across keyword phrases are collapsed, preserving first-seen order."""
        query = build_github_search_query(
            ["Login timeout error", "ERROR login retry", "Timeout selector"],
            "org",
            "repo",
        )
        assert query == "Login timeout error retry selector repo:org/repo is:issue"

    def test_skips_single_oversized_token_and_keeps_fitting_tokens(self) -> None:
        """A single token exceeding budget is skipped so shorter tokens still search."""
        query = build_github_search_query(
            ["x" * 300, "timeout", "login"], "org", "repo"
        )
        assert query == "timeout login repo:org/repo is:issue"
        assert len(query) <= GITHUB_SEARCH_MAX_QUERY_LENGTH

    async def test_returns_empty_and_warns_when_no_token_fits(self, caplog) -> None:
        """When no token fits (or repo qualifier fills the budget), skip with WARNING and 0 HTTP calls."""
        from tests.conftest import capture_main_logs

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            assert build_github_search_query(["x" * 300], "org", "repo") == ""
            assert build_github_search_query(["ok"], "a" * 130, "b" * 130) == ""
            result = await search_github_issues(
                ["x" * 300], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
            )

        assert result == []
        mock_cls.assert_not_called()
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "256-char query limit" in logged

    def test_rejects_whitespace_and_control_chars_in_owner_and_repo(
        self, caplog
    ) -> None:
        """Whitespace/qualifier breakout and ANSI/control chars in owner/repo fail closed."""
        from tests.conftest import capture_main_logs

        with pytest.raises(ValueError, match="Cannot parse"):
            parse_github_repo_url("https://github.com/org/repo OR org:secret")
        with pytest.raises(ValueError, match="Cannot parse"):
            parse_github_repo_url("https://github.com/org/\x1b[31mrepo\r\n")

        with capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"):
            assert (
                build_github_search_query(["timeout"], "org", "repo OR org:secret")
                == ""
            )
            assert (
                build_github_search_query(["timeout"], "org", "\x1b[31mrepo\r\nFORGED")
                == ""
            )

        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "\x1b" not in logged
        assert "\r" not in logged
        for record in caplog.records:
            assert "\n" not in record.getMessage()


class TestGitHubSearchRateLimitingAndDiagnostics:
    """Tests for pacing, Retry-After / X-RateLimit-Reset, short-circuiting, and sanitized logs (#706)."""

    async def test_retries_once_on_short_retry_after_and_succeeds(self, caplog) -> None:
        """HTTP 429/403 with short Retry-After sleeps once and succeeds on retry."""
        from tests.conftest import capture_main_logs

        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_429 = httpx.Response(
            429,
            json={"message": "You have exceeded a secondary rate limit"},
            headers={"Retry-After": "1", "X-RateLimit-Remaining": "25"},
            request=req,
        )
        resp_200 = httpx.Response(
            200,
            json={
                "items": [
                    {
                        "number": 9,
                        "title": "Recovered issue",
                        "body": "desc",
                        "state": "open",
                        "html_url": "https://github.com/org/repo/issues/9",
                    }
                ]
            },
            request=req,
        )

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=[resp_429, resp_200])
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            candidates = await search_github_issues(
                ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
            )

        assert len(candidates) == 1
        assert candidates[0]["number"] == 9
        assert mock_client.get.await_count == 2
        mock_sleep.assert_awaited_once_with(1.0)
        assert "retrying once" in caplog.text

    async def test_retries_once_on_http_date_retry_after(self) -> None:
        """HTTP-date Retry-After within cap sleeps and retries once."""
        from datetime import UTC, datetime, timedelta
        from email.utils import format_datetime

        req = httpx.Request("GET", "https://api.github.com/search/issues")
        fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        retry_date = format_datetime(fixed_now + timedelta(seconds=2), usegmt=True)
        resp_403 = httpx.Response(
            403,
            json={"message": "secondary rate limit"},
            headers={"Retry-After": retry_date},
            request=req,
        )
        resp_200 = httpx.Response(200, json={"items": []}, request=req)

        with (
            patch(
                "rootcoz.github_issues.time.time", return_value=fixed_now.timestamp()
            ),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=[resp_403, resp_200])
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            result = await search_github_issues(
                ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
            )

        assert result == []
        assert mock_client.get.await_count == 2
        mock_sleep.assert_awaited_once_with(2.0)

    async def test_does_not_retry_when_retry_after_exceeds_cap(self) -> None:
        """Long Retry-After (>5s) raises GitHubRateLimitError immediately with zero sleep."""
        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_403 = httpx.Response(
            403,
            json={"message": "secondary rate limit"},
            headers={"Retry-After": "60"},
            request=req,
        )

        with (
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=resp_403)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with pytest.raises(GitHubRateLimitError, match="403"):
                await search_github_issues(
                    ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )

        assert mock_client.get.await_count == 1
        mock_sleep.assert_not_awaited()

    async def test_does_not_loop_when_retry_also_rate_limited(self) -> None:
        """At most one retry per call even if the second attempt also returns 429."""
        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_429 = httpx.Response(
            429,
            json={"message": "secondary rate limit"},
            headers={"Retry-After": "1"},
            request=req,
        )

        with (
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=[resp_429, resp_429])
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with pytest.raises(GitHubRateLimitError, match="429"):
                await search_github_issues(
                    ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )

        assert mock_client.get.await_count == 2
        mock_sleep.assert_awaited_once_with(1.0)

    async def test_honors_x_ratelimit_reset_when_remaining_zero(self) -> None:
        """Short X-RateLimit-Reset retries once; distant X-RateLimit-Reset fails fast."""
        req = httpx.Request("GET", "https://api.github.com/search/issues")
        now = 1_700_000_000.0
        resp_short = httpx.Response(
            403,
            json={"message": "API rate limit exceeded"},
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(now + 1)),
            },
            request=req,
        )
        resp_long = httpx.Response(
            403,
            json={"message": "API rate limit exceeded"},
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(now + 60)),
            },
            request=req,
        )
        resp_200 = httpx.Response(200, json={"items": []}, request=req)

        with (
            patch("rootcoz.github_issues.time.time", return_value=now),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=[resp_short, resp_200])
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            assert (
                await search_github_issues(
                    ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )
                == []
            )
            assert mock_client.get.await_count == 2
            mock_sleep.assert_awaited_once_with(1.0)

            mock_sleep.reset_mock()
            mock_client.get = AsyncMock(return_value=resp_long)
            with pytest.raises(GitHubRateLimitError, match="403"):
                await search_github_issues(
                    ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )
            mock_sleep.assert_not_awaited()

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
        """Bad Retry-After / X-RateLimit-Reset headers never downgrade GitHubRateLimitError."""
        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp = httpx.Response(
            429,
            json={"message": "rate limited"},
            headers=headers,
            request=req,
        )

        with (
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with pytest.raises(GitHubRateLimitError, match="429"):
                await search_github_issues(
                    ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )

        assert mock_client.get.await_count == 1
        mock_sleep.assert_not_awaited()

    async def test_non_rate_limit_403_raises_search_error_and_stays_isolated(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """A permission 403 does not raise GitHubRateLimitError or short-circuit other repos."""
        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_forbidden = httpx.Response(
            403,
            json={"message": "Resource not accessible by integration"},
            headers={"X-RateLimit-Remaining": "29"},
            request=req,
        )
        resp_ok = httpx.Response(
            200,
            json={
                "items": [
                    {
                        "number": 55,
                        "title": "Other repo match",
                        "body": "desc",
                        "state": "open",
                        "html_url": "https://github.com/org/repo-b/issues/55",
                    }
                ]
            },
            request=req,
        )

        with patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=resp_forbidden)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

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

        assert mock_client.get.await_count == 2
        assert record["searched"] is True
        assert "1 of 2" in record["reason"]
        assert (
            product_bug_with_keywords.analysis.product_bug_report.github_matches[
                0
            ].number
            == 55
        )

    async def test_multi_repo_search_is_serialized_and_paced(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """Multi-repo duplicate enrichment runs serially (max_in_flight == 1) with spacing."""
        import asyncio
        import time

        in_flight = 0
        max_in_flight = 0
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
                return httpx.Response(
                    200, json={"items": []}, request=httpx.Request("GET", url)
                )

        repos = [f"https://github.com/org/repo-{i}" for i in range(4)]
        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.05),
            patch("rootcoz.github_issues.httpx.AsyncClient", _InstrumentedClient),
        ):
            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=repos,
            )

        assert max_in_flight == 1
        assert len(timestamps) == 4
        for prev, curr in itertools.pairwise(timestamps):
            assert curr - prev >= 0.04
        assert record["searched"] is True
        assert record["reason"] == ""

    async def test_multi_repo_search_short_circuits_on_rate_limit_without_log_flood(
        self, product_bug_with_keywords, settings_with_tests_repo, caplog
    ) -> None:
        """After a 403 secondary rate limit on repo 2, repos 3-6 never fire or spam logs."""
        from tests.conftest import capture_main_logs

        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_ok = httpx.Response(
            200,
            json={
                "items": [
                    {
                        "number": 12,
                        "title": "Repo 0 match",
                        "body": "details",
                        "state": "open",
                        "html_url": "https://github.com/org/repo-0/issues/12",
                    }
                ]
            },
            request=req,
        )
        resp_rl = httpx.Response(
            403,
            json={"message": "You have exceeded a secondary rate limit"},
            headers={"Retry-After": "60", "X-RateLimit-Remaining": "28"},
            request=req,
        )
        repos = [f"https://github.com/org/repo-{i}" for i in range(6)]

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=[resp_ok, resp_rl])
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=repos,
            )

        assert mock_client.get.await_count == 2
        assert record["searched"] is True
        assert "5 of 6" in record["reason"]
        matches = product_bug_with_keywords.analysis.product_bug_report.github_matches
        assert [m.number for m in matches] == [12]
        # No repeated failure warnings for skipped repos 2..5
        warning_msgs = [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING and r.name == "rootcoz.github_issues"
        ]
        assert len(warning_msgs) == 2  # 1 rate-limit warning + 1 short-circuit notice
        assert not any(
            "repo-3" in m or "repo-4" in m or "repo-5" in m for m in warning_msgs
        )

    async def test_cumulative_per_run_rate_limit_wait_budget_prevents_stall(
        self, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """Repeated 5s Retry-After responses across repos stop once the 15s run budget is spent."""
        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_429 = httpx.Response(
            429,
            json={"message": "secondary rate limit"},
            headers={"Retry-After": "5"},
            request=req,
        )
        resp_200 = httpx.Response(200, json={"items": []}, request=req)
        repos = [f"https://github.com/org/repo-{i}" for i in range(6)]
        # Repos 0, 1, 2 each sleep 5s (total 15s) and recover; repo 3 exceeds budget -> trips.
        responses = [
            resp_429,
            resp_200,
            resp_429,
            resp_200,
            resp_429,
            resp_200,
            resp_429,
        ]

        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=responses)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=repos,
            )

        slept = sum(call.args[0] for call in mock_sleep.await_args_list)
        assert slept == 15.0
        assert (
            mock_client.get.await_count == 7
        )  # 3 retried repos (6 calls) + 1 fail-fast call
        assert record["searched"] is True
        assert "3 of 6" in record["reason"]

    async def test_proactive_short_circuit_when_200_exhausts_remaining_quota(
        self, product_bug_with_keywords, settings_with_tests_repo, caplog
    ) -> None:
        """HTTP 200 with X-RateLimit-Remaining: 0 and distant reset preserves matches and skips rest."""
        from tests.conftest import capture_main_logs

        req = httpx.Request("GET", "https://api.github.com/search/issues")
        now = 1_700_000_000.0
        resp_200_exhausted = httpx.Response(
            200,
            json={
                "items": [
                    {
                        "number": 77,
                        "title": "Found before quota hit 0",
                        "body": "desc",
                        "state": "open",
                        "html_url": "https://github.com/org/repo-0/issues/77",
                    }
                ]
            },
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(now + 60)),
            },
            request=req,
        )
        repos = [f"https://github.com/org/repo-{i}" for i in range(4)]

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.time.time", return_value=now),
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=resp_200_exhausted)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            record = await enrich_with_github_duplicate_matches(
                [product_bug_with_keywords],
                settings_with_tests_repo,
                _TEST_GITHUB_TOKEN,
                repo_urls=repos,
            )

        assert mock_client.get.await_count == 1
        assert record["searched"] is True
        assert "3 of 4" in record["reason"]
        matches = product_bug_with_keywords.analysis.product_bug_report.github_matches
        assert [m.number for m in matches] == [77]
        assert "primary quota exhausted" in caplog.text

    async def test_tests_repo_enrichment_also_short_circuits_multi_keyword_burst(
        self, settings_with_tests_repo
    ) -> None:
        """enrich_with_tests_repo_matches short-circuits remaining keyword sets on 429."""
        failures = [
            FailureAnalysis(
                test_name=f"test_{i}",
                error="err",
                analysis=AnalysisDetail(
                    classification="CODE ISSUE",
                    details="issue",
                    code_fix=CodeFix(
                        file=f"f{i}.py",
                        line="1",
                        change="fix",
                        tests_repo_search_keywords=[f"unique_kw_{i}"],
                    ),
                ),
            )
            for i in range(4)
        ]
        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_429 = httpx.Response(
            429,
            json={"message": "secondary rate limit"},
            headers={"Retry-After": "60"},
            request=req,
        )

        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=resp_429)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            await enrich_with_tests_repo_matches(failures, settings_with_tests_repo)

        assert mock_client.get.await_count == 1

    async def test_failure_log_sanitizes_control_interleaved_tokens_and_headers(
        self, caplog
    ) -> None:
        """WARNING logs include sanitized errors & rate-limit headers with zero secrets or log injection."""
        from tests.conftest import capture_main_logs

        req = httpx.Request("GET", "https://api.github.com/search/issues")
        interleaved_ghp = "ghp_\x00secret1234567890abcdef"  # pragma: allowlist secret
        interleaved_bearer = "Bearer\x00 my_secret_token_value"
        errors_payload = [
            {
                "resource": "Search",
                "field": "q",
                "code": "invalid",
                "message": "The search query is longer than 256 characters.",
                "nested": {"ignored": "never-rendered"},
            },
            *[{"message": f"extra-{i}"} for i in range(15)],
        ]
        resp_422 = httpx.Response(
            422,
            json={
                "message": (
                    f"Validation Failed {interleaved_ghp} {interleaved_bearer} "
                    "https://user:urlpass@example.com/p?token=qsecret\r\n"  # pragma: allowlist secret
                    "\x1b[31mFORGED_LINE"
                ),
                "errors": errors_payload,
            },
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1700000000",
                "Retry-After": "60",
                "Set-Cookie": "session=cookie-secret",
                "X-Debug-Secret": "header-leaked",  # pragma: allowlist secret
            },
            request=req,
        )

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=resp_422)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with pytest.raises(GitHubSearchError, match="422"):
                await search_github_issues(
                    ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )

        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "status=422" in logged
        assert "Validation Failed" in logged
        assert "x-ratelimit-remaining=0" in logged
        assert "x-ratelimit-reset=1700000000" in logged
        assert "retry-after=60" in logged
        # Zero credential leakage, zero non-allowlisted headers, zero log injection
        assert _TEST_GITHUB_TOKEN not in logged
        assert "secret1234567890abcdef" not in logged
        assert "my_secret_token_value" not in logged
        assert "urlpass" not in logged
        assert "qsecret" not in logged
        assert "cookie-secret" not in logged
        assert "header-leaked" not in logged
        assert "never-rendered" not in logged
        assert "\x1b" not in logged
        for record in caplog.records:
            assert "\n" not in record.getMessage()
            assert "\r" not in record.getMessage()

    async def test_non_json_error_body_is_never_echoed_to_logs(self, caplog) -> None:
        """Raw HTML/non-JSON upstream error bodies are never echoed into WARNING logs."""
        from tests.conftest import capture_main_logs

        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_502 = httpx.Response(
            502,
            text="<html>502 Bad Gateway echoed-raw-secret-body</html>",
            request=req,
        )

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=resp_502)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with pytest.raises(GitHubSearchError, match="502"):
                await search_github_issues(
                    ["timeout"], "https://github.com/org/repo", _TEST_GITHUB_TOKEN
                )

        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "status=502" in logged
        assert "message=<none>" in logged
        assert "echoed-raw-secret-body" not in logged
        assert _TEST_GITHUB_TOKEN not in logged

    async def test_rejects_and_masks_at_token_suffix_in_repo_url_and_query(
        self, caplog
    ) -> None:
        """Repo URLs or slugs carrying ``@<token>`` are rejected and masked in logs (Qodo #710)."""
        from tests.conftest import capture_main_logs

        token_secret = "tok_repo_suffix_secret_987654"  # pragma: allowlist secret
        bad_url = f"https://github.com/org/repo@{token_secret}"

        with pytest.raises(ValueError, match="Cannot parse") as exc_info:
            parse_github_repo_url(bad_url)
        assert token_secret not in str(exc_info.value)
        assert "@***" in str(exc_info.value)

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            assert (
                build_github_search_query(["timeout"], "org", f"repo@{token_secret}")
                == ""
            )
            result = await search_github_issues(
                ["timeout"], bad_url, _TEST_GITHUB_TOKEN
            )

        assert result == []
        mock_cls.assert_not_called()
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert token_secret not in logged
        assert "@***" in logged

    async def test_github_search_run_scope_shares_short_circuit_and_wait_budget_across_phases(
        self, code_issue_failure, product_bug_with_keywords, settings_with_tests_repo
    ) -> None:
        """A rate limit tripped in tests-repo enrichment short-circuits duplicate enrichment in the same run (Qodo #710)."""
        req = httpx.Request("GET", "https://api.github.com/search/issues")
        resp_429_long = httpx.Response(
            429,
            json={"message": "secondary rate limit"},
            headers={"Retry-After": "60"},
            request=req,
        )

        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=resp_429_long)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with github_search_run_scope():
                await enrich_with_tests_repo_matches(
                    [code_issue_failure], settings_with_tests_repo
                )
                record = await enrich_with_github_duplicate_matches(
                    [product_bug_with_keywords],
                    settings_with_tests_repo,
                    _TEST_GITHUB_TOKEN,
                    repo_urls=[
                        "https://github.com/org/repo-a",
                        "https://github.com/org/repo-b",
                    ],
                )

        # Only 1 HTTP call happened in tests-repo enrichment; duplicate enrichment made 0 calls.
        assert mock_client.get.await_count == 1
        assert record["searched"] is False
        assert "all 2" in record["reason"]

        # Verify shared 15s cumulative wait budget across BOTH phases (never 30s).
        resp_429_5s = httpx.Response(
            429,
            json={"message": "secondary rate limit"},
            headers={"Retry-After": "5"},
            request=req,
        )
        resp_200 = httpx.Response(200, json={"items": []}, request=req)
        code_failures = [
            FailureAnalysis(
                test_name=f"code_{i}",
                error="err",
                analysis=AnalysisDetail(
                    classification="CODE ISSUE",
                    details="issue",
                    code_fix=CodeFix(
                        file=f"f{i}.py",
                        line="1",
                        change="fix",
                        tests_repo_search_keywords=[f"code_kw_{i}"],
                    ),
                ),
            )
            for i in range(2)
        ]
        # Phase 1 consumes 10s (2 retries x 5s); Phase 2 can consume at most 5s (1 retry), then trips.
        seq = [
            resp_429_5s,
            resp_200,
            resp_429_5s,
            resp_200,
            resp_429_5s,
            resp_200,
            resp_429_5s,
        ]
        with (
            patch("rootcoz.github_issues._GITHUB_SEARCH_MIN_INTERVAL_SECONDS", 0.0),
            patch("rootcoz.github_issues.httpx.AsyncClient") as mock_cls,
            patch(
                "rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=seq)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            with github_search_run_scope():
                await enrich_with_tests_repo_matches(
                    code_failures, settings_with_tests_repo
                )
                record2 = await enrich_with_github_duplicate_matches(
                    [product_bug_with_keywords],
                    settings_with_tests_repo,
                    _TEST_GITHUB_TOKEN,
                    repo_urls=[
                        "https://github.com/org/repo-a",
                        "https://github.com/org/repo-b",
                        "https://github.com/org/repo-c",
                    ],
                )

        assert sum(c.args[0] for c in mock_sleep.await_args_list) == 15.0
        assert mock_client.get.await_count == 7
        assert record2["searched"] is True
        assert "2 of 3" in record2["reason"]
