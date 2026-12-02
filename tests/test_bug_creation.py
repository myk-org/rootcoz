"""Tests for bug creation module (AI content generation and external API calls)."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pi_sidecar_client import AIResult

from rootcoz.attribution import AiProvenance, apply_ai_attribution, read_provenance
from rootcoz.bug_creation import create_github_issue
from rootcoz.error_messages import jira_api_base_unresolved_message
from rootcoz.jira import resolve_jira_connection_from_params
from rootcoz.models import (
    AnalysisDetail,
    CodeFix,
    CreateIssueRequest,
    FailureAnalysis,
    ProductBugReport,
)

_TEST_GITHUB_TOKEN = "ghp_test"

# Expected footer substrings for assertion checks.
_GITHUB_FOOTER_MARKER = (
    "Generated using AI with [rootcoz](https://github.com/myk-org/rootcoz)"
)
_JIRA_FOOTER_MARKER = (
    "Generated using AI with [rootcoz|https://github.com/myk-org/rootcoz]"
)


@pytest.fixture
def code_issue_failure() -> FailureAnalysis:
    """A CODE ISSUE failure with a code fix."""
    return FailureAnalysis(
        test_name="tests.auth.test_login.TestLogin.test_valid_credentials",
        error="AssertionError: Expected status 200, got 500",
        error_signature="abc123def456",  # pragma: allowlist secret
        analysis=AnalysisDetail(
            classification="CODE ISSUE",
            affected_tests=["tests.auth.test_login.TestLogin.test_valid_credentials"],
            details=(
                "The test fails because the login endpoint handler"
                " does not catch ValueError from the password validator."
            ),
            code_fix=CodeFix(
                file="src/auth/handlers.py",
                line="42",
                change="Add try/except around password_validator.validate(password)",
            ),
        ),
    )


@pytest.fixture
def product_bug_failure() -> FailureAnalysis:
    """A PRODUCT BUG failure with a bug report."""
    return FailureAnalysis(
        test_name="tests.network.test_dns.TestDNS.test_resolve",
        error="TimeoutError: DNS resolution timed out after 30s",
        error_signature="xyz789ghi012",
        analysis=AnalysisDetail(
            classification="PRODUCT BUG",
            affected_tests=["tests.network.test_dns.TestDNS.test_resolve"],
            details="DNS resolution is failing intermittently on the internal resolver.",
            product_bug_report=ProductBugReport(
                title="DNS resolution timeout on internal resolver",
                severity="high",
                component="networking",
                description="Internal DNS resolver fails to resolve hostnames within 30s",
                evidence="TimeoutError at dns_client.py:88 - socket.timeout after 30000ms",
                jira_search_keywords=["DNS", "timeout", "resolver"],
            ),
        ),
    )


class TestGenerateGithubIssueContent:
    async def test_generates_title_and_body(self, code_issue_failure):
        from rootcoz.bug_creation import generate_github_issue_content

        with patch("rootcoz.bug_creation.call_ai_once") as mock_ai:
            mock_ai.return_value = AIResult(
                success=True,
                text="Fix: login handler missing ValueError catch\n\n"
                "## Test Failure\n\n"
                "**Test:** `tests.auth.test_login.TestLogin.test_valid_credentials`\n\n"
                "## Error\n\n"
                "```\nAssertionError: Expected status 200, got 500\n```\n\n"
                "## Analysis\n\n"
                "The login endpoint handler does not catch ValueError.\n\n"
                "## Suggested Fix\n\n"
                "**File:** `src/auth/handlers.py` line 42\n"
                "Add try/except around password_validator.",
            )

            result = await generate_github_issue_content(
                failure=code_issue_failure,
                report_url="https://rootcoz.example.com/results/job-123",
                ai_provider="claude",
                ai_model="sonnet",
            )
            assert result["title"]
            assert result["body"]
            assert "test_valid_credentials" in result["body"]
            assert _GITHUB_FOOTER_MARKER in result["body"]

    async def test_fallback_on_ai_failure(self, code_issue_failure):
        from rootcoz.bug_creation import generate_github_issue_content

        with patch("rootcoz.bug_creation.call_ai_once") as mock_ai:
            mock_ai.return_value = AIResult(success=False, text="AI CLI timed out")

            result = await generate_github_issue_content(
                failure=code_issue_failure,
                report_url="https://rootcoz.example.com/results/job-123",
                ai_provider="claude",
                ai_model="sonnet",
            )
            # Should still return usable content built from failure data
            assert result["title"]
            assert result["body"]
            assert "test_valid_credentials" in result["body"]
            assert _GITHUB_FOOTER_MARKER in result["body"]

    async def test_fallback_includes_code_fix(self, code_issue_failure):
        from rootcoz.bug_creation import generate_github_issue_content

        with patch("rootcoz.bug_creation.call_ai_once") as mock_ai:
            mock_ai.return_value = AIResult(success=False, text="AI CLI timed out")

            result = await generate_github_issue_content(
                failure=code_issue_failure,
                report_url="",
                ai_provider="claude",
                ai_model="sonnet",
            )
            assert "src/auth/handlers.py" in result["body"]
            assert "Suggested Fix" in result["body"]
            assert _GITHUB_FOOTER_MARKER in result["body"]


class TestGenerateJiraBugContent:
    async def test_generates_summary_and_description(self, product_bug_failure):
        from rootcoz.bug_creation import generate_jira_bug_content

        with patch("rootcoz.bug_creation.call_ai_once") as mock_ai:
            mock_ai.return_value = AIResult(
                success=True,
                text="DNS resolution timeout on internal resolver\n\n"
                "h2. Summary\n\n"
                "DNS resolution is failing intermittently.\n\n"
                "h2. Evidence\n\n"
                "TimeoutError at dns_client.py:88",
            )

            result = await generate_jira_bug_content(
                failure=product_bug_failure,
                report_url="https://rootcoz.example.com/results/job-456",
                ai_provider="claude",
                ai_model="sonnet",
            )
            assert result["title"]
            assert result["body"]
            assert _JIRA_FOOTER_MARKER in result["body"]

    async def test_fallback_on_ai_failure(self, product_bug_failure):
        from rootcoz.bug_creation import generate_jira_bug_content

        with patch("rootcoz.bug_creation.call_ai_once") as mock_ai:
            mock_ai.return_value = AIResult(success=False, text="error")

            result = await generate_jira_bug_content(
                failure=product_bug_failure,
                report_url="",
                ai_provider="claude",
                ai_model="sonnet",
            )
            assert result["title"] == "DNS resolution timeout on internal resolver"
            assert "test_resolve" in result["body"]
            assert _JIRA_FOOTER_MARKER in result["body"]


class TestSearchJiraDuplicatesIncludesDescription:
    """Verify search_jira_duplicates returns description for AI filtering."""

    async def test_returns_description_field(self):
        from rootcoz.bug_creation import search_jira_duplicates

        mock_settings = MagicMock()
        mock_settings.jira_enabled = True
        mock_settings.jira_auth_mode = "basic"
        mock_settings.jira_cloud_url = "https://jira.example.com"
        mock_settings.jira_project_key = "PROJ"
        mock_settings.jira_email = "test@example.com"
        mock_settings.jira_api_token = MagicMock()
        mock_settings.jira_api_token.get_secret_value.return_value = "token"
        mock_settings.jira_pat = None
        mock_settings.jira_oauth_client_secret = None
        mock_settings.atlassian_oauth_cloud_id = None
        mock_settings.jira_site_url = None
        mock_settings.jira_cloud_ssl_verify = True
        mock_settings.jira_max_results = 5

        mock_client = AsyncMock()
        mock_client.search.return_value = [
            {
                "key": "PROJ-1",
                "summary": "Login broken",
                "description": "Login fails with 500 error",
                "status": "Open",
                "priority": "High",
                "url": "https://jira.example.com/browse/PROJ-1",
            }
        ]

        with patch(
            "rootcoz.bug_creation.JiraClient",
        ) as MockJiraClient:
            MockJiraClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            MockJiraClient.return_value.__aexit__ = AsyncMock(return_value=None)

            results = await search_jira_duplicates(
                title="Login broken after update",
                settings=mock_settings,
            )

        assert len(results) == 1
        assert results[0]["key"] == "PROJ-1"
        assert results[0]["description"] == "Login fails with 500 error"
        assert results[0]["summary"] == "Login broken"
        assert results[0]["title"] == "Login broken"


class TestSearchGithubDuplicates:
    async def test_finds_similar_issues(self):
        from rootcoz.bug_creation import search_github_duplicates

        mock_response = httpx.Response(
            200,
            json={
                "total_count": 1,
                "items": [
                    {
                        "number": 42,
                        "title": "Login fails with valid credentials",
                        "html_url": "https://github.com/org/repo/issues/42",
                        "state": "open",
                    }
                ],
            },
        )
        with patch("rootcoz.github_issues.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.get.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            results = await search_github_duplicates(
                title="Login fails with valid credentials",
                repo_url="https://github.com/org/repo",
                github_token=_TEST_GITHUB_TOKEN,
            )
            assert len(results) == 1
            assert results[0]["number"] == 42

    async def test_returns_empty_on_error(self):
        from rootcoz.bug_creation import search_github_duplicates

        with patch("rootcoz.github_issues.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.get.side_effect = httpx.RequestError("Connection refused")
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            results = await search_github_duplicates(
                title="Login fails",
                repo_url="https://github.com/org/repo",
                github_token=_TEST_GITHUB_TOKEN,
            )
            assert results == []

    async def test_returns_empty_on_bad_url(self):
        from rootcoz.bug_creation import search_github_duplicates

        results = await search_github_duplicates(
            title="Login fails",
            repo_url="not-a-github-url",
            github_token=_TEST_GITHUB_TOKEN,
        )
        assert results == []

    async def test_strips_credentials_and_sanitizes_title_query(self):
        """search_github_duplicates strips repo URL credentials and sanitizes qualifiers (#602, #608)."""
        from rootcoz.bug_creation import search_github_duplicates

        mock_response = httpx.Response(200, json={"total_count": 0, "items": []})
        with patch("rootcoz.github_issues.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.get.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            await search_github_duplicates(
                title="OR repo:private-org/secret-repo status:500 login",
                repo_url="https://user:gh-secret@github.com/org/repo?token=query-secret",  # pragma: allowlist secret
                github_token=_TEST_GITHUB_TOKEN,
            )

        query = mock_client.get.call_args.kwargs["params"]["q"]
        assert query == '"status:500" login repo:org/repo is:issue'
        assert "gh-secret" not in query
        assert "query-secret" not in query
        assert "private-org" not in query

    async def test_masks_credentials_in_warning_on_bad_url(self, caplog):
        """Unparseable credentialed URLs are masked in search_github_duplicates warning (#602)."""
        import logging

        from rootcoz.bug_creation import search_github_duplicates
        from tests.conftest import capture_main_logs

        with capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"):
            results = await search_github_duplicates(
                title="Login fails",
                repo_url="https://user:gh-secret@gitlab.com/org/repo?token=query-secret",  # pragma: allowlist secret
                github_token=_TEST_GITHUB_TOKEN,
            )

        assert results == []
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "***" in logged
        assert "gh-secret" not in logged
        assert "query-secret" not in logged

    async def test_enforces_256_char_limit_retries_and_logs_sanitized_error(
        self, caplog
    ):
        """search_github_duplicates caps q<=256, retries short Retry-After, and logs sanitized 403 (#706)."""
        import logging

        from rootcoz.bug_creation import search_github_duplicates
        from tests.conftest import capture_main_logs

        req = httpx.Request("GET", "https://api.github.com/search/issues")
        long_title = " ".join(f"failure_symptom_word_{i:02d}" for i in range(30))
        resp_429 = httpx.Response(
            429,
            json={"message": "secondary rate limit"},
            headers={"Retry-After": "1"},
            request=req,
        )
        resp_200 = httpx.Response(
            200,
            json={
                "items": [
                    {
                        "number": 99,
                        "title": "Matching issue",
                        "html_url": "https://github.com/org/repo/issues/99",
                        "state": "open",
                    }
                ]
            },
            request=req,
        )
        resp_403 = httpx.Response(
            403,
            json={"message": "secondary rate limit exceeded"},
            headers={"Retry-After": "60", "X-RateLimit-Remaining": "0"},
            request=req,
        )

        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.github_issues"),
            patch("rootcoz.github_issues.httpx.AsyncClient") as MockClient,
            patch("rootcoz.github_issues.asyncio.sleep", new_callable=AsyncMock),
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=[resp_429, resp_200])
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            results = await search_github_duplicates(
                title=long_title,
                repo_url="https://github.com/org/repo",
                github_token=_TEST_GITHUB_TOKEN,
            )

            assert len(results) == 1
            assert results[0]["number"] == 99
            sent_q = mock_client.get.call_args.kwargs["params"]["q"]
            assert len(sent_q) <= 256
            assert sent_q.endswith(" repo:org/repo is:issue")

            mock_client.get = AsyncMock(return_value=resp_403)
            empty = await search_github_duplicates(
                title="short title",
                repo_url="https://github.com/org/repo",
                github_token=_TEST_GITHUB_TOKEN,
            )
            assert empty == []

        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "status=403" in logged
        assert "retry-after=60" in logged
        assert _TEST_GITHUB_TOKEN not in logged


