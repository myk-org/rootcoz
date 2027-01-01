"""Tests for bug creation module (AI content generation and external API calls)."""

from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pi_sidecar_client import AIResult

from rootcoz.attribution import AiProvenance
from rootcoz.jira import resolve_jira_connection_from_params
from rootcoz.models import (
    AnalysisDetail,
    CodeFix,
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


def _mock_request() -> httpx.Request:
    """Create a dummy httpx.Request for use in mock responses."""
    return httpx.Request("POST", "https://example.com")


@contextmanager
def _posting_json(payload: dict):
    """Patch bug_creation's HTTP client; yield (factory, poster) for a 201 reply."""
    response = httpx.Response(201, json=payload, request=_mock_request())
    with patch("rootcoz.bug_creation.httpx.AsyncClient") as factory:
        poster = AsyncMock()
        poster.post.return_value = response
        poster.__aenter__ = AsyncMock(return_value=poster)
        poster.__aexit__ = AsyncMock(return_value=False)
        factory.return_value = poster
        yield factory, poster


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

    async def test_fallback_on_ai_failure_keeps_code_fix(self, code_issue_failure):
        from rootcoz.bug_creation import generate_github_issue_content

        with patch("rootcoz.bug_creation.call_ai_once") as mock_ai:
            mock_ai.return_value = AIResult(success=False, text="AI CLI timed out")

            result = await generate_github_issue_content(
                failure=code_issue_failure,
                report_url="",
                ai_provider="claude",
                ai_model="sonnet",
            )
            # Should still return usable content built from failure data
            assert result["title"]
            assert "test_valid_credentials" in result["body"]
            assert "src/auth/handlers.py" in result["body"]
            assert "Suggested Fix" in result["body"]
            assert _GITHUB_FOOTER_MARKER in result["body"]

    @pytest.mark.parametrize(
        ("provider", "expected_call_type", "expected_tracker_label"),
        [
            ("github", "github_preview", "GitHub"),
            ("gitlab", "gitlab_preview", "GitLab"),
        ],
    )
    async def test_provider_sets_call_type_and_prompt_tracker(
        self,
        product_bug_failure,
        provider: str,
        expected_call_type: str,
        expected_tracker_label: str,
    ):
        from rootcoz.bug_creation import generate_github_issue_content

        with (
            patch(
                "rootcoz.bug_creation.make_once_usage_recorder", return_value=None
            ) as mock_recorder,
            patch("rootcoz.bug_creation.call_ai_once") as mock_ai,
        ):
            mock_ai.return_value = AIResult(
                success=True,
                text="Fix: failure title\n\n## Summary\n\nDetails",
            )
            result = await generate_github_issue_content(
                failure=product_bug_failure,
                report_url="https://rootcoz.example.com/results/job-123",
                ai_provider="claude",
                ai_model="sonnet",
                job_id="job-123",
                provider=provider,
            )

        assert result["title"] == "Fix: failure title"
        assert mock_recorder.call_args.kwargs["call_type"] == expected_call_type
        sent_prompt = mock_ai.call_args.args[0]
        assert f"generating a {expected_tracker_label} issue" in sent_prompt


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

    @pytest.mark.parametrize(
        ("repo_url", "side_effect"),
        [
            ("https://github.com/org/repo", httpx.RequestError("Connection refused")),
            ("not-a-github-url", None),
        ],
    )
    async def test_returns_empty_on_error_or_bad_url(self, repo_url, side_effect):
        from rootcoz.bug_creation import search_github_duplicates

        with patch("rootcoz.github_issues.httpx.AsyncClient") as MockClient:
            mock_client = AsyncMock()
            if side_effect is not None:
                mock_client.get.side_effect = side_effect
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = mock_client

            results = await search_github_duplicates(
                title="Login fails",
                repo_url=repo_url,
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


class TestCreateGithubIssue:
    @pytest.mark.parametrize("labels", [None, ["bug", "test-failure"]])
    async def test_creates_issue_appends_footer_and_forwards_labels(self, labels):
        from rootcoz.bug_creation import create_github_issue

        payload = {
            "number": 99,
            "title": "Bug: login fails",
            "html_url": "https://github.com/org/repo/issues/99",
        }
        with _posting_json(payload) as (_, poster):
            kwargs = {"labels": labels} if labels else {}
            result = await create_github_issue(
                title="Bug: login fails",
                body="## Details\nLogin returns 500",
                repo_url="https://github.com/org/repo",
                github_token=_TEST_GITHUB_TOKEN,
                attribution=AiProvenance(ai_used=True),
                **kwargs,
            )
        assert result["url"] == "https://github.com/org/repo/issues/99"
        assert result["number"] == 99
        # Footer was appended to the body sent to GitHub API
        posted = poster.post.call_args.kwargs["json"]
        assert _GITHUB_FOOTER_MARKER in posted["body"]
        assert posted.get("labels") == labels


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
    @pytest.mark.parametrize(
        ("mode", "expected_key"),
        [("cloud", "PROJ-456"), ("server-dc", "PROJ-789")],
    )
    async def test_creates_bug_across_auth_modes(self, mode, expected_key):
        """Cloud (basic) and Server/DC (Bearer PAT, no email) transports."""
        from rootcoz.bug_creation import create_jira_bug

        if mode == "cloud":
            connection = resolve_jira_connection_from_params(
                jira_cloud_url="https://jira.example.com",
                jira_email="test@example.com",
                jira_token="token123",
            )
        else:
            connection = resolve_jira_connection_from_params(
                jira_server_url="https://jira-server.example.com",
                jira_pat="pat123",
                jira_server_ssl_verify=False,
            )

        with _posting_json({"key": expected_key}) as (factory, poster):
            result = await create_jira_bug(
                title="DNS timeout on resolver",
                body="DNS resolution fails intermittently",
                connection=connection,
                project_key="PROJ",
            )
        assert result["key"] == expected_key
        if mode == "cloud":
            assert "jira.example.com" in result["url"]
            # Jira-format footer was appended
            posted_body = poster.post.call_args.kwargs["json"]["fields"]["description"]
            assert _JIRA_FOOTER_MARKER in posted_body
        else:
            assert factory.call_args.kwargs["verify"] is False

    @pytest.mark.parametrize(
        ("issue_type", "expected_name"), [(None, "Bug"), ("Story", "Story")]
    )
    async def test_issue_type_in_payload(self, issue_type, expected_name):
        """Default issue type is 'Bug' when not specified."""
        from rootcoz.bug_creation import create_jira_bug

        connection = resolve_jira_connection_from_params(
            jira_cloud_url="https://jira.example.com",
            jira_email="test@example.com",
            jira_token="token123",
        )
        with _posting_json({"key": "PROJ-999"}) as (_, poster):
            kwargs = {"issue_type": issue_type} if issue_type else {}
            await create_jira_bug(
                title="T",
                body="B",
                connection=connection,
                project_key="PROJ",
                **kwargs,
            )
        payload = poster.post.call_args.kwargs["json"]
        assert payload["fields"]["issuetype"] == {"name": expected_name}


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
        with _posting_json({"key": "PROJ-1"}) as (_, poster):
            result = await create_jira_bug(
                title="t", body="b", connection=connection, project_key="PROJ"
            )
        assert result["key"] == "PROJ-1"
        assert poster.post.call_args.kwargs["headers"]["Authorization"] == (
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
        with _posting_json({"key": "PROJ-2"}) as (_, _poster):
            result = await create_jira_bug(
                title="t", body="b", connection=connection, project_key="PROJ"
            )
        assert result["key"] == "PROJ-2"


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

        with _posting_json({"key": "PROJ-685"}) as (_, poster):
            await create_jira_bug(
                title="Transport format test",
                body=body,
                connection=connection,
                project_key="PROJ",
            )
            return poster.post.call_args.kwargs["json"]["fields"]["description"]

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