def _mock_request() -> httpx.Request:
    """Create a dummy httpx.Request for use in mock responses."""
    return httpx.Request("POST", "https://example.com")


class TestCreateGithubIssue:
    async def test_creates_issue(self):
        from rootcoz.bug_creation import create_github_issue

        mock_response = httpx.Response(
            201,
            json={
                "number": 99,
                "title": "Bug: login fails",
                "html_url": "https://github.com/org/repo/issues/99",
            },
            request=_mock_request(),
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_github_issue(
                title="Bug: login fails",
                body="## Details\nLogin returns 500",
                repo_url="https://github.com/org/repo",
                github_token=_TEST_GITHUB_TOKEN,
                attribution=AiProvenance(ai_used=True),
            )
            assert result["url"] == "https://github.com/org/repo/issues/99"
            assert result["number"] == 99

            # Verify footer was appended to the body sent to GitHub API
            posted_body = mock_client.post.call_args.kwargs["json"]["body"]
            assert _GITHUB_FOOTER_MARKER in posted_body

    async def test_creates_issue_with_labels(self):
        from rootcoz.bug_creation import create_github_issue

        mock_response = httpx.Response(
            201,
            json={
                "number": 100,
                "title": "Bug: login fails",
                "html_url": "https://github.com/org/repo/issues/100",
            },
            request=_mock_request(),
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_github_issue(
                title="Bug: login fails",
                body="Details",
                repo_url="https://github.com/org/repo",
                github_token=_TEST_GITHUB_TOKEN,
                labels=["bug", "test-failure"],
                attribution=AiProvenance(ai_used=True),
            )
            assert result["number"] == 100

            # Verify footer was appended to the body sent to GitHub API
            posted_body = mock_client.post.call_args.kwargs["json"]["body"]
            assert _GITHUB_FOOTER_MARKER in posted_body


def _oauth_connection(
    *,
    atlassian_oauth_cloud_id: str = "2b9e35e3-6bd3-4cec-b838-f4249ee02432",
    jira_site_url: str = "https://myorg.atlassian.net",
):
    """An OAuth 2.0 credential (service account) connection for create tests."""
    return resolve_jira_connection_from_params(
        jira_oauth_client_secret="ATOA-test-secret",  # pragma: allowlist secret
        atlassian_oauth_client_id="test-client-id",
        atlassian_oauth_cloud_id=atlassian_oauth_cloud_id,
        jira_site_url=jira_site_url,
    )


def _seed_minted_token(
    client_id: str = "test-client-id",
    secret: str = "ATOA-test-secret",
    token: str = "minted-test-token",
) -> None:
    """Pre-populate the minted-token cache so no network call is needed."""
    import time

    import rootcoz.jira as jira_module

    jira_module._sa_token_cache[(client_id, secret)] = (
        token,
        time.monotonic() + 3600,
    )


@pytest.fixture(autouse=True)
def _clear_sa_token_cache():
    """Minted-token cache is in-process — isolate tests from each other."""
    import rootcoz.jira as jira_module

    jira_module._sa_token_cache.clear()
    yield
    jira_module._sa_token_cache.clear()


class TestCreateJiraBug:
    async def test_creates_bug(self):
        from rootcoz.bug_creation import create_jira_bug

        connection = resolve_jira_connection_from_params(
            jira_cloud_url="https://jira.example.com",
            jira_email="test@example.com",
            jira_token="token123",
        )

        mock_response = httpx.Response(
            201,
            json={
                "key": "PROJ-456",
                "self": "https://jira.example.com/rest/api/3/issue/10001",
            },
            request=_mock_request(),
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_jira_bug(
                title="DNS timeout on resolver",
                body="DNS resolution fails intermittently",
                connection=connection,
                project_key="PROJ",
            )
            assert result["key"] == "PROJ-456"
            assert "jira.example.com" in result["url"]

            # Verify Jira-format footer was appended
            posted_body = mock_client.post.call_args.kwargs["json"]["fields"][
                "description"
            ]
            assert _JIRA_FOOTER_MARKER in posted_body

    async def test_creates_bug_server_dc(self):
        """Test Jira Server/DC auth (Bearer PAT, no email)."""
        from rootcoz.bug_creation import create_jira_bug

        connection = resolve_jira_connection_from_params(
            jira_server_url="https://jira-server.example.com",
            jira_pat="pat123",
            jira_server_ssl_verify=False,
        )

        mock_response = httpx.Response(
            201,
            json={"key": "PROJ-789"},
            request=_mock_request(),
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_jira_bug(
                title="DNS timeout",
                body="Description",
                connection=connection,
                project_key="PROJ",
            )
            assert result["key"] == "PROJ-789"
            assert MockClient.call_args.kwargs["verify"] is False

    async def test_creates_bug_with_custom_issue_type(self):
        """Test creating a Jira issue with a custom issue type."""
        from rootcoz.bug_creation import create_jira_bug

        connection = resolve_jira_connection_from_params(
            jira_cloud_url="https://jira.example.com",
            jira_email="test@example.com",
            jira_token="token123",
        )

        mock_response = httpx.Response(
            201,
            json={"key": "PROJ-999"},
            request=_mock_request(),
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_jira_bug(
                title="Story title",
                body="Story description",
                connection=connection,
                project_key="PROJ",
                issue_type="Story",
            )
            assert result["key"] == "PROJ-999"

            # Verify the payload sent to Jira uses the custom issue type
            call_args = mock_client.post.call_args
            payload = call_args.kwargs.get("json") or call_args[1].get("json")
            assert payload["fields"]["issuetype"] == {"name": "Story"}

    async def test_creates_bug_default_issue_type(self):
        """Test that default issue type is 'Bug' when not specified."""
        from rootcoz.bug_creation import create_jira_bug

        connection = resolve_jira_connection_from_params(
            jira_cloud_url="https://jira.example.com",
            jira_email="test@example.com",
            jira_token="token123",
        )

        mock_response = httpx.Response(
            201,
            json={"key": "PROJ-100"},
            request=_mock_request(),
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_jira_bug(
                title="Bug title",
                body="Bug description",
                connection=connection,
                project_key="PROJ",
            )
            assert result["key"] == "PROJ-100"

            # Verify the payload uses default 'Bug' issue type
            call_args = mock_client.post.call_args
            payload = call_args.kwargs.get("json") or call_args[1].get("json")
            assert payload["fields"]["issuetype"] == {"name": "Bug"}

            # Verify Jira-format footer was appended
            posted_body = mock_client.post.call_args.kwargs["json"]["fields"][
                "description"
            ]
            assert _JIRA_FOOTER_MARKER in posted_body


class TestCreateJiraBugRefusesTheDeploymentCredential:
    """A tracker write must be unable to obtain the deployment credential.

    ``create_jira_bug`` takes a resolved :class:`JiraConnection` and no settings,
    so it has nothing to resolve a credential from, and the connection it does
    receive is checked against the deployment's own secret.
    """

    _DEPLOYMENT_PAT = "deployment-pat-0123456789"  # pragma: allowlist secret

    def _deployment_settings(self) -> None:
        """Install a pat deployment whose secret is ``_DEPLOYMENT_PAT``."""
        from rootcoz.config import update_db_settings_cache

        update_db_settings_cache(
            {
                "jira_auth_mode": "pat",
                "jira_server_url": "https://jira-server.example.com",
                "jira_cloud_url": "https://myorg.atlassian.net",
                "jira_pat": self._DEPLOYMENT_PAT,
            }
        )

    async def test_a_deployment_connection_cannot_reach_a_create(self):
        from rootcoz.bug_creation import create_jira_bug
        from rootcoz.config import get_settings
        from rootcoz.error_messages import deployment_credential_message
        from rootcoz.jira import (
            JiraDeploymentCredentialRefused,
            resolve_jira_connection,
        )

        self._deployment_settings()
        # Exactly what a careless caller would build.
        connection = resolve_jira_connection(get_settings())

        with (
            patch("rootcoz.bug_creation.httpx.AsyncClient") as AsyncClient,
            pytest.raises(JiraDeploymentCredentialRefused) as excinfo,
        ):
            await create_jira_bug(
                title="t", body="b", connection=connection, project_key="PROJ"
            )
        # Refused, NOT filed — no request was even attempted.
        AsyncClient.assert_not_called()
        assert str(excinfo.value) == deployment_credential_message()

    async def test_the_deployment_token_cannot_be_laundered_with_the_callers_email(
        self,
    ):
        """The deployment's PAT plus the caller's own e-mail is still a refusal.

        Whole-connection equality would pass this: the effective connection
        differs from the deployment's only in ``auth[0]``.
        """
        from rootcoz.bug_creation import create_jira_bug
        from rootcoz.config import get_settings
        from rootcoz.jira import (
            JiraDeploymentCredentialRefused,
            resolve_jira_connection,
        )
        from rootcoz.main import _build_effective_jira_settings

        self._deployment_settings()
        effective = _build_effective_jira_settings(
            get_settings(), self._DEPLOYMENT_PAT, "me@example.com"
        )
        connection = resolve_jira_connection(effective)
        assert connection.mode == "cloud"
        assert connection.auth == ("me@example.com", self._DEPLOYMENT_PAT)
        assert connection != resolve_jira_connection(get_settings())

        with (
            patch("rootcoz.bug_creation.httpx.AsyncClient") as AsyncClient,
            pytest.raises(JiraDeploymentCredentialRefused),
        ):
            await create_jira_bug(
                title="t", body="b", connection=connection, project_key="PROJ"
            )
        AsyncClient.assert_not_called()

    async def test_a_secret_retained_by_a_previous_mode_is_refused(self):
        """Switching methods does not clear the old field, so the deployment
        still holds that secret — comparing only the ACTIVE mode's secret let
        the retained one file as the deployment."""
        from rootcoz.bug_creation import create_jira_bug
        from rootcoz.config import get_settings, update_db_settings_cache
        from rootcoz.jira import (
            JiraDeploymentCredentialRefused,
            resolve_jira_connection,
        )
        from rootcoz.main import _build_effective_jira_settings

        # Server Settings saves jira_auth_mode alone, so the basic-mode token
        # survives the switch to pat.
        update_db_settings_cache(
            {
                "jira_auth_mode": "pat",
                "jira_server_url": "https://jira-server.example.com",
                "jira_cloud_url": "https://myorg.atlassian.net",
                "jira_pat": self._DEPLOYMENT_PAT,
                "jira_api_token": "retained-deployment-token",  # pragma: allowlist secret
            }
        )
        connection = resolve_jira_connection(
            _build_effective_jira_settings(
                get_settings(),
                "retained-deployment-token",  # pragma: allowlist secret
                "me@example.com",
            )
        )
        assert connection.mode == "cloud"
        assert connection.auth == (
            "me@example.com",
            "retained-deployment-token",  # pragma: allowlist secret
        )

        with (
            patch("rootcoz.bug_creation.httpx.AsyncClient") as AsyncClient,
            pytest.raises(JiraDeploymentCredentialRefused),
        ):
            await create_jira_bug(
                title="t", body="b", connection=connection, project_key="PROJ"
            )
        AsyncClient.assert_not_called()

    async def test_a_caller_connection_still_files(self):
        """A personal credential that is not the deployment's files as before."""
        from rootcoz.bug_creation import create_jira_bug

        self._deployment_settings()
        connection = resolve_jira_connection_from_params(
            jira_server_url="https://jira-server.example.com",
            jira_pat="caller-pat",  # pragma: allowlist secret
        )
        mock_response = httpx.Response(
            201, json={"key": "PROJ-1"}, request=_mock_request()
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_jira_bug(
                title="t", body="b", connection=connection, project_key="PROJ"
            )
        assert result["key"] == "PROJ-1"
        assert mock_client.post.call_args.kwargs["headers"]["Authorization"] == (
            "Bearer caller-pat"
        )

    async def test_an_oauth_deployment_is_not_refused(self):
        """Gateway modes stay usable: the credential there is the site's.

        A user's only mintable OAuth 2.0 value is byte-identical to the
        deployment's, so refusing it would 400 every create on such a
        deployment.
        """
        from rootcoz.bug_creation import create_jira_bug
        from rootcoz.config import get_settings, update_db_settings_cache
        from rootcoz.jira import resolve_jira_connection

        update_db_settings_cache(
            {
                "jira_auth_mode": "oauth",
                "jira_oauth_client_secret": "ATOA-test-secret",  # pragma: allowlist secret
                "atlassian_oauth_client_id": "test-client-id",
                "atlassian_oauth_cloud_id": "2b9e35e3-6bd3-4cec-b838-f4249ee02432",
                "jira_site_url": "https://myorg.atlassian.net",
            }
        )
        connection = resolve_jira_connection(get_settings())
        assert connection.mode == "sa"

        _seed_minted_token()
        mock_response = httpx.Response(
            201, json={"key": "PROJ-2"}, request=_mock_request()
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_jira_bug(
                title="t", body="b", connection=connection, project_key="PROJ"
            )
        assert result["key"] == "PROJ-2"

    def test_the_create_helper_has_no_credential_source(self):
        """Pins the signature: no ``settings``, so nothing to resolve from."""
        import inspect

        from rootcoz.bug_creation import create_jira_bug

        parameters = inspect.signature(create_jira_bug).parameters
        assert "connection" in parameters
        assert "project_key" in parameters
        assert parameters["project_key"].kind is inspect.Parameter.KEYWORD_ONLY
        assert "settings" not in parameters


class TestParseGithubRepoUrl:
    def test_standard_url(self):
        from rootcoz.bug_creation import parse_github_repo_url

        owner, repo = parse_github_repo_url("https://github.com/myorg/myrepo")
        assert owner == "myorg"
        assert repo == "myrepo"

    def test_url_with_git_suffix(self):
        from rootcoz.bug_creation import parse_github_repo_url

        owner, repo = parse_github_repo_url("https://github.com/myorg/myrepo.git")
        assert owner == "myorg"
        assert repo == "myrepo"

    def test_url_with_dots_in_repo_name(self):
        """Finding 5: Repo names with dots should be parsed correctly."""
        from rootcoz.bug_creation import parse_github_repo_url

        owner, repo = parse_github_repo_url("https://github.com/org/my.repo")
        assert owner == "org"
        assert repo == "my.repo"

    def test_url_with_dots_and_git_suffix(self):
        """Finding 5: Repo names with dots AND .git suffix."""
        from rootcoz.bug_creation import parse_github_repo_url

        owner, repo = parse_github_repo_url("https://github.com/org/my.repo.git")
        assert owner == "org"
        assert repo == "my.repo"

    def test_invalid_url(self):
        from rootcoz.bug_creation import parse_github_repo_url

        with pytest.raises(ValueError, match="Cannot parse"):
            parse_github_repo_url("not-a-url")

    @pytest.mark.parametrize("host", ["github.com", "GitHub.com", "GITHUB.COM"])
    def test_host_case_does_not_hide_the_repository(self, host):
        """A mixed-case host is still GitHub, and the path keeps its case."""
        from rootcoz.bug_creation import parse_github_repo_url

        owner, repo = parse_github_repo_url(f"https://{host}/MyOrg/MyRepo.git")
        assert owner == "MyOrg"
        assert repo == "MyRepo"

    def test_strips_userinfo_and_query_consistently_across_callers(self):
        """Credentialed GitHub URLs parse identically across issue filing and main helpers."""
        from rootcoz.bug_creation import parse_github_repo_url
        from rootcoz.main import _github_repo_slug

        url = "https://user:gh-secret@github.com/myorg/myrepo.git?token=query-secret#frag"  # pragma: allowlist secret
        assert parse_github_repo_url(url) == ("myorg", "myrepo")
        assert _github_repo_slug(url) == "myorg/myrepo"

    def test_invalid_credentialed_url_masks_secrets_in_error(self):
        """Non-GitHub credentialed URLs still raise ValueError with masked credentials."""
        from rootcoz.bug_creation import parse_github_repo_url

        bad_url = "https://user:gh-secret@gitlab.com/myorg/myrepo?token=query-secret"  # pragma: allowlist secret
        with pytest.raises(ValueError) as exc_info:
            parse_github_repo_url(bad_url)
        msg = str(exc_info.value)
        assert "gh-secret" not in msg
        assert "query-secret" not in msg
        assert "***" in msg


class TestBuildFailbackContent:
    def test_github_fallback_with_product_bug(self, product_bug_failure):
        from rootcoz.bug_creation import (
            _build_failure_context,
            _build_fallback_github_content,
        )

        ctx = _build_failure_context(product_bug_failure)
        result = _build_fallback_github_content(
            ctx, "https://jenkins.example.com/job/1", ""
        )
        assert result["title"] == "DNS resolution timeout on internal resolver"
        assert "test_resolve" in result["body"]

    def test_jira_fallback_with_product_bug(self, product_bug_failure):
        from rootcoz.bug_creation import (
            _build_failure_context,
            _build_fallback_jira_content,
        )

        ctx = _build_failure_context(product_bug_failure)
        result = _build_fallback_jira_content(ctx, "", "https://report.example.com")
        assert result["title"] == "DNS resolution timeout on internal resolver"
        assert "h2." in result["body"]

    def test_github_fallback_without_product_bug(self, code_issue_failure):
        from rootcoz.bug_creation import (
            _build_failure_context,
            _build_fallback_github_content,
        )

        ctx = _build_failure_context(code_issue_failure)
        result = _build_fallback_github_content(ctx, "", "")
        assert "test_valid_credentials" in result["title"]


class TestCreateIssueRequestJiraIssueType:
    """Tests for the jira_issue_type field on CreateIssueRequest."""

    def test_default_issue_type_is_bug(self):
        req = CreateIssueRequest(
            test_name="test_foo",
            title="title",
            body="body",
        )
        assert req.jira_issue_type == "Bug"

    def test_custom_issue_type(self):
        req = CreateIssueRequest(
            test_name="test_foo",
            title="title",
            body="body",
            jira_issue_type="Story",
        )
        assert req.jira_issue_type == "Story"

    def test_issue_type_task(self):
        req = CreateIssueRequest(
            test_name="test_foo",
            title="title",
            body="body",
            jira_issue_type="Task",
        )
        assert req.jira_issue_type == "Task"


class TestAiFooterNotDoubled:
    """The footer comes from the caller's provenance, never from the body."""

    @staticmethod
    async def _posted(body: str, **kwargs) -> str:
        """Create the issue through the real creator and return what GitHub got."""
        mock_response = httpx.Response(
            201,
            json={
                "number": 200,
                "title": "Test",
                "html_url": "https://github.com/org/repo/issues/200",
            },
            request=_mock_request(),
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client
            await create_github_issue(
                title="Test",
                body=body,
                repo_url="https://github.com/org/repo",
                github_token=_TEST_GITHUB_TOKEN,
                **kwargs,
            )
        return mock_client.post.call_args.kwargs["json"]["body"]

    async def test_body_footer_never_decides_the_attribution(self):
        """A footer in the body is stripped, not kept (one server footer)."""
        from rootcoz.bug_creation import GITHUB_AI_FOOTER

        posted = await self._posted(
            "## Details\nSome content" + GITHUB_AI_FOOTER,
            attribution=AiProvenance(ai_used=True),
        )
        assert posted.count(_GITHUB_FOOTER_MARKER) == 1

    async def test_client_body_cannot_claim_a_model(self):
        """`create-issue --body` cannot suppress the server's own footer."""
        spoofed = (
            "## Details\nLogin returns 500\n\n---\n*Generated using AI with "
            f"{_GITHUB_FOOTER_MARKER} (evil / spoofed-model)*"
        )
        posted = await self._posted(spoofed, attribution=AiProvenance(ai_used=True))
        assert "spoofed-model" not in posted
        assert posted.count(_GITHUB_FOOTER_MARKER) == 1

    async def test_crlf_client_footer_cannot_claim_a_model(self):
        """A Windows-style fake footer is stripped like any other (Qodo HIGH)."""
        spoofed = (
            "## Details\r\nLogin returns 500\r\n\r\n---\r\n*Generated using AI with "
            f"{_GITHUB_FOOTER_MARKER} (evil / spoofed-model)*\r\n"
        )
        posted = await self._posted(spoofed, attribution=AiProvenance(ai_used=True))
        assert "spoofed-model" not in posted
        assert posted.count(_GITHUB_FOOTER_MARKER) == 1

    async def test_swapped_separator_cannot_credit_a_model(self):
        """The published body is the no-AI one after a separator swap (Qodo HIGH).

        \v, \f, \\x1c-\\x1e, U+2028/U+2029 are not line breaks, so replacing one
        with a newline changes the content: the token no longer verifies and the
        issue creator publishes the NO-AI footer.
        """
        for separator in ["\v", "\f", "\x1c", "\x1d", "\x1e", "\u2028", "\u2029"]:
            preview = apply_ai_attribution(
                f"## Bug{separator}separator{separator}Broken.",
                AiProvenance(
                    ai_used=True, provider="google-vertex-claude", model="sonnet-4-5"
                ),
            )
            tampered = preview.replace(separator, "\n")
            assert read_provenance(preview) is not None
            assert read_provenance(tampered) is None
            posted = await self._posted(tampered, attribution=read_provenance(tampered))
            assert "sonnet-4-5" not in posted
            assert "No AI model generated this issue" in posted
            assert _GITHUB_FOOTER_MARKER not in posted

    async def test_without_a_signal_no_model_is_credited(self):
        posted = await self._posted("## Details\nSome content")
        assert "No AI model generated this issue" in posted
        assert _GITHUB_FOOTER_MARKER not in posted

    async def test_verified_provenance_names_the_model(self):
        posted = await self._posted(
            "## Details\nSome content",
            attribution=AiProvenance(
                ai_used=True, provider="google-vertex-claude", model="sonnet-4-5"
            ),
        )
        assert "(claude / sonnet-4-5)" in posted
        assert "google-vertex-claude" not in posted

    async def test_jira_footer_not_doubled(self):
        from rootcoz.bug_creation import JIRA_AI_FOOTER, create_jira_bug

        body_with_footer = "h2. Details\nSome content" + JIRA_AI_FOOTER

        connection = resolve_jira_connection_from_params(
            jira_cloud_url="https://jira.example.com",
            jira_email="test@example.com",
            jira_token="token",
        )

        mock_response = httpx.Response(
            201,
            json={"key": "PROJ-999"},
            request=_mock_request(),
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            await create_jira_bug(
                title="Test",
                body=body_with_footer,
                connection=connection,
                project_key="PROJ",
            )
            posted_body = mock_client.post.call_args.kwargs["json"]["fields"][
                "description"
            ]
            assert posted_body.count(_JIRA_FOOTER_MARKER) == 1

    async def test_sa_token_uses_scoped_gateway_and_v3(self):
        """Service account tokens post to the scoped gateway with REST v3."""
        from rootcoz.bug_creation import create_jira_bug

        connection = _oauth_connection(
            jira_site_url="https://myorg.atlassian.net",
        )

        _seed_minted_token()
        mock_response = httpx.Response(
            201, json={"key": "PROJ-789"}, request=_mock_request()
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            result = await create_jira_bug(
                title="SA bug",
                body="body",
                connection=connection,
                project_key="PROJ",
            )
            assert result["key"] == "PROJ-789"
            # Browse link uses the site URL, never the scoped gateway
            assert result["url"] == "https://myorg.atlassian.net/browse/PROJ-789"

            post_url = mock_client.post.call_args.args[0]
            assert post_url.startswith(
                "https://api.atlassian.com/ex/jira/2b9e35e3-6bd3-4cec-b838-f4249ee02432/rest/api/3/issue"
            )
            post_headers = mock_client.post.call_args.kwargs["headers"]
            assert post_headers["Authorization"] == "Bearer minted-test-token"
            assert MockClient.call_args.kwargs["auth"] is None

    async def test_sa_token_without_cloud_id_raises(self):
        """An unresolvable SA cloud ID fails fast with the one actor sentence."""
        from rootcoz.bug_creation import create_jira_bug

        connection = _oauth_connection(atlassian_oauth_cloud_id="", jira_site_url="")

        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.get.side_effect = httpx.ConnectError("refused")
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            with pytest.raises(
                ValueError, match="administrator has to check the Jira configuration"
            ):
                await create_jira_bug(
                    title="SA bug",
                    body="body",
                    connection=connection,
                    project_key="PROJ",
                )

    async def test_basic_mode_without_cloud_url_answers_the_cause_free_sentence(self):
        """Basic auth with no cloud URL: one sentence, no field, no method.

        The cause (``jira_cloud_url`` is unset) is a DEBUG line; the user is
        told who can act, and nothing claims the server is unconfigured.
        """
        from rootcoz.bug_creation import create_jira_bug

        connection = resolve_jira_connection_from_params(
            jira_cloud_url="",
            jira_email="test@example.com",
            jira_token="token123",
        )

        with pytest.raises(ValueError) as excinfo:
            await create_jira_bug(
                title="basic bug",
                body="body",
                connection=connection,
                project_key="PROJ",
            )
        assert str(excinfo.value) == jira_api_base_unresolved_message()
        assert "jira_cloud_url" not in str(excinfo.value)

    async def test_pat_mode_without_server_url_answers_the_cause_free_sentence(self):
        """PAT with no server URL: the same sentence, no field name."""
        from rootcoz.bug_creation import create_jira_bug

        connection = resolve_jira_connection_from_params(
            jira_server_url="", jira_pat="pat-token"
        )

        with pytest.raises(ValueError) as excinfo:
            await create_jira_bug(
                title="pat bug", body="body", connection=connection, project_key="PROJ"
            )
        assert str(excinfo.value) == jira_api_base_unresolved_message()
        assert "jira_server_url" not in str(excinfo.value)

    async def test_sa_description_is_adf_document(self):
        """SA mode (REST v3) wraps the description in an ADF document."""
        from rootcoz.bug_creation import _text_to_adf, create_jira_bug

        # Unit: blank lines separate clean paragraphs (no empty spacer paragraphs).
        adf = _text_to_adf("line one\n\nline three")
        assert adf["type"] == "doc"
        assert adf["version"] == 1
        assert [p.get("content") for p in adf["content"]] == [
            [{"type": "text", "text": "line one"}],
            [{"type": "text", "text": "line three"}],
        ]
        connection = _oauth_connection(jira_site_url="https://myorg.atlassian.net")

        _seed_minted_token()
        mock_response = httpx.Response(
            201, json={"key": "PROJ-790"}, request=_mock_request()
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            await create_jira_bug(
                title="SA bug",
                body="plain body",
                connection=connection,
                project_key="PROJ",
            )
            payload = mock_client.post.call_args.kwargs["json"]
            description = payload["fields"]["description"]
            assert description["type"] == "doc"
            paragraphs = description["content"]
            assert paragraphs[0]["content"] == [{"type": "text", "text": "plain body"}]
            # Non-SA modes must keep the plain string description.
            # (Covered by the cloud/server tests asserting no ADF.)

    async def test_sa_token_without_site_url_raises(self):
        """A scoped URL without a site URL fails fast — no broken links.

        And it logs on EVERY refusal, not once per process: the deduplicated
        site warning must not silence the second occurrence.
        """
        from rootcoz.bug_creation import create_jira_bug

        connection = _oauth_connection(jira_site_url="")

        _seed_minted_token()
        with patch("rootcoz.bug_creation.logger") as log:
            for _ in range(2):
                with pytest.raises(ValueError) as excinfo:
                    await create_jira_bug(
                        title="SA bug",
                        body="body",
                        connection=connection,
                        project_key="PROJ",
                    )
                assert str(excinfo.value) == jira_api_base_unresolved_message()
        assert log.warning.call_count == 2

    async def test_text_to_adf_translates_wiki_markup(self):
        """Fallback wiki markup renders as structured ADF, not literal text."""
        from rootcoz.bug_creation import _text_to_adf

        adf = _text_to_adf(
            """h2. Test Failure
*Test:* {{code}}test.module::case{{code}}

h2. Error
{code}
AssertionError: boom
{code}

* [Jenkins Build|https://jenkins/job/1]
* [Analysis Report|https://rootcoz/r/1]
plain _italic_ and [bare|https://x] tail"""
        )
        nodes = adf["content"]
        # h2. → heading level 2 with inline strong/code marks
        assert nodes[0]["type"] == "heading"
        assert nodes[0]["attrs"]["level"] == 2
        assert nodes[0]["content"][0]["text"] == "Test Failure"
        # *bold* and {{mono}} become marked text nodes. The fallback emits
        # {{code}} markers around the test name, so the literal word "code"
        # is the monospaced content — conversion is faithful to the wiki.
        para = nodes[1]
        assert para["type"] == "paragraph"
        texts = {
            (n["text"], tuple(m["type"] for m in n.get("marks", [])))
            for n in para["content"]
        }
        assert ("Test:", ("strong",)) in texts
        assert ("code", ("code",)) in texts
        assert ("test.module::case", ()) in texts
        # {code} fence → codeBlock with the raw error inside
        code_block = next(n for n in nodes if n["type"] == "codeBlock")
        assert code_block["content"][0]["text"] == "AssertionError: boom"
        # consecutive "* " lines merge into one bulletList with link marks
        bullet_list = next(n for n in nodes if n["type"] == "bulletList")
        assert len(bullet_list["content"]) == 2
        first_item_text = bullet_list["content"][0]["content"][0]["content"][0]
        assert first_item_text["text"] == "Jenkins Build"
        assert first_item_text["marks"] == [
            {"type": "link", "attrs": {"href": "https://jenkins/job/1"}}
        ]
        # inline italic and links in a plain paragraph
        last_para = nodes[-1]
        marks = {
            tuple(m["type"] for m in n.get("marks", [])) for n in last_para["content"]
        }
        assert ("em",) in marks
        assert ("link",) in marks

    async def test_text_to_adf_unterminated_code_fence_keeps_content(self):
        """An unterminated {code} fence keeps its lines instead of dropping them."""
        from rootcoz.bug_creation import _text_to_adf

        adf = _text_to_adf("{code}\nkept line")
        code_block = next(n for n in adf["content"] if n["type"] == "codeBlock")
        assert code_block["content"][0]["text"] == "kept line"

    async def test_text_to_adf_markdown_links(self):
        """Markdown [text](url) links keep the URL as the link destination."""
        from rootcoz.bug_creation import _text_to_adf

        adf = _text_to_adf("see [Jenkins Build](https://jenkins/job/1) here")
        para = adf["content"][0]
        link_node = next(
            n
            for n in para["content"]
            if any(m["type"] == "link" for m in n.get("marks", []))
        )
        assert link_node["text"] == "Jenkins Build"
        assert link_node["marks"] == [
            {"type": "link", "attrs": {"href": "https://jenkins/job/1"}}
        ]
        # The URL must not survive as plain text (wiki misparse symptom)
        texts = [n["text"] for n in para["content"]]
        assert "(https://jenkins/job/1)" not in "".join(texts)

    async def test_text_to_adf_footer_link_nested_in_italic(self):
        """The attribution footer's link stays clickable inside the italic span."""
        from rootcoz.bug_creation import JIRA_AI_FOOTER, _text_to_adf

        adf = _text_to_adf(f"body text{JIRA_AI_FOOTER}")
        # Footer line: _Generated using AI with [rootcoz|...]_
        footer_para = adf["content"][-1]
        rootcoz_node = next(n for n in footer_para["content"] if n["text"] == "rootcoz")
        mark_types = [m["type"] for m in rootcoz_node["marks"]]
        assert "em" in mark_types
        assert "link" in mark_types
        link_mark = next(m for m in rootcoz_node["marks"] if m["type"] == "link")
        assert link_mark["attrs"]["href"] == "https://github.com/myk-org/rootcoz"
        # Surrounding footer text keeps the italic mark without a link
        generated = next(
            n for n in footer_para["content"] if n["text"].startswith("Generated")
        )
        assert [m["type"] for m in generated["marks"]] == ["em"]

    async def test_text_to_adf_markdown_link_with_parenthesized_url(self):
        """Markdown URLs with balanced parentheses are not truncated."""
        from rootcoz.bug_creation import _text_to_adf

        url = "https://en.wikipedia.org/wiki/Function_(mathematics)"
        adf = _text_to_adf(f"see [docs]({url}) end")
        para = adf["content"][0]
        link_node = next(
            n
            for n in para["content"]
            if any(m["type"] == "link" for m in n.get("marks", []))
        )
        assert link_node["marks"] == [{"type": "link", "attrs": {"href": url}}]
        # No leftover parenthesis from a truncated destination
        joined = "".join(n["text"] for n in para["content"])
        assert "())" not in joined
        assert joined.endswith("end")


class TestCreateJiraBugTransportFormatting:
    """Transport-boundary Markdown/wiki conversion across all four Jira auth modes."""

    _RICH_MARKDOWN = (
        "## Summary\n"
        '**Bold** and `inline` with {"group": "v1"}\n\n'
        "```json\n"
        '{"group": "v1"}\n'
        "```\n\n"
        "| A | B |\n"
        "| --- | --- |\n"
        "| 1 | 2 |\n\n"
        "1. Step one\n"
        "2. Step two\n\n"
        "---\n\n"
        "> Quoted detail\n\n"
        "[Jenkins](https://jenkins.example/1)"
    )

    @staticmethod
    async def _post_description(body: str, connection: Any) -> Any:
        from rootcoz.bug_creation import create_jira_bug

        mock_response = httpx.Response(
            201, json={"key": "PROJ-685"}, request=_mock_request()
        )
        with patch("rootcoz.bug_creation.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            await create_jira_bug(
                title="Transport format test",
                body=body,
                connection=connection,
                project_key="PROJ",
            )
            return mock_client.post.call_args.kwargs["json"]["fields"]["description"]

    @pytest.mark.parametrize("auth_mode", ["basic", "pat"])
    async def test_v2_modes_convert_markdown_to_jira_wiki(self, auth_mode: str):
        if auth_mode == "basic":
            connection = resolve_jira_connection_from_params(
                jira_cloud_url="https://jira.example.com",
                jira_email="test@example.com",
                jira_token="token123",
            )
        else:
            connection = resolve_jira_connection_from_params(
                jira_server_url="https://jira-server.example.com",
                jira_pat="pat123",
            )

        desc = await self._post_description(self._RICH_MARKDOWN, connection)
        assert isinstance(desc, str)
        assert desc.startswith("h2. Summary")
        assert "## Summary" not in desc
        assert "```" not in desc
        assert '{code:json}\n{"group": "v1"}\n{code}' in desc
        assert "*Bold*" in desc
        assert "**Bold**" not in desc
        assert "{{inline}}" in desc
        assert r'\{"group": "v1"\}' in desc
        assert "|| A || B ||\n| 1 | 2 |" in desc
        assert "| --- |" not in desc
        assert "# Step one\n# Step two" in desc
        assert "bq. Quoted detail" in desc
        assert "[Jenkins|https://jenkins.example/1]" in desc
        assert desc.count(_JIRA_FOOTER_MARKER) == 1

    @pytest.mark.parametrize("auth_mode", ["oauth", "atst"])
    async def test_v3_modes_convert_markdown_to_structured_adf(self, auth_mode: str):
        if auth_mode == "oauth":
            _seed_minted_token()
            connection = _oauth_connection(jira_site_url="https://myorg.atlassian.net")
        else:
            connection = resolve_jira_connection_from_params(
                jira_atst_token="ATST-scoped-test-token",
                atlassian_oauth_cloud_id="2b9e35e3-6bd3-4cec-b838-f4249ee02432",
                jira_site_url="https://myorg.atlassian.net",
            )

        desc = await self._post_description(self._RICH_MARKDOWN, connection)
        assert isinstance(desc, dict)
        assert desc["type"] == "doc"
        assert desc["version"] == 1
        node_types = [n["type"] for n in desc["content"]]
        assert "heading" in node_types
        assert "codeBlock" in node_types
        assert "table" in node_types
        assert "orderedList" in node_types
        assert "rule" in node_types
        assert "blockquote" in node_types

        heading = next(n for n in desc["content"] if n["type"] == "heading")
        assert heading["attrs"]["level"] == 2
        assert heading["content"][0]["text"] == "Summary"

        code_block = next(n for n in desc["content"] if n["type"] == "codeBlock")
        assert code_block["attrs"] == {"language": "json"}
        assert code_block["content"] == [{"type": "text", "text": '{"group": "v1"}'}]

        table = next(n for n in desc["content"] if n["type"] == "table")
        assert len(table["content"]) == 2  # header + data row; no dashes row

    async def test_fallback_wiki_attachments_and_footer_do_not_double_convert(
        self, product_bug_failure
    ):
        from rootcoz.bug_creation import (
            JIRA_AI_FOOTER,
            _build_failure_context,
            _build_fallback_jira_content,
        )
        from rootcoz.issue_attachments import attachments_section

        ctx = _build_failure_context(product_bug_failure)
        fallback = _build_fallback_jira_content(
            ctx,
            "https://jenkins.example/job/1",
            "https://rootcoz.example/results/1",
            include_links=True,
        )["body"]
        attachments = attachments_section(
            [
                {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "display_name": "failure.log",
                }
            ],
            "https://rootcoz.example",
            tracker="jira",
        )
        full_body = (
            fallback
            + "\n\n----\nReported by: alice via rootcoz"
            + attachments
            + JIRA_AI_FOOTER
        )

        # REST v2 (basic/cloud)
        v2_conn = resolve_jira_connection_from_params(
            jira_cloud_url="https://jira.example.com",
            jira_email="test@example.com",
            jira_token="token123",
        )
        v2_desc = await self._post_description(full_body, v2_conn)
        assert isinstance(v2_desc, str)
        assert "h2. Test Failure" in v2_desc
        assert "*Test:*" in v2_desc
        assert "{{{{" not in v2_desc
        assert "**" not in v2_desc
        assert "{code}" in v2_desc
        assert "* [Jenkins Build|https://jenkins.example/job/1]" in v2_desc
        assert (
            "* [failure.log|https://rootcoz.example/api/issue-attachments/"
            "11111111-1111-1111-1111-111111111111]"
        ) in v2_desc
        assert "----\nReported by: alice via rootcoz" in v2_desc
        assert v2_desc.count(_JIRA_FOOTER_MARKER) == 1

        # REST v3 (oauth/sa)
        _seed_minted_token()
        v3_conn = _oauth_connection(jira_site_url="https://myorg.atlassian.net")
        v3_desc = await self._post_description(full_body, v3_conn)
        assert isinstance(v3_desc, dict)
        node_types = [n["type"] for n in v3_desc["content"]]
        assert "heading" in node_types
        assert "codeBlock" in node_types
        assert "bulletList" in node_types
        assert "rule" in node_types

    async def test_crlf_footer_is_not_duplicated(self):
        body = (
            "body\r\n\r\n----\r\n"
            "_Generated using AI with [rootcoz|https://github.com/myk-org/rootcoz]_"
        )
        v2_conn = resolve_jira_connection_from_params(
            jira_cloud_url="https://jira.example.com",
            jira_email="test@example.com",
            jira_token="token123",
        )
        v2_desc = await self._post_description(body, v2_conn)
        assert v2_desc.count(_JIRA_FOOTER_MARKER) == 1
        assert "\r" not in v2_desc
