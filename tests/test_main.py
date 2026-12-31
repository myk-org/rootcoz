"""Tests for FastAPI main application."""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import socket
import ssl
import sys
import threading
import time
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import aiosqlite
import httpx
import jenkins
import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import SecretStr

from rootcoz import storage
from rootcoz.auth.approval import (
    default_eligibility_check as _default_eligibility_check,
)
from rootcoz.auth.sso.base import (
    OAuthTokenBundle,
    decrypt_oauth_tokens,
    encrypt_oauth_tokens,
)
from rootcoz.config import Settings, clear_settings_cache, get_settings
from rootcoz.encryption import encrypt_sensitive_fields
from rootcoz.engine.core import AnalysisIncompleteError
from rootcoz.error_messages import (
    jira_api_base_unresolved_message,
    unavailable_sentence,
)
from rootcoz.models import (
    AiConfigEntry,
    AnalysisDetail,
    FailureAnalysis,
)
from rootcoz.sources.jenkins_source import JenkinsError
from tests.conftest import (
    admin_login,
    build_test_env,
    capture_main_logs,
    fake_spnego_module,
    fresh_spnego_record,
    make_app_client,
    make_test_client,
    principal_state,
)
from tests.test_auth import _assert_spa_page

# Fake credentials for tests — annotated once to suppress Ruff S105/S106 globally.
FAKE_JENKINS_PASSWORD = "not-a-real-password"  # pragma: allowlist secret
FAKE_GITHUB_TOKEN = "not-a-real-token"

# The submitted content and credential a create-github-issue test sends, so a
# log or detail that echoes either one can be asserted against.
_REPORT_GITHUB_TOKEN = "ghp_report_token_0123456789"  # pragma: allowlist secret
_REPORT_BODY = "REPORT-BODY-MUST-NOT-BE-LOGGED"
# A bare 40-hex run: no credential prefix, so only the length/shape rule of the
# audit heuristic can recognise it as a token.
_PASTED_HEX = "9f8e7d6c5b4a39281706f5e4d3c2b1a0ffee0011"  # pragma: allowlist secret


def _patch_preflight():
    """Patch _preflight_sidecar_check to always return True."""
    return patch(
        "rootcoz.main._preflight_sidecar_check",
        new_callable=AsyncMock,
        return_value=True,
    )


@contextmanager
def _with_github_issue_config(**extra_env: str):
    """Temporarily enable GitHub issue creation settings for tests."""
    from rootcoz.config import clear_settings_cache

    env = {
        "TESTS_REPO_URL": "https://github.com/org/repo",
        "GITHUB_TOKEN": "ghp_test",  # pragma: allowlist secret
        **extra_env,
    }
    with patch.dict(os.environ, env):
        clear_settings_cache()
        try:
            yield
        finally:
            clear_settings_cache()


@contextmanager
def _with_gitlab_issue_config(**extra_env: str):
    """Temporarily enable GitLab issue creation settings (with a server token) for tests."""
    from rootcoz.config import clear_settings_cache

    env = {
        "GITLAB_URL": "https://gitlab.example.com",
        "TESTS_REPO_URL": "https://gitlab.example.com/group/project",
        "GITLAB_TOKEN": "glpat-server-never-used",  # pragma: allowlist secret  # gitleaks:allow
        "ENABLE_GITLAB_ISSUES": "true",
        **extra_env,
    }
    with patch.dict(os.environ, env):
        clear_settings_cache()
        try:
            yield
        finally:
            clear_settings_cache()


@contextmanager
def _enable_feature(prop_name: str):
    """Context manager to enable a Settings boolean property for tests.

    Also patches the underlying raw fields that endpoint guards check directly
    (e.g. ``settings.tests_repo_url`` for GitHub, the per-method Jira fields
    for Jira — including a DB-cache ``jira_auth_mode`` pin, since the auth
    method is Server Settings only and never read from the environment).

    Usage::

        with _enable_feature("github_issues_enabled"):
            response = test_client.post(...)
    """
    from contextlib import ExitStack

    from rootcoz import config
    from rootcoz.config import clear_settings_cache

    # Map computed properties to the env vars that endpoint guards check
    raw_env_patches: dict[str, dict[str, str]] = {
        "github_issues_enabled": {
            "TESTS_REPO_URL": "https://github.com/test-org/test-repo",
            "GITHUB_TOKEN": "ghp_test_token",  # pragma: allowlist secret  # gitleaks:allow
            "ENABLE_GITHUB_ISSUES": "true",
        },
        "gitlab_issues_enabled": {
            "GITLAB_URL": "https://gitlab.example.com",
            "TESTS_REPO_URL": "https://gitlab.example.com/group/project",
            "GITLAB_TOKEN": "glpat-server-never-used",  # pragma: allowlist secret  # gitleaks:allow
            "ENABLE_GITLAB_ISSUES": "true",
        },
        "jira_enabled": {
            # JIRA_URL is the deprecated alias — it fills both per-method
            # URL fields when their canonical env vars are unset.
            "JIRA_URL": "https://jira.example.com",
            "JIRA_EMAIL": "user@example.com",
            "JIRA_PROJECT_KEY": "TEST",
            "JIRA_API_TOKEN": "test_jira_token",
            "ENABLE_JIRA_ISSUES": "true",
        },
    }
    # DB-only pins applied on top of the env patches (jira_auth_mode is
    # never read from the environment — see Settings sources).
    db_pins: dict[str, dict[str, str]] = {
        "jira_enabled": {"jira_auth_mode": "basic"},
    }

    with ExitStack() as stack:
        # Patch the computed property
        stack.enter_context(
            patch.object(
                Settings,
                prop_name,
                new_callable=PropertyMock,
                return_value=True,
            )
        )
        # Also patch env vars so newly-created Settings instances have raw fields set
        env_overrides = raw_env_patches.get(prop_name, {})
        if env_overrides:
            stack.enter_context(patch.dict(os.environ, env_overrides))
        pins = db_pins.get(prop_name, {})
        if pins:
            stack.enter_context(patch.dict(config._db_settings_cache, pins))
        clear_settings_cache()
        try:
            yield
        finally:
            clear_settings_cache()


def _build_jenkins_request_params(
    body,
    merged,
    ai_provider: str,
    ai_model: str,
    peer_ai_configs_resolved: list | None = None,
) -> dict:
    """Build encrypted Jenkins request_params (mirrors former main helper)."""
    from rootcoz.config import parse_repo_ref
    from rootcoz.encryption import encrypt_sensitive_fields
    from rootcoz.engine.core import resolve_additional_repos
    from rootcoz.main import (
        _apply_base_analysis_overrides,
        _build_base_request_params,
    )
    from rootcoz.request_resolution import resolve_tests_repo_token
    from rootcoz.rootcoz_repo_settings import resolve_tests_repo_url
    from rootcoz.sources.jenkins_source import JenkinsSource

    resolved_tests_repo = resolve_tests_repo_url(body, merged)
    resolved_tests_repo, tests_repo_ref = parse_repo_ref(resolved_tests_repo)
    resolved_tests_repo_token = (
        resolve_tests_repo_token(body, merged) if resolved_tests_repo else ""
    )
    resolved_additional = resolve_additional_repos(body, merged)
    params = _build_base_request_params(
        ai_provider,
        ai_model,
        peer_ai_configs_resolved,
        tests_repo_url=resolved_tests_repo,
        tests_repo_token=resolved_tests_repo_token,
        tests_repo_ref=tests_repo_ref,
        additional_repos=resolved_additional,
    )
    _apply_base_analysis_overrides(params, body, merged)
    JenkinsSource.build_request_params(body, merged, params)
    params["analysis_type"] = "jenkins"
    params["raw_prompt"] = getattr(body, "raw_prompt", None) or ""
    params["issue_prompt"] = getattr(body, "issue_prompt", None) or ""
    return encrypt_sensitive_fields(params)


def _build_wait_settings(**overrides) -> Settings:
    """Build a Settings instance with common waiting-test defaults.

    Accepts keyword overrides that are applied on top of a fresh Settings dump.

    Usage::

        merged = _build_wait_settings(
            jenkins_url="https://jenkins.example.com",
            wait_for_completion=True,
        )
    """
    settings_dict = Settings().model_dump(mode="python")
    settings_dict.update(overrides)
    return Settings.model_validate(settings_dict)


def _unconfigured_jira_settings() -> Settings:
    """A deployment with no Jira connection at all (issue #536's reporter state).

    Every Jira field is pinned empty: the host's ``JIRA_URL``/``JIRA_CLOUD_ID``
    aliases must not configure the deployment under test.
    """
    return _build_wait_settings(
        jira_auth_mode="",
        jira_cloud_url="",
        jira_server_url="",
        jira_site_url="",
        jira_email="",
        jira_api_token=None,
        jira_pat=None,
        jira_oauth_client_secret=None,
        jira_atst_token=None,
        atlassian_oauth_client_id="",
        atlassian_oauth_cloud_id="",
        jira_project_key="PROJ",
    )


_TEST_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_TEST_ENCRYPTION_KEY = "test-encryption-key-for-hmac"  # pragma: allowlist secret


@pytest.fixture
def mock_settings(temp_db_path: Path):
    """Mock settings for tests."""
    env = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "testuser",
        "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
        "GEMINI_API_KEY": "test-key",  # pragma: allowlist secret
        "DB_PATH": str(temp_db_path),
        "ADMIN_KEY": _TEST_ADMIN_KEY,  # pragma: allowlist secret
        "ROOTCOZ_ENCRYPTION_KEY": _TEST_ENCRYPTION_KEY,  # pragma: allowlist secret
        "REQUIRE_APPROVAL": "false",
    }
    with patch.dict(os.environ, env, clear=True):
        # Clear the settings memo and DB settings cache
        from rootcoz.config import clear_db_settings_cache

        clear_db_settings_cache()
        try:
            yield
        finally:
            clear_db_settings_cache()


_ADMIN_AUTH_HEADERS = {"Authorization": f"Bearer {_TEST_ADMIN_KEY}"}


async def _tracker_user(name: str, **tokens: str) -> dict[str, str]:
    """Auth headers for a registered account whose row holds *tokens*.

    The bootstrap ``admin`` has no ``users`` row, so every tracker route that
    reads the caller's stored credential needs a real account.
    """
    username, api_key = await storage.create_user(name, role="reviewer")
    if tokens:
        await storage.save_user_tokens(username, **tokens)
    return {"Authorization": f"Bearer {api_key}"}


def _mock_releases_response(releases):
    from rootcoz import main

    return httpx.Response(
        200, json=releases, request=httpx.Request("GET", main._RELEASES_LIST_URL)
    )


def _mock_async_client(MockClient, response=None, error=None):
    """Wire a patched ``httpx.AsyncClient`` to one canned response or error."""
    instance = AsyncMock()
    if error is not None:
        instance.get.side_effect = error
    else:
        instance.get.return_value = response
    MockClient.return_value.__aenter__ = AsyncMock(return_value=instance)
    MockClient.return_value.__aexit__ = AsyncMock(return_value=False)
    return instance


def _gh_release(version: str, name: str = "", body: str = "body") -> dict[str, Any]:
    """A GitHub API release dict (tag_name keeps or drops the v prefix)."""
    return {
        "tag_name": version,
        "name": name or version,
        "body": body,
        "published_at": "",
        "html_url": "",
    }


def _settings_item(test_client, key: str) -> dict[str, Any]:
    """One item from GET /api/admin/settings metadata by key."""
    response = test_client.get("/api/admin/settings")
    assert response.status_code == 200
    return next(s for s in response.json() if s["key"] == key)


def _no_key_providers(monkeypatch) -> None:
    """Pin sidecar key-provider discovery to an empty answer.

    ``ai_client.get_sidecar_client`` is a module-level bound name the autouse
    sidecar fixture does not patch, so a dev machine with a live sidecar would
    otherwise feed real provider IDs into AMBIENT_AUTH_PROVIDERS validation.
    """
    monkeypatch.setattr(
        "rootcoz.ai_client.supported_key_providers", AsyncMock(return_value=[])
    )


def _provider_auth_status(monkeypatch, configured: dict[str, bool]) -> None:
    """Pin the sidecar's per-provider auth status for AMBIENT_AUTH_PROVIDERS.

    Only the providers in *configured* are registered: any other id answers
    the sidecar's 404, exactly as an unregistered provider does in production.
    """

    async def _status(provider: str) -> dict[str, Any]:
        configured_ids = {name.lower(): state for name, state in configured.items()}
        if provider.lower() not in configured_ids:
            request = httpx.Request("GET", f"http://sidecar/models/{provider}/status")
            raise httpx.HTTPStatusError(
                "provider not registered",
                request=request,
                response=httpx.Response(404, request=request),
            )
        return {
            "provider": provider,
            "registered": True,
            "authStatus": {"configured": configured_ids[provider.lower()]},
        }

    monkeypatch.setattr(
        "pi_sidecar_client.get_sidecar_client",
        lambda: SimpleNamespace(get_model_provider_status=_status),
    )


def _scoped_to_thread(predicate, handler):
    """Intercept matching ``asyncio.to_thread`` calls; forward all others untouched.

    Prevents ``TestClient`` background lifespan tasks (such as startup workspace
    reclaim calling ``_purge_legacy_http_tools_dumps`` on the portal thread) from
    polluting or hanging tests that patch the process-global ``asyncio.to_thread``.
    """
    real_to_thread = asyncio.to_thread

    async def _wrapper(func, *args, **kwargs):
        if predicate(func):
            return await handler(func, *args, **kwargs)
        return await real_to_thread(func, *args, **kwargs)

    return _wrapper


@pytest.fixture
def test_client(mock_settings, temp_db_path: Path):
    """Create a test client with mocked dependencies.

    Includes admin Bearer auth headers so endpoints that require
    authentication (all non-public paths) work out of the box.
    Mocks list_models and check_sidecar_available to prevent tests
    from hitting a real sidecar service.
    """
    with patch.object(storage, "DB_PATH", temp_db_path):
        from starlette.testclient import TestClient

        from rootcoz import ai_client
        from rootcoz.main import app

        ai_client.update_model_catalog(
            [
                {"provider": "claude", "id": "test-model"},
                {"provider": "claude", "id": "opus"},
                {"provider": "gemini", "id": "pro"},
            ]
        )
        with TestClient(app, headers=_ADMIN_AUTH_HEADERS) as client:
            yield client
        ai_client.update_model_catalog(None)


class TestHealthEndpoint:
    """Tests for /health, /api/version, and /api/releases/latest."""

    def test_health_and_version_endpoints(self, test_client, monkeypatch) -> None:
        """/health answers 200/405; /api/version requires auth and optionally includes build metadata."""
        assert test_client.get("/health").json() == {"status": "healthy"}
        assert test_client.post("/health").status_code == 405

        for name in (
            "ROOTCOZ_BUILD_COMMIT",
            "ROOTCOZ_BUILD_REF",
            "ROOTCOZ_BUILD_BUILT_AT",
        ):
            monkeypatch.delenv(name, raising=False)
        bare = test_client.get("/api/version")
        assert bare.status_code == 200
        assert set(bare.json()) == {"version"} and bare.json()["version"]

        commit = "d6a1f3c9e8b7a6f5d4c3b2a1f0e9d8c7b6a5f4e3"  # pragma: allowlist secret
        monkeypatch.setenv("ROOTCOZ_BUILD_COMMIT", commit)
        monkeypatch.setenv("ROOTCOZ_BUILD_REF", "latest")
        monkeypatch.setenv("ROOTCOZ_BUILD_BUILT_AT", "2026-01-02T03:04:05Z")
        with_build = test_client.get("/api/version")
        assert with_build.status_code == 200
        assert with_build.json()["build"] == {
            "commit": commit,
            "ref": "latest",
            "built_at": "2026-01-02T03:04:05Z",
            "label": "latest@d6a1f3c",
        }
        assert (
            test_client.get("/api/version", headers={"Authorization": ""}).status_code
            == 401
        )

    def test_parse_and_compare_versions(self) -> None:
        """_parse_version and _is_newer_release enforce semver and prerelease ordering."""
        from rootcoz.main import _is_newer_release, _parse_version

        for valid in ("4.7.0", "4.7", "v4.7.0", "4.7.0-dev1", "4.7.0+build.5", "0.0.1"):
            assert _parse_version(valid) is not None
        for invalid in ("", "banana", "unknown", "v"):
            assert _parse_version(invalid) is None
            assert _is_newer_release(invalid, "4.7.0") is None
            assert _is_newer_release("4.7.0", invalid) is None

        for newer, older in (
            ("4.7.0", "4.6.9"),
            ("4.10.0", "4.9.0"),
            ("5.0.0", "4.99.99"),
            ("4.7.0", "4.7.0-rc1"),
            ("4.7.0", "4.7.0.dev1"),
            ("4.7.10", "4.7.9"),
            ("4.7.0-rc2", "4.7.0-rc1"),
            ("4.7.0-rc.10", "4.7.0-rc.9"),
            ("4.7.0-rc9", "4.7.0-rc10"),
            ("4.7.0-beta", "4.7.0-alpha"),
            ("4.7.0-alpha", "4.7.0-1"),
            ("4.7.0-rc.1.2", "4.7.0-rc.1"),
        ):
            assert _is_newer_release(newer, older) is True, (newer, older)
            assert _is_newer_release(older, newer) is False, (older, newer)

    @pytest.mark.parametrize(
        ("server_version", "releases", "expected_update", "expected_running_latest"),
        [
            ("4.6.0", [_gh_release("4.7.0", "v4.7.0")], True, False),
            ("4.7.0", [_gh_release("4.7.0", "v4.7.0")], False, True),
            ("4.7.0", [_gh_release("4.7", "v4.7")], False, True),
            ("4.7", [_gh_release("v4.7.0", "v4.7.0")], False, True),
            ("4.7.0.dev1", [_gh_release("4.7.0", "v4.7.0")], True, False),
            ("4.7.0", [_gh_release("4.7.0-rc1", "v4.7.0-rc1")], False, False),
            ("4.7.0-rc1", [_gh_release("4.7.0-rc1", "v4.7.0-rc1")], False, True),
            ("4.7.0-rc1", [_gh_release("4.7.0", "v4.7.0")], True, False),
            ("4.7.0.post1", [_gh_release("4.7.0", "v4.7.0")], False, True),
            ("4.7.0+local", [_gh_release("4.7.0", "v4.7.0")], False, True),
            ("4.7.0.post1", [_gh_release("4.7.1", "v4.7.1")], True, False),
            ("unknown", [_gh_release("4.7.0", "v4.7.0")], None, None),
            ("4.6.0", [], None, None),
        ],
    )
    def test_release_payload_version_equivalence_and_update_flags(
        self,
        server_version: str,
        releases: list[dict[str, Any]],
        expected_update: bool | None,
        expected_running_latest: bool | None,
    ) -> None:
        from rootcoz import main

        with patch.object(main, "_get_app_version", return_value=server_version):
            payload = main._release_payload(releases)
        assert payload["server_version"] == server_version
        assert payload["update_available"] is expected_update
        assert payload["running_latest"] is expected_running_latest
        if not releases:
            assert payload["version"] == "" and payload["releases"] == []

    @pytest.mark.parametrize(
        ("server_version", "since", "releases", "expected_versions", "expected_top"),
        [
            (
                "4.7.0",
                None,
                [
                    _gh_release("v4.7.2", "v4.7.2", "n2"),
                    _gh_release("v4.7.1", "v4.7.1", "n1"),
                ],
                ["4.7.2", "4.7.1"],
                "4.7.2",
            ),
            (
                "4.7.2",
                "4.7",
                [_gh_release("v4.7.2"), _gh_release("v4.7.1"), _gh_release("v4.7.0")],
                ["4.7.2", "4.7.1"],
                "4.7.2",
            ),
            (
                "4.7.1",
                "garbage",
                [_gh_release("v4.7.2"), _gh_release("v4.7.1")],
                ["4.7.2"],
                "4.7.2",
            ),
            (
                "4.7.2",
                None,
                [_gh_release("v4.7.2"), _gh_release("v4.7.1")],
                [],
                "4.7.2",
            ),
            (
                "4.7.0",
                None,
                [_gh_release(f"v4.7.{i}") for i in range(17, 0, -1)],
                [f"4.7.{i}" for i in range(17, 2, -1)],
                "4.7.17",
            ),
            (
                "4.7.0",
                "4.7.2",  # rollback clamps since down to server
                [_gh_release("v4.7.2"), _gh_release("v4.7.1")],
                ["4.7.2", "4.7.1"],
                "4.7.2",
            ),
            (
                "4.7.0",
                "4.6.0",  # nag mode ignores stale since older than server
                [_gh_release("v4.7.2"), _gh_release("v4.7.1"), _gh_release("v4.7.0")],
                ["4.7.2", "4.7.1"],
                "4.7.2",
            ),
            (
                "4.7.2",
                "4.7.0",  # what's new mode aggregates from since
                [_gh_release("v4.7.2"), _gh_release("v4.7.1"), _gh_release("v4.7.0")],
                ["4.7.2", "4.7.1"],
                "4.7.2",
            ),
            (
                "4.7.0",
                None,
                [_gh_release("v4.7.1"), _gh_release("v4.7.2")],  # out-of-order
                ["4.7.2", "4.7.1"],
                "4.7.2",
            ),
            (
                "4.7.0",
                None,
                [_gh_release("not-a-version"), _gh_release("v4.7.2")],
                ["4.7.2"],
                "4.7.2",
            ),
        ],
    )
    def test_release_payload_aggregation_clamping_and_ordering(
        self,
        server_version: str,
        since: str | None,
        releases: list[dict[str, Any]],
        expected_versions: list[str],
        expected_top: str,
    ) -> None:
        from rootcoz import main

        with patch.object(main, "_get_app_version", return_value=server_version):
            payload = main._release_payload(releases, since=since)
        assert [r["version"] for r in payload["releases"]] == expected_versions
        assert payload["version"] == expected_top

    def test_release_payload_normalizes_null_fields(self) -> None:
        from rootcoz import main

        releases = [
            _gh_release("v4.7.2", "v4.7.2", "notes 4.7.2"),
            {
                **_gh_release("v4.7.1"),
                "body": None,
                "name": None,
                "published_at": None,
                "html_url": None,
            },
        ]
        with patch.object(main, "_get_app_version", return_value="4.7.0"):
            payload = main._release_payload(releases)
        entry = payload["releases"][1]
        assert entry["version"] == "4.7.1"
        assert (
            entry["body"],
            entry["name"],
            entry["published_at"],
            entry["html_url"],
        ) == (
            "",
            "",
            "",
            "",
        )

    def test_releases_latest_endpoint_paging_cache_and_fallback(
        self, test_client
    ) -> None:
        """Fetches list, filters drafts/prereleases, walks prerelease pages, caches per since, falls back on outage."""
        from rootcoz import main

        # 1. Filters prereleases & drafts and caches across ?since= queries
        github_releases = [
            _gh_release("v4.7.2", "v4.7.2", "notes 4.7.2"),
            {**_gh_release("v4.7.1-rc1"), "prerelease": True},
            {**_gh_release("v4.7.0-draft"), "draft": True},
            _gh_release("v4.7.1", "v4.7.1", "notes 4.7.1"),
            _gh_release("v4.7.0"),
        ]
        with (
            patch.dict(main._release_cache, {}, clear=True),
            patch.object(main, "_get_app_version", return_value="4.7.2"),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
        ):
            inst = _mock_async_client(
                MockClient, _mock_releases_response(github_releases)
            )
            first = test_client.get("/api/releases/latest").json()
            second = test_client.get("/api/releases/latest?since=4.7.0").json()
        inst.get.assert_called_once()
        assert inst.get.call_args.args[0] == main._RELEASES_LIST_URL
        assert (
            inst.get.call_args.kwargs["params"]["per_page"] == main._RELEASES_PER_PAGE
        )
        assert [r["version"] for r in first["releases"]] == []
        assert [r["version"] for r in second["releases"]] == ["4.7.2", "4.7.1"]

        # 2. Walks past a full page of prereleases to find stable releases
        prerelease_page = [
            {**_gh_release(f"v4.7.{i}-rc1"), "prerelease": True}
            for i in range(main._RELEASES_PER_PAGE)
        ]
        stable_page = [_gh_release("v4.7.2"), _gh_release("v4.7.1")]
        with (
            patch.dict(main._release_cache, {}, clear=True),
            patch.object(main, "_get_app_version", return_value="4.7.0"),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
        ):
            inst = _mock_async_client(MockClient)
            inst.get.side_effect = [
                _mock_releases_response(prerelease_page),
                _mock_releases_response(stable_page),
            ]
            paged = test_client.get("/api/releases/latest?since=4.7.0").json()
        assert [r["version"] for r in paged["releases"]] == ["4.7.2", "4.7.1"]
        assert (
            inst.get.call_count == 2
            and inst.get.call_args_list[1].kwargs["params"]["page"] == 2
        )

        # 3. Stale cache served on outage; cold outage returns empty payload
        with (
            patch.dict(
                main._release_cache,
                {
                    "releases": [_gh_release("v4.7.2"), _gh_release("v4.7.1")],
                    "fetched_at": 0,
                },
                clear=True,
            ),
            patch.object(main, "_get_app_version", return_value="4.7.0"),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
        ):
            _mock_async_client(MockClient, error=httpx.ConnectError("boom"))
            stale_resp = test_client.get("/api/releases/latest?since=4.7.0").json()
        assert [r["version"] for r in stale_resp["releases"]] == ["4.7.2", "4.7.1"]

        with (
            patch.dict(main._release_cache, {}, clear=True),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
        ):
            _mock_async_client(MockClient, error=httpx.ConnectError("boom"))
            cold_resp = test_client.get("/api/releases/latest").json()
        assert cold_resp["version"] == "" and cold_resp["releases"] == []

    @pytest.mark.parametrize(
        ("token", "expect_auth", "malformed"),
        [
            ("  ghp_srv_tok  ", "Bearer ghp_srv_tok", False),  # gitleaks:allow
            (None, None, False),
            ("   ", None, False),
            ("ghp_part1\nghp_part2", None, True),
            ("ghp_part1\udc80ghp_part2", None, True),
        ],
    )
    def test_releases_latest_token_headers_and_malformed_secret_safety(
        self,
        test_client,
        caplog,
        token: str | None,
        expect_auth: str | None,
        malformed: bool,
    ) -> None:
        """Valid token sends Bearer without leaking; blank omits header; malformed never leaks to logs/cache."""
        from rootcoz import main

        with (
            patch.dict(main._release_cache, {}, clear=True),
            patch.object(main, "_get_app_version", return_value="4.7.0"),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
            patch("rootcoz.main._time") as mock_time,
            patch("rootcoz.main.get_settings") as mock_settings,
            capture_main_logs(
                caplog, level=logging.DEBUG, bypass_duplicate_filter=True
            ),
        ):
            mock_settings.return_value.github_token = (
                None if token is None else SecretStr(token)
            )
            inst = _mock_async_client(
                MockClient, _mock_releases_response([_gh_release("v4.7.2")])
            )
            mock_time.monotonic.return_value = 100.0
            resp = test_client.get("/api/releases/latest")
            assert resp.status_code == 200
            if malformed:
                assert resp.json()["version"] == "" and inst.get.call_count == 0
                assert "Failed to fetch GitHub releases" in caplog.text
                assert "ghp_part1" not in caplog.text
                assert "ghp_part1" not in repr(main._release_cache)
                mock_time.monotonic.return_value = 110.0
                assert test_client.get("/api/releases/latest").status_code == 200
                assert inst.get.call_count == 0
            else:
                expected_headers = {"Accept": "application/vnd.github.v3+json"}
                if expect_auth:
                    expected_headers["Authorization"] = expect_auth
                    assert "ghp_srv_tok" not in resp.text
                assert inst.get.call_args.kwargs["headers"] == expected_headers

    def test_releases_latest_failure_cooldown_rotation_and_payload_guards(
        self, test_client
    ) -> None:
        """Failure cooldown caches digests, resets on token rotation, preserves stale on bad JSON, ignores hostile ?since=."""
        from rootcoz import main

        forbidden = httpx.Response(
            403, json={}, request=httpx.Request("GET", main._RELEASES_LIST_URL)
        )
        # 1. Cold failure cooldown caches digest (not raw token), then recovers after TTL
        with (
            patch.dict(main._release_cache, {}, clear=True),
            patch.object(main, "_get_app_version", return_value="4.7.0"),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
            patch("rootcoz.main._time") as mock_time,
            patch("rootcoz.main.get_settings") as mock_settings,
        ):
            mock_settings.return_value.github_token = SecretStr(
                "ghp_srv_tok"
            )  # gitleaks:allow
            inst = _mock_async_client(MockClient, forbidden)
            mock_time.monotonic.return_value = 100.0
            assert test_client.get("/api/releases/latest").json()["version"] == ""
            assert (
                main._release_cache["failed_token_digest"]
                == hashlib.sha256(b"ghp_srv_tok").hexdigest()
            )
            assert "ghp_srv_tok" not in repr(main._release_cache)
            mock_time.monotonic.return_value = 130.0
            assert test_client.get("/api/releases/latest").json()["version"] == ""
            assert inst.get.call_count == 1
            inst.get.return_value = _mock_releases_response([_gh_release("v4.7.2")])
            mock_time.monotonic.return_value = 100.0 + main._RELEASE_FAILURE_TTL + 1.0
            assert test_client.get("/api/releases/latest").json()["version"] == "4.7.2"
            assert inst.get.call_count == 2 and "failed_at" not in main._release_cache

        # 2. Stale cache during cooldown re-filters per ?since= without retrying
        with (
            patch.dict(
                main._release_cache,
                {
                    "releases": [_gh_release("v4.7.2"), _gh_release("v4.7.1")],
                    "fetched_at": 100.0,
                },
                clear=True,
            ),
            patch.object(main, "_get_app_version", return_value="4.7.2"),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
            patch("rootcoz.main._time") as mock_time,
        ):
            inst = _mock_async_client(MockClient, error=httpx.ConnectError("boom"))
            mock_time.monotonic.return_value = 4000.0
            assert [
                r["version"]
                for r in test_client.get("/api/releases/latest?since=4.7.0").json()[
                    "releases"
                ]
            ] == ["4.7.2", "4.7.1"]
            mock_time.monotonic.return_value = 4010.0
            assert [
                r["version"]
                for r in test_client.get("/api/releases/latest?since=4.7.1").json()[
                    "releases"
                ]
            ] == ["4.7.2"]
            assert inst.get.call_count == 1

        # 3. Rotating or clearing GITHUB_TOKEN invalidates active cooldown immediately
        with (
            patch.dict(main._release_cache, {}, clear=True),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
            patch("rootcoz.main._time") as mock_time,
            patch("rootcoz.main.get_settings") as mock_settings,
        ):
            inst = _mock_async_client(MockClient, error=httpx.ConnectError("boom"))
            mock_settings.return_value.github_token = None
            mock_time.monotonic.return_value = 100.0
            test_client.get("/api/releases/latest")
            mock_settings.return_value.github_token = SecretStr(
                "ghp_rotated"
            )  # gitleaks:allow
            inst.get.side_effect = None
            inst.get.return_value = _mock_releases_response([_gh_release("v4.7.2")])
            mock_time.monotonic.return_value = 105.0
            assert test_client.get("/api/releases/latest").json()["version"] == "4.7.2"
            assert inst.get.call_count == 2
            main._release_cache.clear()
            mock_settings.return_value.github_token = SecretStr(
                "ghp_bad"
            )  # gitleaks:allow
            inst.get.side_effect = httpx.ConnectError("boom")
            mock_time.monotonic.return_value = 200.0
            test_client.get("/api/releases/latest")
            mock_settings.return_value.github_token = None
            inst.get.side_effect = None
            inst.get.return_value = _mock_releases_response([_gh_release("v4.7.2")])
            mock_time.monotonic.return_value = 205.0
            assert test_client.get("/api/releases/latest").json()["version"] == "4.7.2"
            assert "Authorization" not in inst.get.call_args.kwargs["headers"]

        # 4. Unexpected upstream JSON preserves stale cache; hostile ?since= never poisons cache
        stale = [_gh_release("v4.7.2")]
        for bad_payload in (
            {},
            [{"tag_name": 123}],
            [{"tag_name": "v9.9.9", "body": 123}],
        ):
            with (
                patch.dict(
                    main._release_cache,
                    {"releases": stale, "fetched_at": 0},
                    clear=True,
                ),
                patch.object(main, "_get_app_version", return_value="4.7.0"),
                patch("rootcoz.main.httpx.AsyncClient") as MockClient,
                patch("rootcoz.main._time") as mock_time,
            ):
                _mock_async_client(
                    MockClient,
                    httpx.Response(
                        200,
                        json=bad_payload,
                        request=httpx.Request("GET", main._RELEASES_LIST_URL),
                    ),
                )
                mock_time.monotonic.return_value = 5000.0
                assert (
                    test_client.get("/api/releases/latest").json()["version"] == "4.7.2"
                )
                assert main._release_cache["releases"] == stale
                assert main._release_cache["failed_at"] == 5000.0

        async def _hostile_since():
            return (
                await main.get_latest_release(since="9" * 5000),
                await main.get_latest_release(since="1." * 50000 + "1"),
            )

        with (
            patch.dict(main._release_cache, {}, clear=True),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
            patch("rootcoz.main._time") as mock_time,
        ):
            _mock_async_client(
                MockClient, _mock_releases_response([_gh_release("v4.7.2")])
            )
            mock_time.monotonic.return_value = 6000.0
            r1, r2 = asyncio.run(_hostile_since())
            assert r1.status_code == 200 and r2.status_code == 200
            assert "failed_at" not in main._release_cache

    def test_releases_latest_concurrent_cold_failures_coalesce_under_lock(
        self, test_client
    ) -> None:
        """Concurrent cold-cache callers make one upstream attempt."""
        from rootcoz import main

        real_async_client = httpx.AsyncClient

        async def _run() -> None:
            gate = asyncio.Event()
            entered = asyncio.Event()

            async def _gated_failure(*args: Any, **kwargs: Any) -> None:
                entered.set()
                await gate.wait()
                raise httpx.ConnectError("boom")

            with (
                patch.dict(main._release_cache, {}, clear=True),
                patch("rootcoz.main.httpx.AsyncClient") as MockClient,
            ):
                inst = _mock_async_client(MockClient)
                inst.get.side_effect = _gated_failure
                transport = httpx.ASGITransport(app=main.app)
                async with real_async_client(
                    transport=transport, base_url="http://test"
                ) as client:
                    tasks = [
                        asyncio.create_task(client.get("/api/releases/latest"))
                        for _ in range(5)
                    ]
                    await asyncio.wait_for(entered.wait(), 5)
                    done, _ = await asyncio.wait(tasks, timeout=0.2)
                    assert done == set() and inst.get.call_count == 1
                    gate.set()
                    responses = await asyncio.gather(*tasks)
                assert all(
                    r.status_code == 200 and r.json()["version"] == ""
                    for r in responses
                )
                assert inst.get.call_count == 1

        asyncio.run(_run())


class TestAnalyzeEndpoint:
    """Tests for the /analyze endpoint."""

    def test_analyze_async_returns_queued(self, test_client) -> None:
        """Test that async analyze returns queued status."""
        with patch("rootcoz.main._process_ci_source_analysis"):
            response = test_client.post(
                "/analyze",
                json={
                    "type": "jenkins",
                    "job_name": "test",
                    "build_number": 123,
                    "tests_repo_url": "https://github.com/example/repo",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
            )
            assert response.status_code == 202
            data = response.json()
            assert data["status"] == "queued"
            assert data["base_url"] == ""
            assert data["result_url"].startswith("/results/")

    def test_a_refused_initial_write_starts_no_analysis(self, test_client) -> None:
        """#419: nothing is started for a job whose initial state was not written.

        The initial write is refused when the row holds a payload this build
        cannot decode, and the enqueue must not spawn the analysis then: no write
        of this build could record the status it starts with.
        """
        with (
            patch(
                "rootcoz.main.save_result",
                side_effect=storage.UnsupportedResultEncoding("newer build"),
            ),
            patch("rootcoz.main._process_ci_source_analysis") as process,
            pytest.raises(storage.UnsupportedResultEncoding),
        ):
            test_client.post(
                "/analyze",
                json={
                    "type": "jenkins",
                    "job_name": "test",
                    "build_number": 123,
                    "tests_repo_url": "https://github.com/example/repo",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
            )
        process.assert_not_called()

    def test_analyze_invalid_build_number(self, test_client) -> None:
        """Test that invalid build number returns 422."""
        response = test_client.post(
            "/analyze",
            json={
                "type": "jenkins",
                "job_name": "test",
                "build_number": "not-a-number",
                "tests_repo_url": "https://github.com/example/repo",
            },
        )
        assert response.status_code == 422

    def test_analyze_account_id_shaped_cloud_id_rejected(self, test_client) -> None:
        """Account-ID-shaped (org:uuid) cloud IDs are rejected with a 422.

        The shape is a frequent mistake (account ID pasted as cloud ID) —
        without the check the analysis later fails with a confusing
        HTTP 404 from the api.atlassian.com gateway (#365).
        """
        response = test_client.post(
            "/analyze",
            json={
                "type": "jenkins",
                "job_name": "test",
                "build_number": 123,
                "tests_repo_url": "https://github.com/example/repo",
                "atlassian_oauth_cloud_id": (
                    "712020:f0a60b32-1a2b-3c4d-5e6f-789012345678"
                ),
            },
        )
        assert response.status_code == 422
        detail = str(response.json())
        assert "atlassian_oauth_cloud_id" in detail
        assert "account ID" in detail
        assert "tenant_info" in detail

    def test_analyze_plain_uuid_cloud_id_accepted(self, test_client) -> None:
        """A plain-UUID cloud ID passes request validation."""
        with patch("rootcoz.main._process_ci_source_analysis"):
            response = test_client.post(
                "/analyze",
                json={
                    "type": "jenkins",
                    "job_name": "test",
                    "build_number": 123,
                    "tests_repo_url": "https://github.com/example/repo",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                    "atlassian_oauth_cloud_id": (
                        "2b9e35e3-6bd3-4cec-b838-f4249ee02432"
                    ),
                },
            )
            assert response.status_code == 202

    def test_analyze_accepts_tests_repo_url_with_ref(self, test_client) -> None:
        """Test that tests_repo_url with ':ref' suffix is accepted (no URL validation).

        AI may be deferred to .rootcoz/settings.json when a tests repo is set,
        so missing server AI no longer returns 400 at submit time.
        """
        response = test_client.post(
            "/analyze",
            json={
                "type": "jenkins",
                "job_name": "test",
                "build_number": 123,
                "tests_repo_url": "https://github.com/org/repo:develop",
            },
        )
        # Queued (AI deferred) or 400 only if Jenkins/other validation fails first.
        # Must not be 422 from URL validation.
        assert response.status_code in (202, 400)
        if response.status_code == 400:
            assert "URL" not in response.json()["detail"]
        else:
            assert "job_id" in response.json()

    def test_analyze_missing_required_field(self, test_client) -> None:
        """Test that missing required field returns 422."""
        response = test_client.post(
            "/analyze",
            json={
                "type": "jenkins",
                "job_name": "test",
            },
        )
        assert response.status_code == 422

    def test_analyze_missing_ai_provider_returns_400(self, test_client) -> None:
        """Test that missing AI provider returns 400 before queuing."""
        # mock_settings has no AI_PROVIDER/AI_MODEL, so settings.ai_provider is empty
        response = test_client.post(
            "/analyze",
            json={
                "type": "jenkins",
                "job_name": "test",
                "build_number": 123,
                "ai_model": "test-model",
            },
        )
        assert response.status_code == 400
        assert "AI provider" in response.json()["detail"]

    def test_analyze_always_saves_request_params(self, test_client) -> None:
        """request_params is persisted even when wait_for_completion is False.

        The status page needs AI provider/model and peer configs from
        request_params regardless of whether the job is resumable.
        """
        with patch("rootcoz.main._process_ci_source_analysis"):
            response = test_client.post(
                "/analyze",
                json={
                    "type": "jenkins",
                    "job_name": "test-job",
                    "build_number": 42,
                    "ai_provider": "claude",
                    "ai_model": "opus",
                    "wait_for_completion": False,
                },
            )
            assert response.status_code == 202
            job_id = response.json()["job_id"]

            result_resp = test_client.get(f"/results/{job_id}")
            assert result_resp.status_code in (200, 202)
            result_data = result_resp.json()["result"]
            assert "request_params" in result_data, (
                "request_params must always be saved, not only for waiting jobs"
            )
            assert result_data["request_params"]["ai_provider"] == "claude"
            assert result_data["request_params"]["ai_model"] == "opus"


class TestBaseUrlDetection:
    """Tests for base URL detection using PUBLIC_BASE_URL and header rejection."""

    _ANALYZE_BODY: ClassVar[dict[str, object]] = {
        "type": "jenkins",
        "job_name": "test",
        "build_number": 1,
        "ai_provider": "claude",
        "ai_model": "test-model",
    }

    @pytest.mark.parametrize(
        ("public_base_url", "headers", "expected_base"),
        [
            (
                "https://myapp.example.com",
                {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "other.example.com"},
                "https://myapp.example.com",
            ),
            ("https://myapp.example.com:8443/", {}, "https://myapp.example.com:8443"),
            (
                None,
                {
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "evil.com/<script>alert(1)</script>",
                    "X-Forwarded-Port": "443",
                    "X-Forwarded-Prefix": "/hijacked",
                },
                "",
            ),
        ],
    )
    def test_base_url_from_public_base_url_or_empty(
        self,
        test_client,
        monkeypatch,
        public_base_url: str | None,
        headers: dict[str, str],
        expected_base: str,
    ) -> None:
        if public_base_url is not None:
            monkeypatch.setenv("PUBLIC_BASE_URL", public_base_url)
        else:
            monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
        clear_settings_cache()
        try:
            with patch("rootcoz.main._process_ci_source_analysis"):
                resp = test_client.post(
                    "/analyze", json=self._ANALYZE_BODY, headers=headers
                )
        finally:
            clear_settings_cache()
        assert resp.status_code == 202
        data = resp.json()
        assert data["base_url"] == expected_base
        expected_prefix = f"{expected_base}/results/" if expected_base else "/results/"
        assert data["result_url"].startswith(expected_prefix)


def _post_analyze_queued(test_client, payload: dict) -> tuple[dict, AsyncMock]:
    """Post to /analyze, assert 202/queued, and return (response_data, mock).

    Patches ``_process_ci_source_analysis`` with an ``AsyncMock``, sends the
    *payload* to ``POST /analyze``, asserts the response is 202 with
    ``status == "queued"``, and returns the parsed JSON **and** the mock so
    callers can inspect call args when needed.
    """
    with patch(
        "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
    ) as mock_process:
        response = test_client.post("/analyze", json=payload)
        assert response.status_code == 202
        data = response.json()
        assert data["status"] == "queued"
        return data, mock_process


class TestAnalyzeFailuresAndFileEndpoints:
    """Tests for POST /analyze with type=raw and type=file."""

    SAMPLE_XML = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<testsuite name="TestSuite" tests="2" failures="1" errors="0">'
        '<testcase classname="tests.test_auth" name="test_login" time="0.5">'
        '<failure message="assert False" type="AssertionError">at tests/test_auth.py:42</failure>'
        '</testcase><testcase classname="tests.test_auth" name="test_logout" time="0.1"/></testsuite>'
    )
    SAMPLE_XML_NO_FAILURES = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<testsuite name="TestSuite" tests="1" failures="0" errors="0">'
        '<testcase classname="tests.test_auth" name="test_ok" time="0.1"/></testsuite>'
    )

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "type": "raw",
                "failures": [
                    {
                        "test_name": "test_foo",
                        "error_message": "assert False",
                        "stack_trace": "File test.py, line 10",
                    },
                    {
                        "test_name": "test_baz",
                        "error_message": "assert False",
                        "stack_trace": "File test.py, line 10",
                    },
                ],
                "ai_provider": "claude",
                "ai_model": "test-model",
            },
            {
                "type": "file",
                "raw_xml": SAMPLE_XML,
                "ai_provider": "claude",
                "ai_model": "test-model",
            },
            {
                "type": "file",
                "raw_xml": SAMPLE_XML_NO_FAILURES,
                "ai_provider": "claude",
                "ai_model": "test-model",
            },
            {
                "type": "file",
                "raw_xml": "this is not valid xml <<<<",
                "ai_provider": "claude",
                "ai_model": "test-model",
            },
        ],
    )
    def test_raw_and_file_requests_queue_202(
        self, test_client, payload: dict[str, Any]
    ) -> None:
        data, _ = _post_analyze_queued(test_client, payload)
        assert (
            "job_id" in data
            and data["base_url"] == ""
            and data["result_url"].startswith("/results/")
        )

    @pytest.mark.parametrize(
        ("payload", "expected_status", "expected_snippet"),
        [
            (
                {
                    "type": "raw",
                    "failures": [],
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                422,
                "",
            ),
            (
                {"type": "raw", "ai_provider": "claude", "ai_model": "test-model"},
                422,
                "",
            ),
            (
                {
                    "type": "file",
                    "raw_xml": SAMPLE_XML,
                    "failures": [
                        {"test_name": "test_foo", "error_message": "assert False"}
                    ],
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                422,
                "",
            ),
            (
                {
                    "type": "raw",
                    "failures": [{"test_name": "t", "error_message": "e"}],
                    "ai_model": "test-model",
                },
                400,
                "AI provider",
            ),
            (
                {
                    "type": "raw",
                    "failures": [{"test_name": "t", "error_message": "e"}],
                    "ai_provider": "claude",
                },
                400,
                "AI model",
            ),
        ],
    )
    def test_raw_and_file_validation_errors(
        self,
        test_client,
        payload: dict[str, Any],
        expected_status: int,
        expected_snippet: str,
    ) -> None:
        resp = test_client.post("/analyze", json=payload)
        assert resp.status_code == expected_status
        if expected_snippet:
            assert expected_snippet in resp.json()["detail"]


class TestFileAndRawJobNaming:
    """Tests for JUnit suite-name & explicit job_name handling on file/raw sources (#637, #733)."""

    NAMED_XML = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<testsuite name="qe-ui-check-submit" tests="2" failures="1">'
        '<testcase classname="tests.ui" name="test_submit" time="0.2">'
        '<failure message="boom">traceback</failure>'
        "</testcase>"
        '<testcase classname="tests.ui" name="test_ok" time="0.1"/>'
        "</testsuite>"
    )
    UNNAMED_XML = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<testsuite tests="1" failures="1">'
        '<testcase classname="tests.ui" name="test_submit" time="0.2">'
        '<failure message="boom">traceback</failure></testcase></testsuite>'
    )
    HOSTILE_SUITE_XML = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<testsuite name="../../etc/passwd" tests="1" failures="1">'
        '<testcase classname="tests.ui" name="test_submit" time="0.2">'
        '<failure message="boom">traceback</failure></testcase></testsuite>'
    )
    _FAILURES: ClassVar[list[dict[str, str]]] = [
        {"test_name": "tests.raw.test_one", "error": "boom"}
    ]

    @pytest.mark.parametrize("endpoint", ["/analyze", "/submit"])
    @pytest.mark.parametrize(
        ("base_payload", "expected_exact", "expected_prefix"),
        [
            ({"type": "file", "raw_xml": NAMED_XML}, "qe-ui-check-submit", None),
            (
                {"type": "file", "raw_xml": NAMED_XML, "job_name": "my-explicit-suite"},
                "my-explicit-suite",
                None,
            ),
            (
                {
                    "type": "file",
                    "raw_xml": '<testsuite name="file-analysis" tests="1" failures="1"><testcase name="t1"><failure message="b"/></testcase></testsuite>',
                },
                "file-analysis",
                None,
            ),
            ({"type": "file", "raw_xml": UNNAMED_XML}, None, "file-analysis-"),
            ({"type": "file", "raw_xml": HOSTILE_SUITE_XML}, None, "file-analysis-"),
            (
                {"type": "raw", "job_name": "my-raw-job", "failures": _FAILURES},
                "my-raw-job",
                None,
            ),
            (
                {"type": "raw", "job_name": "raw-analysis", "failures": _FAILURES},
                "raw-analysis",
                None,
            ),
            ({"type": "raw", "failures": _FAILURES}, None, "raw-analysis-"),
        ],
    )
    def test_file_and_raw_display_name_resolution(
        self,
        test_client,
        endpoint: str,
        base_payload: dict[str, Any],
        expected_exact: str | None,
        expected_prefix: str | None,
    ) -> None:
        payload = dict(base_payload)
        if endpoint == "/analyze":
            payload.update({"ai_provider": "claude", "ai_model": "test-model"})
        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mock_process:
            resp = test_client.post(endpoint, json=payload)
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]
        expected = expected_exact or f"{expected_prefix}{job_id[:8]}"
        assert mock_process.await_args.kwargs["display_name"] == expected
        stored = test_client.get(f"/results/{job_id}").json()["result"]
        assert stored["job_name"] == expected
        assert stored["display_name"] == expected

    @pytest.mark.parametrize("endpoint", ["/analyze", "/submit"])
    @pytest.mark.parametrize("src_type", ["file", "raw"])
    @pytest.mark.parametrize(
        "hostile_name",
        [
            "../etc/passwd",
            "folder/job",
            "folder\\job",
            "suite..name",
            "suite\x00evil",
            "<script>alert(1)</script>",
            "x" * 501,
            "   ",
        ],
    )
    def test_hostile_explicit_job_name_rejected_422(
        self, test_client, endpoint: str, src_type: str, hostile_name: str
    ) -> None:
        payload: dict[str, Any] = {"type": src_type, "job_name": hostile_name}
        if src_type == "file":
            payload["raw_xml"] = self.NAMED_XML
        else:
            payload["failures"] = self._FAILURES
        if endpoint == "/analyze":
            payload.update({"ai_provider": "claude", "ai_model": "test-model"})
        assert test_client.post(endpoint, json=payload).status_code == 422

    def test_file_suite_name_flows_to_dashboard_export_history_and_thread_offload(
        self, test_client, tmp_path
    ) -> None:
        from rootcoz.main import (
            _build_export_context,
            _process_ci_source_analysis,
            _purge_legacy_http_tools_dumps,
            _resolve_request_display_name,
        )
        from rootcoz.models import UnifiedAnalyzeRequest
        from rootcoz.sources.file_source import FileSource
        from rootcoz.storage import get_test_history, populate_failure_history

        # Thread offload + reanalyze round-trip
        body_model = UnifiedAnalyzeRequest(
            type="file", raw_xml=self.NAMED_XML, job_name="explicit-suite"
        )
        params = FileSource.build_request_params(body_model, None, {})
        assert FileSource.restore_reanalyze_fields(params) == {
            "raw_xml": self.NAMED_XML,
            "job_name": "explicit-suite",
        }
        test_tid = threading.get_ident()
        calls: list[object] = []

        async def _fake_to_thread(func, *args, **kwargs):
            calls.append(func)
            return func(*args, **kwargs)

        # Regression guard (#813): a concurrent portal-thread startup reclaim
        # calling _purge_legacy_http_tools_dumps must be forwarded cleanly and
        # must not pollute the spy's recorded calls.
        from concurrent.futures import ThreadPoolExecutor

        legacy_dump = tmp_path / ".stale.rootcoz-http-tools.json"
        legacy_dump.write_text("{}", encoding="utf-8")

        with (
            patch(
                "rootcoz.main.asyncio.to_thread",
                side_effect=_scoped_to_thread(
                    lambda _func: threading.get_ident() == test_tid, _fake_to_thread
                ),
            ),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            bg_future = pool.submit(
                asyncio.run,
                asyncio.to_thread(_purge_legacy_http_tools_dumps, tmp_path),
            )
            dn, is_fb = asyncio.run(
                _resolve_request_display_name(
                    UnifiedAnalyzeRequest(type="file", raw_xml=self.NAMED_XML)
                )
            )
            bg_future.result(timeout=5)
        assert not legacy_dump.exists()
        assert (dn, is_fb) == ("qe-ui-check-submit", False)
        assert calls == [FileSource.resolve_display_name]

        # End-to-end /submit -> dashboard -> export context -> test history
        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mock_process:
            resp = test_client.post(
                "/submit", json={"type": "file", "raw_xml": self.NAMED_XML}
            )
        job_id = resp.json()["job_id"]
        asyncio.run(_process_ci_source_analysis(**mock_process.await_args.kwargs))
        result = test_client.get(f"/results/{job_id}").json()
        assert result["status"] == "completed"
        assert result["result"]["job_name"] == "qe-ui-check-submit"
        dash = [
            j for j in test_client.get("/api/dashboard").json() if j["job_id"] == job_id
        ]
        assert len(dash) == 1 and dash[0]["job_name"] == "qe-ui-check-submit"
        ctx = asyncio.run(
            _build_export_context(
                job_id=job_id,
                result_data=result["result"],
                settings=get_settings(),
                fetch_history=False,
                fetch_tracked_in_links=False,
            )
        )
        assert ctx.job_name == "qe-ui-check-submit"
        asyncio.run(populate_failure_history(job_id, result["result"]))
        hist = asyncio.run(
            get_test_history("tests.ui.test_submit", job_name="qe-ui-check-submit")
        )
        assert hist["failures"] == 1
        assert hist["recent_runs"][0]["job_name"] == "qe-ui-check-submit"

    def test_raw_source_identity_reanalyze_and_failed_run_preserve_job_name(
        self, test_client
    ) -> None:
        from rootcoz.main import _process_ci_source_analysis
        from rootcoz.models import UnifiedAnalyzeRequest
        from rootcoz.rootcoz_repo_settings import RootcozSettingsError
        from rootcoz.sources.raw_source import RawSource

        # Helper invariants
        assert RawSource.resolve_display_name(
            SimpleNamespace(job_name="  my-raw-job  ")
        ) == (
            "my-raw-job",
            False,
        )
        assert RawSource.resolve_display_name(SimpleNamespace(job_name="   ")) == (
            "raw-analysis",
            True,
        )
        req_named = UnifiedAnalyzeRequest(
            type="raw", failures=self._FAILURES, job_name="my-raw-job"
        )
        assert asyncio.run(
            RawSource.from_analyze_request(req_named, None).fetch()
        ).identity == {"job_name": "my-raw-job"}
        assert (
            asyncio.run(
                RawSource.from_analyze_request(
                    UnifiedAnalyzeRequest(type="raw", failures=self._FAILURES), None
                ).fetch()
            ).identity
            == {}
        )
        p_named = RawSource.build_request_params(req_named, None, {})
        assert RawSource.restore_reanalyze_fields(p_named)["job_name"] == "my-raw-job"
        p_unnamed = RawSource.build_request_params(
            UnifiedAnalyzeRequest(type="raw", failures=self._FAILURES), None, {}
        )
        assert "job_name" not in RawSource.restore_reanalyze_fields(p_unnamed)
        with pytest.raises(ValueError, match="no stored test lists"):
            RawSource.restore_reanalyze_fields({"job_name": "only-name"})

        # Re-analyze preserves explicit job_name and ignores hostile body override
        with patch("rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock):
            orig = test_client.post(
                "/submit",
                json={
                    "type": "raw",
                    "job_name": "my-raw-job",
                    "failures": self._FAILURES,
                },
            ).json()["job_id"]
        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mock_re:
            re_id = test_client.post(
                f"/re-analyze/{orig}",
                json={
                    "job_name": "../evil",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
            ).json()["job_id"]
        assert mock_re.await_args.kwargs["display_name"] == "my-raw-job"
        assert (
            test_client.get(f"/results/{re_id}").json()["result"]["job_name"]
            == "my-raw-job"
        )

        # Failed raw runs (settings overlay & pre-fetch crash) keep job_name vs display_name
        payload = {
            "type": "raw",
            "job_name": "my-raw-job",
            "name": "Custom Raw Display",
            "failures": self._FAILURES,
            "ai_provider": "claude",
            "ai_model": "test-model",
        }
        fake_ws = SimpleNamespace(
            workspace=Path("/tmp"),
            repo_path=None,
            tests_repo_path=None,
            cloned_repos={},
        )
        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mp1:
            j1 = test_client.post("/analyze", json=payload).json()["job_id"]
        with (
            _patch_preflight(),
            patch(
                "rootcoz.main.setup_analysis_workspace",
                new_callable=AsyncMock,
                return_value=(fake_ws, ""),
            ),
            patch(
                "rootcoz.main.resolve_repo_analysis_settings",
                new_callable=AsyncMock,
                side_effect=RootcozSettingsError("invalid settings"),
            ),
        ):
            asyncio.run(_process_ci_source_analysis(**mp1.await_args.kwargs))
        r1 = test_client.get(f"/results/{j1}").json()
        assert r1["status"] == "failed" and "summary" not in r1["result"]
        assert (r1["result"]["job_name"], r1["result"]["display_name"]) == (
            "my-raw-job",
            "Custom Raw Display",
        )

        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mp2:
            j2 = test_client.post("/analyze", json=payload).json()["job_id"]
        with patch.object(
            RawSource,
            "fetch",
            new_callable=AsyncMock,
            side_effect=RuntimeError("fetch failed"),
        ):
            asyncio.run(_process_ci_source_analysis(**mp2.await_args.kwargs))
        r2 = test_client.get(f"/results/{j2}").json()
        assert (
            r2["status"] == "failed"
            and r2["result"]["error"] == r2["result"]["summary"]
        )
        assert (r2["result"]["job_name"], r2["result"]["display_name"]) == (
            "my-raw-job",
            "Custom Raw Display",
        )


class TestProwIdentityStamping:
    """Tests for ProwSource identity helpers."""

    @pytest.mark.parametrize(
        ("job_name", "build_id", "expected"),
        [
            (
                "my-prow-job",
                "42",
                {"job_name": "my-prow-job", "build_id": "42", "build_number": 42},
            ),
            (
                "my-prow-job",
                "1234567890123456789",
                {"job_name": "my-prow-job", "build_id": "1234567890123456789"},
            ),
            (
                "my-prow-job",
                "abc-not-numeric",
                {"job_name": "my-prow-job", "build_id": "abc-not-numeric"},
            ),
            ("my-prow-job", "", {"job_name": "my-prow-job"}),
            ("", "123", {"build_id": "123", "build_number": 123}),
        ],
    )
    def test_identity_fields_and_delegation(
        self, job_name: str, build_id: str, expected: dict[str, Any]
    ) -> None:
        from rootcoz.sources.prow_source import ProwSource

        assert ProwSource.identity_fields(job_name, build_id) == expected
        assert ProwSource.pre_persist_identity(job_name, build_id) == expected
        if job_name and build_id == "42":
            src = ProwSource(
                job_name=job_name,
                build_id=build_id,
                gcs_bucket="test-bucket",
                prow_url="https://prow.example.com",
            )
            assert src._identity_dict() == expected


class TestAnalyzeProwEndpoint:
    """Tests for the unified POST /analyze endpoint with type=prow."""

    def test_prow_success_and_validation_errors(self, test_client) -> None:
        data, _ = _post_analyze_queued(
            test_client,
            {
                "type": "prow",
                "prow_job_name": "periodic-ci-e2e-aws",
                "build_id": "1234567890",
                "prow_url": "https://prow.ci.openshift.org",
                "gcs_bucket": "test-platform-results",
                "ai_provider": "claude",
                "ai_model": "test-model",
            },
        )
        assert "job_id" in data and data["result_url"].startswith("/results/")

        for bad_payload, snippet in (
            (
                {
                    "type": "prow",
                    "prow_job_name": "j",
                    "build_id": "1",
                    "gcs_bucket": "b",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                "prow_url",
            ),
            (
                {
                    "type": "prow",
                    "prow_job_name": "j",
                    "build_id": "1",
                    "prow_url": "https://prow.ci.openshift.org",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                "gcs_bucket",
            ),
            (
                {
                    "type": "prow",
                    "build_id": "123",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                "",
            ),
            (
                {
                    "type": "prow",
                    "prow_job_name": "j",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                "",
            ),
            (
                {
                    "type": "prow",
                    "prow_job_name": "j",
                    "build_id": "not-a-number",
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                "",
            ),
        ):
            r = test_client.post("/analyze", json=bad_payload)
            assert r.status_code == 422
            if snippet:
                assert snippet in r.json()["detail"]

    @pytest.mark.parametrize("case", ["gcs_errors", "build_passed"])
    async def test_prow_fetch_outcomes_failed_vs_completed(
        self, temp_db_path: Path, monkeypatch, case: str
    ) -> None:
        from rootcoz.main import _process_ci_source_analysis
        from rootcoz.models import UnifiedAnalyzeRequest
        from rootcoz.sources.base import CISourceResult

        monkeypatch.setattr(
            storage, "can_user_use_server_providers", AsyncMock(return_value=True)
        )
        body = UnifiedAnalyzeRequest(
            type="prow",
            prow_job_name="my-prow-job",
            build_id="99",
            prow_url="https://prow.example.com",
            gcs_bucket="test-bucket",
            ai_provider="claude",
            ai_model="test-model",
        )
        merged = Settings(prow_url="https://prow.example.com", gcs_bucket="test-bucket")
        job_id = f"prow-{case}"
        fetch_res = (
            CISourceResult(
                failures=[],
                console_context="",
                skip_analysis=False,
                build_url="https://prow.example.com/view/gs/test-bucket/logs/my-prow-job/99",
                warnings=["GCS junit-listing returned 403"],
            )
            if case == "gcs_errors"
            else CISourceResult(
                failures=[],
                skip_analysis=True,
                build_url="https://prow.example.com/view/gs/test-bucket/logs/my-prow-job/99",
                identity={
                    "job_name": "my-prow-job",
                    "build_id": "99",
                    "build_number": "99",
                },
                source_metadata={
                    "job_type": "periodic",
                    "resolved_gcs_prefix": "logs/my-prow-job/99",
                },
            )
        )
        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.sources.prow_source.ProwSource.fetch",
                new_callable=AsyncMock,
                return_value=fetch_res,
            ),
            _patch_preflight(),
        ):
            await storage.init_db()
            await storage.save_result(
                job_id,
                "",
                "pending",
                {
                    "request_params": encrypt_sensitive_fields(
                        {
                            "analysis_type": "prow",
                            "prow_job_name": "my-prow-job",
                            "build_id": "99",
                        }
                    )
                },
            )
            await _process_ci_source_analysis(
                job_id=job_id,
                body=body,
                merged=merged,
                display_name="my-prow-job-99",
                ai_provider="claude",
                ai_model="test-model",
                peer_ai_configs=None,
                tests_repo_url="",
                tests_repo_ref="",
                resolved_tests_repo_token="",
                additional_repos_list=[],
                base_url="",
                username="admin",
            )
            row = await storage.get_result(job_id, strip_sensitive=False)
        assert row is not None
        if case == "gcs_errors":
            assert row["status"] == "failed"
            assert "Could not fetch test data" in row["result"].get("summary", "")
            assert row["result"].get("source_warnings")
        else:
            assert row["status"] == "completed"
            assert "No test failures found" in row["result"].get("summary", "")
            assert (
                row["result"]["request_params"]["gcs_prefix"] == "logs/my-prow-job/99"
            )


class TestResultsEndpoints:
    """Tests for the /results endpoints."""

    async def test_get_and_list_results_with_limits_and_404(
        self, test_client, temp_db_path: Path
    ) -> None:
        assert test_client.get("/results").json() == []
        assert test_client.get("/results/non-existent").status_code == 404
        assert test_client.get("/results?limit=200").status_code == 422

        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            for i in range(6):
                await storage.save_result(
                    job_id=f"job-{i}",
                    jenkins_url=f"https://jenkins.example.com/job/test/{i}/",
                    status="completed",
                    result={"summary": "Done"},
                )
            single = test_client.get("/results/job-0").json()
            assert (single["job_id"], single["base_url"], single["result_url"]) == (
                "job-0",
                "",
                "/results/job-0",
            )
            assert len(test_client.get("/results").json()) == 6
            assert len(test_client.get("/results?limit=4").json()) == 4

    async def test_results_echo_masks_token_in_repo_url_path(
        self, test_client, temp_db_path: Path
    ) -> None:
        """A stored ``@<token>`` in a repo URL path is masked in /results & /full, preserved in DB."""
        token = "ghp_secret"  # pragma: allowlist secret
        repo_url = f"https://github.com/org/repo@{token}?foo=1"
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-masked-url",
                jenkins_url="https://jenkins.example.com/job/test/1/",
                status="completed",
                result={
                    "request_params": {
                        "tests_repo_url": repo_url,
                        "feedback_repo_url": repo_url,
                        "additional_repos": [
                            {"name": "repo", "url": repo_url, "ref": "main"}
                        ],
                    },
                    "progress_log": [
                        {
                            "phase": "cloning",
                            "repo": "repo",
                            "state": "cloned",
                            "url": f"https://github.com/org/repo@{token}",
                        }
                    ],
                },
            )
            echo = test_client.get("/results/job-masked-url")
            assert (
                echo.status_code == 200
                and token not in echo.text
                and "repo@***" in echo.text
            )
            full = test_client.get("/api/results/job-masked-url/full")
            assert full.status_code == 200 and token not in full.text
            stored = await storage.get_result("job-masked-url", strip_sensitive=False)
        params = stored["result"]["request_params"]
        assert params["tests_repo_url"] == repo_url
        assert params["feedback_repo_url"] == repo_url
        assert params["additional_repos"][0]["url"] == repo_url
        assert stored["result"]["progress_log"][0]["url"].endswith(f"@{token}")


class TestAbortEndpoint:
    """Tests for POST /results/{job_id}/abort."""

    @pytest.mark.asyncio
    async def test_abort_running_job(self, test_client, temp_db_path):
        """Aborting a running job returns status aborted."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-abort-test",
                jenkins_url="http://jenkins",
                status="running",
                result={
                    "job_name": "test",
                    "build_number": 1,
                    "request_params": {"submitted_by": "testuser"},
                },
            )
            resp = test_client.post(
                "/results/job-abort-test/abort",
                cookies={"rootcoz_username": "testuser"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "aborted"

            # Verify persisted status
            stored = await storage.get_result("job-abort-test")
            assert stored["status"] == "aborted"

    @pytest.mark.asyncio
    async def test_abort_lands_when_the_job_started_meanwhile(
        self, test_client, temp_db_path
    ):
        """A waiting->running transition is still a legitimate abort.

        The status the abort was decided from is no longer the row's, but the job
        is still active, so refusing the abort and answering "Job finished as
        running" would report a status the abort never wrote.
        """
        from rootcoz import main

        original = main.update_status

        async def _start_the_job_first(*args, **kwargs):
            # The race the abort has to survive: the job starts after the abort
            # read the status it decides from, before its write lands.
            async with storage._connect_db() as db:
                await db.execute(
                    "UPDATE results SET status = 'running' WHERE job_id = ?",
                    ("job-started",),
                )
                await db.commit()
            return await original(*args, **kwargs)

        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-started",
                jenkins_url="http://jenkins",
                status="waiting",
                result={
                    "job_name": "test",
                    "build_number": 1,
                    "request_params": {"submitted_by": "testuser"},
                },
            )
            with patch.object(main, "update_status", _start_the_job_first):
                resp = test_client.post(
                    "/results/job-started/abort",
                    cookies={"rootcoz_username": "testuser"},
                )

            assert resp.status_code == 200
            assert resp.json()["status"] == "aborted"
            stored = await storage.get_result("job-started")
            assert stored["status"] == "aborted"

    @pytest.mark.asyncio
    async def test_abort_completed_job_is_noop(self, test_client, temp_db_path):
        """Aborting a completed job returns its current status."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-completed",
                jenkins_url="http://jenkins",
                status="completed",
                result={
                    "job_name": "test",
                    "build_number": 1,
                    "request_params": {"submitted_by": "testuser"},
                },
            )
            resp = test_client.post(
                "/results/job-completed/abort",
                cookies={"rootcoz_username": "testuser"},
            )
            assert resp.status_code == 200
            assert resp.json()["status"] == "completed"
            assert "already" in resp.json().get("message", "").lower()

            # Verify persisted status is unchanged
            stored = await storage.get_result("job-completed")
            assert stored["status"] == "completed"

    async def test_abort_nonexistent_job(self, test_client, temp_db_path):
        """Aborting a non-existent job returns 404."""
        resp = test_client.post("/results/nonexistent-job/abort")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_abort_forbidden_for_non_owner(self, test_client, temp_db_path):
        """Non-owner non-admin gets 403 when trying to abort."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-other-user",
                jenkins_url="http://jenkins",
                status="running",
                result={
                    "job_name": "test",
                    "build_number": 1,
                    "request_params": {"submitted_by": "alice"},
                },
            )
            # Register bob and get a session cookie (non-admin user)
            reg_resp = test_client.post("/api/auth/register", json={"username": "bob"})
            assert reg_resp.status_code == 200
            bob_session = reg_resp.cookies.get("rootcoz_session")
            # Override Authorization to remove admin Bearer token
            resp = test_client.post(
                "/results/job-other-user/abort",
                headers={"Authorization": ""},
                cookies={"rootcoz_session": bob_session},
            )
            assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_abort_with_undecodable_payload_still_aborts(
        self, test_client, temp_db_path: Path, caplog
    ) -> None:
        """An abort whose payload this build cannot decode still ends the job.

        The task is already cancelled, so a refused payload write must not leave
        an 'active' row with nothing left to finish it: the status transition is
        the abort, the payload rewrite is not. The newer build's bytes stay
        untouched and the refused write logs once, at WARNING -- the abort
        succeeded, so nothing about it is an error.
        """
        from rootcoz import main

        class _FakeTask:
            """A tracked background task: records the cancel, then ends."""

            cancelled = False

            def done(self) -> bool:
                return self.cancelled

            def cancel(self) -> None:
                self.cancelled = True

            def __await__(self):
                async def _end() -> None:
                    return None

                return _end().__await__()

        blob = b"\xff\xfe\x00a payload from a newer build"
        task = _FakeTask()
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            async with storage._connect_db() as db:
                await db.execute(
                    "INSERT INTO results (job_id, status, result_json)"
                    " VALUES (?, 'running', ?)",
                    ("job-newer-payload", blob),
                )
                await db.commit()
            main._job_tasks["job-newer-payload"] = task
            try:
                # Both halves log: the refusal at WARNING comes from the storage
                # logger, the abort's own line from rootcoz.main.
                with capture_main_logs(
                    caplog, logging.WARNING, logger=("rootcoz.main", storage.logger)
                ):
                    resp = test_client.post(
                        "/results/job-newer-payload/abort",
                        cookies={"rootcoz_username": "testuser"},
                    )
            finally:
                main._job_tasks.pop("job-newer-payload", None)

            # The caller gets the abort it asked for...
            assert resp.status_code == 200
            assert resp.json()["status"] == "aborted"
            # ...no task is left to finish it...
            assert task.cancelled
            # ...and the row is terminal, not still active.
            stored = await storage.get_result("job-newer-payload")
            assert stored["status"] == "aborted"
            async with storage._connect_db() as db:
                row = await (
                    await db.execute(
                        "SELECT result_json FROM results WHERE job_id = ?",
                        ("job-newer-payload",),
                    )
                ).fetchone()
            assert row["result_json"] == blob, "the refused payload rewrite wrote"

        # One message, once, and not at ERROR: the abort itself completed.
        named = [
            record
            for record in caplog.records
            if "job-newer-payload" in record.getMessage()
        ]
        assert not [r for r in named if r.levelno >= logging.ERROR], [
            r.getMessage() for r in named if r.levelno >= logging.ERROR
        ]
        warnings = [r.getMessage() for r in named if r.levelname == "WARNING"]
        assert len(warnings) == 1, warnings
        assert "cannot decode" in warnings[0]
        assert "nothing was written over it" in warnings[0]

    @pytest.mark.asyncio
    async def test_abort_cancels_the_job_task(self, test_client, temp_db_path: Path):
        """A normal abort still cancels the tracked task and forgets it."""
        from rootcoz import main

        cancelled: list[bool] = []

        class _FakeTask:
            cancelled = False

            def done(self) -> bool:
                return self.cancelled

            def cancel(self) -> None:
                self.cancelled = True
                cancelled.append(True)

            def __await__(self):
                async def _end() -> None:
                    return None

                return _end().__await__()

        task = _FakeTask()
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-abort-task",
                jenkins_url="http://jenkins",
                status="running",
                result={
                    "job_name": "test",
                    "build_number": 1,
                    "request_params": {"submitted_by": "testuser"},
                },
            )
            main._job_tasks["job-abort-task"] = task
            try:
                resp = test_client.post(
                    "/results/job-abort-task/abort",
                    cookies={"rootcoz_username": "testuser"},
                )
                assert resp.status_code == 200
                assert cancelled == [True], "the abort did not cancel the job's task"
                assert "job-abort-task" not in main._job_tasks
            finally:
                main._job_tasks.pop("job-abort-task", None)

            stored = await storage.get_result("job-abort-task")
            assert stored["status"] == "aborted"


class TestAppLifespan:
    """Tests for application lifespan events."""

    def test_app_initializes_db_on_startup(
        self, mock_settings, temp_db_path: Path
    ) -> None:
        """Test that database is initialized on app startup."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            from starlette.testclient import TestClient

            from rootcoz.main import app

            with TestClient(app):
                # After startup, DB should exist with results table
                assert temp_db_path.exists()

    @pytest.mark.asyncio
    async def test_shutdown_cancels_and_awaits_tracked_background_tasks(
        self, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """A tracked task still running at shutdown is cancelled, not leaked.

        A task that outlives the app keeps reading the module-global DB_PATH and
        races whatever the next app (or test) does with that file (#409). Driven
        through the lifespan directly: TestClient ends its loop on exit, which
        cancels everything anyway and would hide the leak.
        """
        from rootcoz import main

        started = asyncio.Event()

        async def _stuck() -> None:
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(main, "_compress_stored_results", _stuck)
        tracked: list[asyncio.Task[Any]] = []
        try:
            with patch.object(storage, "DB_PATH", temp_db_path):
                async with main.lifespan(main.app):
                    await asyncio.wait_for(started.wait(), 5)
                    tracked = [t for t in main._background_tasks if not t.done()]
                    assert tracked
                assert not main._background_tasks
            assert all(t.cancelled() for t in tracked)
        finally:
            for task in list(main._background_tasks):
                task.cancel()
            await asyncio.gather(*main._background_tasks, return_exceptions=True)
            main._background_tasks.clear()

    async def _boot_with_a_job(self, status: str) -> dict[str, Any]:
        """Start the lifespan, park one job at *status*, and shut it down.

        Event-driven, no sleeps: the ``asyncio.Event`` proves the analysis task
        started, and leaving the context is the shutdown signal.
        """
        from rootcoz import main

        started = asyncio.Event()

        async def _running_analysis() -> None:
            started.set()
            await asyncio.Event().wait()

        async def _nothing() -> None:
            return None

        try:
            with patch.object(main, "_compress_stored_results", _nothing):
                async with main.lifespan(main.app):
                    await storage.save_result("job-restart", "http://j/1", status)
                    main._register_job_task(
                        "job-restart", asyncio.create_task(_running_analysis())
                    )
                    await asyncio.wait_for(started.wait(), 5)
            return await storage.get_result("job-restart")
        finally:
            for task in list(main._background_tasks):
                task.cancel()
            await asyncio.gather(*main._background_tasks, return_exceptions=True)
            main._background_tasks.clear()
            main._job_tasks.clear()

    @pytest.mark.asyncio
    async def test_shutdown_marks_the_in_flight_job_as_a_server_restart(
        self, mock_settings, temp_db_path: Path
    ) -> None:
        """The job running when the app stops is failed for a restart, here (#458).

        Driven through the lifespan directly: TestClient ends its loop on exit,
        which hides whether the shutdown itself wrote the row.
        """
        with patch.object(storage, "DB_PATH", temp_db_path):
            stored = await self._boot_with_a_job("running")

        assert stored["status"] == "failed"
        assert stored["error"] == storage.RESTART_ERROR_MSG
        assert stored["failure_reason"] == storage.SERVER_RESTART_FAILURE_REASON
        assert stored["completed_at"] is not None

    @pytest.mark.asyncio
    async def test_shutdown_leaves_a_waiting_job_to_be_resumed(
        self, mock_settings, temp_db_path: Path
    ) -> None:
        """A ``waiting`` job is resumed by the next boot, so shutdown keeps it."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            stored = await self._boot_with_a_job("waiting")

        assert stored["status"] == "waiting"
        assert stored["failure_reason"] == ""
        assert stored["completed_at"] is None

    @pytest.mark.asyncio
    async def test_shutdown_does_not_wait_for_a_task_that_ignores_cancellation(
        self, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """The budget bounds the drain even when a child keeps going.

        The clone-thread wait deliberately keeps waiting through repeated
        cancellation (#458), and ``asyncio.gather``'s future only completes once
        every child has -- so the budget has to abandon it, and the mark has to
        have landed before that. Abandoning is not enough on its own: returning
        from the lifespan leaves the task for ``asyncio.run()``'s unbounded
        cancel-and-gather, so the shutdown has to end the process instead.
        """
        from rootcoz import main

        started = asyncio.Event()
        stop = asyncio.Event()

        async def _stubborn() -> None:
            started.set()
            while not stop.is_set():
                try:
                    await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    continue

        async def _nothing() -> None:
            return None

        exited: list[int] = []
        monkeypatch.setattr(main, "SHUTDOWN_DRAIN_SECONDS", 0.2)
        monkeypatch.setattr(main.os, "_exit", exited.append)
        shed = asyncio.create_task(_stubborn())
        try:
            with (
                patch.object(main, "_compress_stored_results", _nothing),
                patch.object(storage, "DB_PATH", temp_db_path),
            ):
                async with main.lifespan(main.app):
                    await storage.save_result("job-stuck", "http://j/1", "running")
                    main._register_job_task("job-stuck", shed)
                    await asyncio.wait_for(started.wait(), 5)
                stored = await storage.get_result("job-stuck")
        finally:
            stop.set()
            for task in [shed, *main._background_tasks]:
                task.cancel()
            await asyncio.gather(
                *[shed, *main._background_tasks], return_exceptions=True
            )
            main._background_tasks.clear()
            main._job_tasks.clear()

        assert stored["failure_reason"] == storage.SERVER_RESTART_FAILURE_REASON
        assert exited == [0], "the shutdown must end the process, not return"

    @pytest.mark.asyncio
    async def test_shutdown_escapes_when_a_cancelled_task_leaves_reaper_work_running(
        self, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """A shielded reaper delete outlives the task that awaited it (#458).

        ``cleanup_off_loop`` shields ``run_in_executor(_CLEANUP_POOL, ...)``, so the
        drain reaps the task at once -- it is ``done()`` -- while the worker thread
        keeps deleting. An escape keyed on unfinished tasks therefore skipped, the
        lifespan returned, and interpreter/loop shutdown joined that thread past the
        grace period. The reaper's own backlog is what has to decide.
        """
        from rootcoz import main, temp_paths

        deleting = threading.Event()
        release = threading.Event()

        def _blocked_delete() -> None:
            deleting.set()
            release.wait(30)

        async def _reaper_waiter() -> None:
            await temp_paths.cleanup_off_loop("job-reap", _blocked_delete)

        async def _nothing() -> None:
            return None

        exited: list[int] = []
        monkeypatch.setattr(main, "SHUTDOWN_DRAIN_SECONDS", 0.2)
        monkeypatch.setattr(main.os, "_exit", exited.append)
        shed = asyncio.create_task(_reaper_waiter())
        try:
            with (
                patch.object(main, "_compress_stored_results", _nothing),
                patch.object(storage, "DB_PATH", temp_db_path),
            ):
                async with main.lifespan(main.app):
                    await storage.save_result("job-reap", "http://j/1", "running")
                    main._register_job_task("job-reap", shed)
                    # The delete is on the reaper thread before the shutdown starts.
                    await asyncio.wait_for(asyncio.to_thread(deleting.wait, 5), 5)
                stored = await storage.get_result("job-reap")
        finally:
            release.set()
            for task in [shed, *main._background_tasks]:
                task.cancel()
            await asyncio.gather(
                *[shed, *main._background_tasks], return_exceptions=True
            )
            main._background_tasks.clear()
            main._job_tasks.clear()
            # Leave the single reaper worker idle for whatever runs next.
            for _ in range(500):
                if temp_paths.reaper_idle():
                    break
                await asyncio.sleep(0.01)

        assert stored["failure_reason"] == storage.SERVER_RESTART_FAILURE_REASON
        assert exited == [0], "the reaper's thread must not outlive the shutdown"

    @pytest.mark.asyncio
    async def test_shutdown_lets_the_reaper_finish_inside_the_budget(
        self, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """The escape is for work the budget ran out on, not for work still in it.

        The delete a cancelled task shielded is still in flight when the drain
        ends, so keying the escape on ``reaper_idle()`` alone killed a delete that
        had seconds left and left its tree for the next boot to reclaim. It gets
        the rest of the budget first.
        """
        from rootcoz import main, temp_paths

        started = threading.Event()
        deleted = threading.Event()
        slow = threading.Event()

        def _slow_delete() -> None:
            started.set()
            slow.wait(0.2)
            deleted.set()

        async def _reaper_waiter() -> None:
            await temp_paths.cleanup_off_loop("job-slow-reap", _slow_delete)

        async def _nothing() -> None:
            return None

        exited: list[int] = []
        monkeypatch.setattr(main, "SHUTDOWN_DRAIN_SECONDS", 5)
        monkeypatch.setattr(main.os, "_exit", exited.append)
        shed = asyncio.create_task(_reaper_waiter())
        try:
            with (
                patch.object(main, "_compress_stored_results", _nothing),
                patch.object(storage, "DB_PATH", temp_db_path),
            ):
                async with main.lifespan(main.app):
                    await storage.save_result("job-slow-reap", "http://j/1", "running")
                    main._register_job_task("job-slow-reap", shed)
                    # On the reaper thread, so the shutdown sees it in flight.
                    await asyncio.wait_for(asyncio.to_thread(started.wait, 5), 5)
        finally:
            for task in [shed, *main._background_tasks]:
                task.cancel()
            await asyncio.gather(
                *[shed, *main._background_tasks], return_exceptions=True
            )
            main._background_tasks.clear()
            main._job_tasks.clear()

        assert deleted.is_set(), "the budget had room for the delete"
        assert exited == [], "nothing outlived the budget, so nothing to abandon"

    @pytest.mark.asyncio
    async def test_a_backfill_writes_the_database_it_started_on(
        self, mock_settings, tmp_path: Path, monkeypatch
    ) -> None:
        """A DB_PATH rebind mid-flight cannot redirect a running background task.

        The shutdown drain only closes this window at shutdown: while the app is
        up, a task that re-reads the module-global DB_PATH per connection follows
        a rebind (a test's monkeypatch, a reload) into another file, and the drain
        then awaits a write nobody asked about (#409). The sweep must finish the
        database it started on and never touch the new one.
        """
        from rootcoz import main

        started_on = tmp_path / "started-on.db"
        moved_to = tmp_path / "moved-to.db"
        for path in (started_on, moved_to):
            with patch.object(storage, "DB_PATH", path):
                await storage.init_db()
        # A row the way a pre-compression build wrote it: inline TEXT, columns
        # underived, so both passes of the sweep have work to do.
        with patch.object(storage, "DB_PATH", started_on):
            async with storage._connect_db() as db:
                await db.execute(
                    "INSERT INTO results (job_id, status, result_json)"
                    " VALUES ('job-legacy', 'completed', ?)",
                    (json.dumps({"summary": "legacy", "details": "x" * 4000}),),
                )
                await db.commit()

        real_sweep = main._compress_stored_results
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def _gated_sweep() -> None:
            """Hold the sweep at its start so the global can move underneath it."""
            started.set()
            await release.wait()
            try:
                await real_sweep()
            finally:
                finished.set()

        monkeypatch.setattr(main, "_compress_stored_results", _gated_sweep)
        try:
            with patch.object(storage, "DB_PATH", started_on):
                async with main.lifespan(main.app):
                    await asyncio.wait_for(started.wait(), 5)
                    monkeypatch.setattr(storage, "DB_PATH", moved_to)
                    release.set()
                    await asyncio.wait_for(finished.wait(), 10)
        finally:
            release.set()
            for task in list(main._background_tasks):
                task.cancel()
            await asyncio.gather(*main._background_tasks, return_exceptions=True)
            main._background_tasks.clear()

        with patch.object(storage, "DB_PATH", started_on):
            async with storage._connect_db() as db:
                row = await (
                    await db.execute(
                        "SELECT typeof(result_json) AS kind FROM results"
                        " WHERE job_id = 'job-legacy'"
                    )
                ).fetchone()
        assert row["kind"] == "blob", (
            "the sweep followed DB_PATH away from the database it started on"
        )
        with patch.object(storage, "DB_PATH", moved_to):
            async with storage._connect_db() as db:
                written = (
                    await (await db.execute("SELECT COUNT(*) FROM results")).fetchone()
                )[0]
        assert written == 0, "the sweep wrote into the database it was moved to"

    @pytest.mark.asyncio
    async def test_the_startup_sweep_survives_its_database_disappearing(
        self, mock_settings, temp_db_path: Path, monkeypatch, caplog
    ) -> None:
        """A database the sweep was told to sweep going away is a stop, not a traceback.

        The reported teardown frame: ``no such table: results``, raised by a batch
        connection that had re-created the file a teardown just unlinked. Driven
        through the real lifespan, so the sweep really is the startup pass: it must
        return, name the file once, log no error, and leave the file gone (#435).
        """
        from rootcoz import main

        # Unrelated startup work opens the database too, and would re-create it.
        monkeypatch.setattr(main, "_safe_preload_sidecar_models", AsyncMock())
        started = asyncio.Event()
        release = asyncio.Event()
        real_denorm = main.backfill_results_denorm

        async def _gated_denorm() -> int:
            """Hold the first pass at its start, when the file is still there."""
            started.set()
            await release.wait()
            return await real_denorm()

        monkeypatch.setattr(main, "backfill_results_denorm", _gated_denorm)
        # Both halves of the sweep log from different modules, and neither
        # propagates (python-simple-logger sets propagate=False).
        try:
            with (
                capture_main_logs(
                    caplog, logging.INFO, logger=("rootcoz.main", storage.logger)
                ),
                patch.object(storage, "DB_PATH", temp_db_path),
            ):
                async with main.lifespan(main.app):
                    await asyncio.wait_for(started.wait(), 5)
                    temp_db_path.unlink()
                    release.set()
                    sweep = next(
                        t
                        for t in main._background_tasks
                        if getattr(t.get_coro(), "__qualname__", "")
                        == "_compress_stored_results"
                    )
                    await asyncio.wait_for(sweep, 10)
        finally:
            release.set()
            for task in list(main._background_tasks):
                task.cancel()
            await asyncio.gather(*main._background_tasks, return_exceptions=True)
            main._background_tasks.clear()

        assert f"denorm backfill stopped: {temp_db_path}" in caplog.text
        assert "no such table" not in caplog.text
        assert not temp_db_path.exists(), "the sweep re-created the database"


class TestBackgroundTaskDatabasePin:
    """A background task writes the database it was spawned on (#409)."""

    async def test_a_grandchild_keeps_the_pin_its_parent_was_spawned_with(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A child spawned inside a pinned task stays on the parent's database.

        ``_spawn_background`` pins the database into the context it spawns from. A
        task that spawns its own child does that while already pinned, so the pin
        must be kept rather than re-read from the module global: a ``DB_PATH``
        rebind while the parent sleeps would otherwise move the grandchild into
        another file (#409).
        """
        from rootcoz import main

        started_on = tmp_path / "started-on.db"
        moved_to = tmp_path / "moved-to.db"
        for path in (started_on, moved_to):
            with patch.object(storage, "DB_PATH", path):
                await storage.init_db()

        spawned = asyncio.Event()
        release = asyncio.Event()

        async def _grandchild() -> None:
            async with storage._connect_db() as db:
                await db.execute(
                    "INSERT INTO results (job_id, status)"
                    " VALUES ('grandchild', 'completed')"
                )
                await db.commit()

        async def _parent() -> None:
            """Pinned when spawned; spawns its own child after the rebind."""
            spawned.set()
            await release.wait()
            await main._spawn_background(_grandchild())

        try:
            with patch.object(storage, "DB_PATH", started_on):
                parent = main._spawn_background(_parent())
                await asyncio.wait_for(spawned.wait(), 5)
                monkeypatch.setattr(storage, "DB_PATH", moved_to)
                release.set()
                await asyncio.wait_for(parent, 10)
        finally:
            release.set()
            for task in list(main._background_tasks):
                task.cancel()
            await asyncio.gather(*main._background_tasks, return_exceptions=True)
            main._background_tasks.clear()

        for path, expected in ((started_on, 1), (moved_to, 0)):
            with patch.object(storage, "DB_PATH", path):
                async with storage._connect_db() as db:
                    found = (
                        await (
                            await db.execute(
                                "SELECT COUNT(*) FROM results"
                                " WHERE job_id = 'grandchild'"
                            )
                        ).fetchone()
                    )[0]
            assert found == expected, (
                f"the grandchild wrote {path.name}, not the database its pinned "
                "parent was spawned on"
            )


class TestOpenAPISchema:
    """Tests for OpenAPI schema."""

    def test_openapi_schema_available(self, test_client) -> None:
        """Test that OpenAPI schema is available."""
        response = test_client.get("/openapi.json")
        assert response.status_code == 200
        schema = response.json()
        assert schema["info"]["title"] == "rootcoz"
        assert schema["info"]["version"] == "0.1.0"
        ops = [
            op["operationId"]
            for path_item in schema["paths"].values()
            for op in path_item.values()
            if isinstance(op, dict) and "operationId" in op
        ]
        assert len(ops) == len(set(ops))
        assert all(not (o.endswith(("_get", "_post", "_put"))) for o in ops)
        assert {"getJobResult", "listResultFields", "setUserCanViewReports"} <= set(ops)

    def test_enrich_comments_operation_id(self, test_client) -> None:
        """The enrichment route pins its operationId for generated clients."""
        schema = test_client.get("/openapi.json").json()
        route = schema["paths"]["/results/{job_id}/enrich-comments"]
        assert route["get"]["operationId"] == "enrichComments"

    def test_docs_available(self, test_client) -> None:
        """Test that docs endpoint is available."""
        response = test_client.get("/docs")
        assert response.status_code == 200

    def test_redoc_available(self, test_client) -> None:
        """Test that redoc endpoint is available."""
        response = test_client.get("/redoc")
        assert response.status_code == 200


class TestSpaRoutes:
    """Tests for the React SPA route handlers."""

    @pytest.mark.parametrize(
        "path",
        [
            "/dashboard",
            "/login",
            "/",
            "/some/unknown/route",
        ],
    )
    def test_spa_route_serves_spa_or_404(
        self,
        test_client,
        path: str,
    ) -> None:
        response = test_client.get(path, follow_redirects=False)
        assert response.status_code in (200, 404)


class TestProxyLoginRedirectScope:
    """The proxy login redirect covers the login page, not every /login path.

    ``/login/device`` is the CLI's device-approval screen. A visitor whose only
    credential is ``X-Forwarded-User`` has no session a redirect to ``/`` could
    satisfy, so the middleware must let the SPA serve that page.
    """

    @pytest.fixture
    def proxy_client(self, temp_db_path: Path):
        """A proxy deployment: trusted headers, readable cookies, no session."""
        env = build_test_env(
            DB_PATH=str(temp_db_path),
            TRUST_PROXY_HEADERS="true",
            SECURE_COOKIES="false",
        )
        yield from make_app_client(temp_db_path, env)

    @pytest.mark.parametrize("path", ["/login", "/login/"])
    def test_the_login_page_still_redirects_a_proxy_visitor(
        self, proxy_client, path: str
    ) -> None:
        """Unchanged: the login page answers a proxy identity with a 303 to /."""
        response = proxy_client.get(
            path,
            headers={"accept": "text/html", "X-Forwarded-User": "sso-user"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert response.cookies.get("rootcoz_username") == "sso-user"

    @pytest.mark.parametrize("path", ["/login/device", "/login/device/"])
    def test_the_device_approval_page_is_served_to_a_proxy_visitor(
        self, proxy_client, path: str
    ) -> None:
        """The CLI must reach its approval page on a proxy-only credential."""
        response = proxy_client.get(
            path,
            headers={"accept": "text/html", "X-Forwarded-User": "sso-device"},
            follow_redirects=False,
        )
        assert response.status_code != 303, response.headers.get("location")
        _assert_spa_page(response)

    def test_the_login_page_is_unchanged_without_a_proxy_identity(
        self, proxy_client
    ) -> None:
        """No header, no redirect: the page is served as before."""
        response = proxy_client.get(
            "/login", headers={"accept": "text/html"}, follow_redirects=False
        )
        assert response.status_code != 303
        _assert_spa_page(response)


class TestApiDashboardEndpoint:
    """Tests for the GET /api/dashboard endpoint."""

    def test_api_dashboard_returns_empty_list(self, test_client) -> None:
        """Test that GET /api/dashboard returns an empty list when no jobs exist."""
        response = test_client.get("/api/dashboard", headers=_ADMIN_AUTH_HEADERS)
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)
        assert data == []

    @pytest.mark.parametrize("count", [3, 10])
    async def test_api_dashboard_returns_seeded_jobs(
        self, test_client, temp_db_path: Path, count: int
    ) -> None:
        """Test that GET /api/dashboard returns all seeded jobs."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            for i in range(count):
                await storage.save_result(
                    job_id=f"api-dash-{count}-{i}",
                    jenkins_url=f"https://jenkins.example.com/job/test/{i}/",
                    status="completed",
                )

            response = test_client.get("/api/dashboard", headers=_ADMIN_AUTH_HEADERS)
            assert response.status_code == 200
            data = response.json()
            assert isinstance(data, list)
            assert len(data) == count

    def test_api_dashboard_calls_storage(self, test_client) -> None:
        """Test that the endpoint delegates to list_results_for_dashboard."""
        with patch(
            "rootcoz.main.list_results_for_dashboard",
            new_callable=AsyncMock,
        ) as mock_list:
            mock_list.return_value = []
            response = test_client.get("/api/dashboard", headers=_ADMIN_AUTH_HEADERS)
            assert response.status_code == 200
            mock_list.assert_called_once_with(limit=500, offset=0)

    async def test_api_dashboard_includes_job_metadata(
        self, test_client, temp_db_path: Path
    ) -> None:
        """Test that returned items include expected metadata fields."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="api-dash-meta",
                jenkins_url="https://jenkins.example.com/job/test/1/",
                status="completed",
                result={
                    "job_name": "my-pipeline",
                    "build_number": 42,
                    "failures": [
                        {
                            "test_name": "test_fail",
                            "error": "assert False",
                            "analysis": {"classification": "CODE ISSUE"},
                        }
                    ],
                },
            )

            response = test_client.get("/api/dashboard", headers=_ADMIN_AUTH_HEADERS)
            assert response.status_code == 200
            data = response.json()
            assert len(data) == 1
            item = data[0]
            assert item["job_id"] == "api-dash-meta"
            assert item["status"] == "completed"
            assert "created_at" in item
            assert item["job_name"] == "my-pipeline"
            assert item["build_number"] == 42


class TestApiDashboardFilteredExcludeLabel:
    """Tests for exclude-tag filtering on GET /api/dashboard/filtered."""

    async def _seed_jobs_with_labels(self, temp_db_path: Path) -> None:
        """Seed three jobs with different labels for exclude tests."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            # job-a has labels ["red", "blue"]
            await storage.save_result(
                job_id="excl-a",
                jenkins_url="https://jenkins.example.com/job/a/1/",
                status="completed",
                result={"job_name": "job-a", "build_number": 1, "failures": []},
            )
            await storage.set_job_metadata("job-a", labels=["red", "blue"])
            # job-b has labels ["green"]
            await storage.save_result(
                job_id="excl-b",
                jenkins_url="https://jenkins.example.com/job/b/1/",
                status="completed",
                result={"job_name": "job-b", "build_number": 2, "failures": []},
            )
            await storage.set_job_metadata("job-b", labels=["green"])
            # job-c has labels ["blue", "green"]
            await storage.save_result(
                job_id="excl-c",
                jenkins_url="https://jenkins.example.com/job/c/1/",
                status="completed",
                result={"job_name": "job-c", "build_number": 3, "failures": []},
            )
            await storage.set_job_metadata("job-c", labels=["blue", "green"])

    async def test_single_exclude_tag_removes_matching_jobs(
        self, test_client, temp_db_path: Path
    ) -> None:
        """Excluding 'red' should remove job-a only."""
        await self._seed_jobs_with_labels(temp_db_path)
        with patch.object(storage, "DB_PATH", temp_db_path):
            response = test_client.get(
                "/api/dashboard/filtered",
                params={"exclude_label": ["red"]},
                headers=_ADMIN_AUTH_HEADERS,
            )
        assert response.status_code == 200
        data = response.json()
        names = {j["job_name"] for j in data["jobs"]}
        assert "job-a" not in names
        assert names == {"job-b", "job-c"}

    async def test_multiple_exclude_tags_use_or_semantics(
        self, test_client, temp_db_path: Path
    ) -> None:
        """Excluding 'red' and 'green' should remove jobs matching ANY label."""
        await self._seed_jobs_with_labels(temp_db_path)
        with patch.object(storage, "DB_PATH", temp_db_path):
            response = test_client.get(
                "/api/dashboard/filtered",
                params={"exclude_label": ["red", "green"]},
                headers=_ADMIN_AUTH_HEADERS,
            )
        assert response.status_code == 200
        data = response.json()
        names = {j["job_name"] for j in data["jobs"]}
        # job-a has "red", job-b has "green", job-c has both → all excluded
        assert names == set()

    async def test_include_and_exclude_together(
        self, test_client, temp_db_path: Path
    ) -> None:
        """Include label 'blue' then exclude 'red' should keep only job-c."""
        await self._seed_jobs_with_labels(temp_db_path)
        with patch.object(storage, "DB_PATH", temp_db_path):
            response = test_client.get(
                "/api/dashboard/filtered",
                params={"label": ["blue"], "exclude_label": ["red"]},
                headers=_ADMIN_AUTH_HEADERS,
            )
        assert response.status_code == 200
        data = response.json()
        names = {j["job_name"] for j in data["jobs"]}
        # "blue" matches job-a and job-c; exclude "red" removes job-a
        assert names == {"job-c"}

    async def test_exclude_tag_matching_no_jobs_returns_all(
        self, test_client, temp_db_path: Path
    ) -> None:
        """Excluding a label that no job has should return all jobs."""
        await self._seed_jobs_with_labels(temp_db_path)
        with patch.object(storage, "DB_PATH", temp_db_path):
            response = test_client.get(
                "/api/dashboard/filtered",
                params={"exclude_label": ["nonexistent"]},
                headers=_ADMIN_AUTH_HEADERS,
            )
        assert response.status_code == 200
        data = response.json()
        names = {j["job_name"] for j in data["jobs"]}
        assert names == {"job-a", "job-b", "job-c"}


async def _seed_submitter_results(db_path: Path, rows: list[tuple[str, str]]) -> None:
    """Seed results rows carrying request_params.submitted_by."""
    with patch.object(storage, "DB_PATH", db_path):
        for job_id, submitted_by in rows:
            await storage.save_result(
                job_id,
                f"https://jenkins.example.com/job/{job_id}/1",
                "completed",
                {
                    "job_name": job_id,
                    "build_number": 1,
                    "failures": [],
                    "request_params": {"submitted_by": submitted_by},
                },
            )


class TestDashboardSubmittersEndpoint:
    """Tests for GET /api/dashboard/submitters and submitted_by filtering (#390)."""

    def test_lists_sorted_deduped_names(self, test_client, temp_db_path: Path) -> None:
        """Yuli/yuli collapse to one option; names come back NOCASE-sorted."""
        asyncio.run(
            _seed_submitter_results(
                temp_db_path,
                [("job-a", "Yuli"), ("job-b", "yuli"), ("job-c", "avi")],
            )
        )
        with patch.object(storage, "DB_PATH", temp_db_path):
            resp = test_client.get("/api/dashboard/submitters")
        assert resp.status_code == 200
        assert resp.json()["submitters"] == ["avi", "Yuli"]

    def test_requires_auth(self, mock_settings, temp_db_path: Path) -> None:
        """The enumeration is not a public path."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            from starlette.testclient import TestClient

            from rootcoz.main import app

            with TestClient(app) as client:
                assert client.get("/api/dashboard/submitters").status_code == 401

    def test_viewer_can_list_submitters(self, test_client, temp_db_path: Path) -> None:
        """A viewer already sees submitted_by on every row, so 200 is fine."""
        asyncio.run(_seed_submitter_results(temp_db_path, [("job-a", "yuval")]))
        created = test_client.post(
            "/api/admin/users/create",
            json={"username": "submitter_viewer", "role": "viewer"},
        )
        assert created.status_code == 200
        login = test_client.post(
            "/api/auth/login",
            json={
                "username": "submitter_viewer",
                "api_key": created.json()["api_key"],
            },
        )
        assert login.status_code == 200
        with patch.object(storage, "DB_PATH", temp_db_path):
            resp = test_client.get(
                "/api/dashboard/submitters", cookies=dict(login.cookies)
            )
        assert resp.status_code == 200
        assert resp.json()["submitters"] == ["yuval"]

    def test_filtered_endpoint_filters_by_submitter(
        self, test_client, temp_db_path: Path
    ) -> None:
        """?submitted_by narrows the filtered endpoint to matching rows."""
        asyncio.run(
            _seed_submitter_results(
                temp_db_path, [("job-yuval", "yuval"), ("job-dana", "dana")]
            )
        )
        with patch.object(storage, "DB_PATH", temp_db_path):
            resp = test_client.get(
                "/api/dashboard/filtered", params={"submitted_by": "yuval"}
            )
        assert resp.status_code == 200
        data = resp.json()
        assert {j["job_name"] for j in data["jobs"]} == {"job-yuval"}
        assert data["total"] == 1

    @pytest.mark.parametrize(
        "params", [None, {"submitted_by": ""}, {"submitted_by": ["", ""]}]
    )
    def test_filtered_endpoint_empty_submitter_is_no_filter(
        self, test_client, temp_db_path: Path, params
    ) -> None:
        """An empty submitted_by query value means unfiltered."""
        asyncio.run(
            _seed_submitter_results(
                temp_db_path, [("job-yuval", "yuval"), ("job-dana", "dana")]
            )
        )
        with patch.object(storage, "DB_PATH", temp_db_path):
            resp = test_client.get("/api/dashboard/filtered", params=params)
        assert resp.status_code == 200
        data = resp.json()
        assert {j["job_name"] for j in data["jobs"]} == {"job-yuval", "job-dana"}
        assert data["total"] == 2

    def test_filtered_endpoint_rejects_too_many_submitters(self, test_client) -> None:
        """More than 50 submitted_by values is a 400."""
        values = [f"user{i}" for i in range(51)]
        resp = test_client.get(
            "/api/dashboard/filtered", params={"submitted_by": values}
        )
        assert resp.status_code == 400
        assert "50" in resp.json()["detail"]

    def test_filtered_endpoint_rejects_too_long_submitter(self, test_client) -> None:
        """A submitted_by value longer than 64 characters is a 400."""
        resp = test_client.get(
            "/api/dashboard/filtered", params={"submitted_by": "x" * 65}
        )
        assert resp.status_code == 400
        assert "64" in resp.json()["detail"]


class TestFaviconEndpoint:
    """Tests for the GET /favicon.svg and GET /favicon.ico endpoints."""

    _UNAUTH_HEADERS: ClassVar[dict[str, str]] = {"Authorization": ""}
    _FRONTEND_PUBLIC: ClassVar[Path] = (
        Path(__file__).resolve().parent.parent / "frontend" / "public"
    )

    def test_favicon_unauth_serving_and_byte_identity(self, test_client) -> None:
        """Both /favicon.svg and /favicon.ico serve unauthenticated, cached, byte-identical SVG."""
        expected = (self._FRONTEND_PUBLIC / "favicon.svg").read_bytes()
        for path in ("/favicon.svg", "/favicon.ico"):
            resp = test_client.get(path, headers=self._UNAUTH_HEADERS)
            assert resp.status_code == 200
            assert resp.headers["content-type"] == "image/svg+xml"
            assert "max-age" in resp.headers.get("cache-control", "")
            assert resp.content == expected and "<svg" in resp.text

    def test_favicon_dist_public_fallback_cache_and_404(
        self, test_client, tmp_path: Path, monkeypatch
    ) -> None:
        """Prefers dist/ over public/, caches bytes across requests, falls back to public/, 404s when missing."""
        dist = tmp_path / "dist"
        public = tmp_path / "public"
        dist.mkdir()
        public.mkdir()
        dist_svg = b'<svg xmlns="http://www.w3.org/2000/svg"><text>dist</text></svg>'
        public_svg = b'<svg xmlns="http://www.w3.org/2000/svg"><text>dev</text></svg>'
        (dist / "favicon.svg").write_bytes(dist_svg)
        (public / "favicon.svg").write_bytes(public_svg)
        monkeypatch.setattr("rootcoz.main._FRONTEND_DIR", dist)
        monkeypatch.setattr("rootcoz.main._favicon_cache", None)

        # Prefers dist/ and caches across requests even after unlink
        assert (
            test_client.get("/favicon.svg", headers=self._UNAUTH_HEADERS).content
            == dist_svg
        )
        (dist / "favicon.svg").unlink()
        assert (
            test_client.get("/favicon.ico", headers=self._UNAUTH_HEADERS).content
            == dist_svg
        )

        # Clearing cache falls back to public/
        monkeypatch.setattr("rootcoz.main._favicon_cache", None)
        assert (
            test_client.get("/favicon.svg", headers=self._UNAUTH_HEADERS).content
            == public_svg
        )

        # Missing in both returns 404
        (public / "favicon.svg").unlink()
        monkeypatch.setattr("rootcoz.main._favicon_cache", None)
        for path in ("/favicon.svg", "/favicon.ico"):
            assert (
                test_client.get(path, headers=self._UNAUTH_HEADERS).status_code == 404
            )


class TestCommentEndpoints:
    @pytest.mark.asyncio
    async def test_add_comment(self, test_client):
        from rootcoz import storage

        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [
                {
                    "test_name": "test_foo",
                    "error": "some error",
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
        }
        await storage.save_result(
            "job-test-1", "http://jenkins", "completed", result_data
        )
        response = test_client.post(
            "/results/job-test-1/comments",
            json={"test_name": "test_foo", "comment": "opened bug"},
        )
        assert response.status_code == 201
        assert "id" in response.json()

    @pytest.mark.asyncio
    async def test_get_comments(self, test_client):
        from rootcoz import storage

        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [
                {
                    "test_name": "test_foo",
                    "error": "err",
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
        }
        await storage.save_result(
            "job-test-2", "http://jenkins", "completed", result_data
        )
        await storage.add_comment("job-test-2", "test_foo", "comment 1")
        response = test_client.get("/results/job-test-2/comments")
        assert response.status_code == 200
        data = response.json()
        assert "comments" in data
        assert "reviews" in data
        assert len(data["comments"]) == 1

    @pytest.mark.asyncio
    async def test_add_comment_nonexistent_job(self, test_client):
        response = test_client.post(
            "/results/nonexistent/comments",
            json={"test_name": "test_foo", "comment": "test"},
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_add_comment_invalid_test_name(self, test_client):
        from rootcoz import storage

        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [
                {
                    "test_name": "test_foo",
                    "error": "err",
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
        }
        await storage.save_result(
            "job-test-3", "http://jenkins", "completed", result_data
        )
        response = test_client.post(
            "/results/job-test-3/comments",
            json={"test_name": "nonexistent_test", "comment": "test"},
        )
        assert response.status_code == 400


class TestReviewedEndpoint:
    @pytest.mark.asyncio
    async def test_set_reviewed(self, test_client):
        from rootcoz import storage

        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [
                {
                    "test_name": "test_foo",
                    "error": "err",
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
        }
        await storage.save_result(
            "job-rev-1", "http://jenkins", "completed", result_data
        )
        # Create a dedicated reviewer user and authenticate via Bearer token
        # so the middleware picks up their identity.
        reviewer_name = "test-reviewer"
        _, reviewer_key = await storage.create_user(reviewer_name)
        response = test_client.put(
            "/results/job-rev-1/reviewed",
            json={"test_name": "test_foo", "reviewed": True},
            headers={"Authorization": f"Bearer {reviewer_key}"},
        )
        assert response.status_code == 200
        put_data = response.json()
        assert put_data["status"] == "ok"
        assert put_data["reviewed_by"] == reviewer_name
        response = test_client.get("/results/job-rev-1/comments")
        data = response.json()
        assert "test_foo" in data["reviews"]
        assert data["reviews"]["test_foo"]["reviewed"] is True
        assert data["reviews"]["test_foo"]["username"] == reviewer_name

    @pytest.mark.asyncio
    async def test_set_reviewed_viewer_forbidden(self, test_client):
        from rootcoz import storage

        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [
                {
                    "test_name": "test_foo",
                    "error": "err",
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
        }
        await storage.save_result(
            "job-rev-viewer", "http://jenkins", "completed", result_data
        )
        _, viewer_key = await storage.create_user("test-viewer", role="viewer")
        response = test_client.put(
            "/results/job-rev-viewer/reviewed",
            json={"test_name": "test_foo", "reviewed": True},
            headers={"Authorization": f"Bearer {viewer_key}"},
        )
        assert response.status_code == 403
        data = test_client.get("/results/job-rev-viewer/comments").json()
        assert not data["reviews"].get("test_foo", {}).get("reviewed", False)

    @pytest.mark.asyncio
    async def test_set_reviewed_nonexistent_job(self, test_client):
        response = test_client.put(
            "/results/nonexistent/reviewed",
            json={"test_name": "test_foo", "reviewed": True},
        )
        assert response.status_code == 404


class TestReviewAttribution:
    """``reviewed_at`` is the first-review anchor, exposed everywhere (#566)."""

    async def _seed(self, job_id: str = "job-attr-1") -> None:
        from rootcoz import storage

        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "",
                "failures": [
                    {
                        "test_name": "test_alpha",
                        "error": "err",
                        "analysis": {"classification": "CODE ISSUE"},
                    }
                ],
                "child_job_analyses": [
                    {
                        "job_name": "child-job",
                        "build_number": 4,
                        "failures": [
                            {
                                "test_name": "test_child",
                                "error": "err",
                                "analysis": {"classification": "PRODUCT BUG"},
                            }
                        ],
                    }
                ],
            },
        )

    async def _put(
        self, test_client, job_id: str, reviewed: bool, test_name: str = "test_alpha"
    ):
        from rootcoz import storage

        if not hasattr(self, "_key"):
            _, self._key = await storage.create_user("attr-reviewer")
        return test_client.put(
            f"/results/{job_id}/reviewed",
            json={"test_name": test_name, "reviewed": reviewed},
            headers={"Authorization": f"Bearer {self._key}"},
        )

    @pytest.mark.asyncio
    async def test_first_reviewed_at_survives_unmark_and_remark(self, test_client):
        await self._seed()

        first = await self._put(test_client, "job-attr-1", True)
        assert first.status_code == 200
        t1 = first.json()["reviewed_at"]
        assert t1 and t1.endswith("Z")

        result = test_client.get("/results/job-attr-1").json()
        top = result["result"]["failures"][0]
        assert (top["reviewed"], top["reviewed_by"], top["reviewed_at"]) == (
            True,
            "attr-reviewer",
            t1,
        )
        # Every failure in the tree carries the review fields, not just the top.
        child = result["result"]["child_job_analyses"][0]["failures"][0]
        assert {"reviewed", "reviewed_by", "reviewed_at"} <= set(child)
        full = test_client.get("/api/results/job-attr-1/full").json()
        assert full["failures"][0]["reviewed_at"] == t1

        unmarked = await self._put(test_client, "job-attr-1", False)
        assert unmarked.status_code == 200
        assert unmarked.json()["reviewed_at"] is None
        after_unmark = test_client.get("/results/job-attr-1").json()
        top = after_unmark["result"]["failures"][0]
        assert (top["reviewed"], top["reviewed_by"], top["reviewed_at"]) == (
            False,
            "",
            None,
        )
        # /comments keeps the anchor so a re-mark can restore it.
        reviews = test_client.get("/results/job-attr-1/comments").json()["reviews"]
        assert reviews["test_alpha"]["reviewed"] is False
        assert reviews["test_alpha"]["reviewed_at"] == t1

        remarked = await self._put(test_client, "job-attr-1", True)
        assert remarked.status_code == 200
        assert remarked.json()["reviewed_at"] == t1
        restored = test_client.get("/api/results/job-attr-1/full").json()
        assert restored["failures"][0]["reviewed_at"] == t1
        reviews = test_client.get("/results/job-attr-1/comments").json()["reviews"]
        assert reviews["test_alpha"]["reviewed"] is True
        assert reviews["test_alpha"]["username"] == "attr-reviewer"
        assert reviews["test_alpha"]["reviewed_at"] == t1

    @pytest.mark.asyncio
    async def test_legacy_row_stays_null_through_the_endpoint(self, test_client):
        import sqlite3

        from rootcoz import storage

        await self._seed()
        with sqlite3.connect(storage.DB_PATH) as conn:
            conn.execute(
                "INSERT INTO failure_reviews"
                " (job_id, test_name, reviewed, username)"
                " VALUES ('job-attr-1', 'test_alpha', 1, 'alice')"
            )

        result = test_client.get("/results/job-attr-1").json()
        top = result["result"]["failures"][0]
        assert (top["reviewed"], top["reviewed_by"], top["reviewed_at"]) == (
            True,
            "alice",
            None,
        )

        remark = await self._put(test_client, "job-attr-1", True)
        assert remark.status_code == 200
        assert remark.json()["reviewed_by"] == "attr-reviewer"
        assert remark.json()["reviewed_at"] is None
        assert (
            test_client.get("/results/job-attr-1").json()["result"]["failures"][0][
                "reviewed_at"
            ]
            is None
        )

    @pytest.mark.asyncio
    async def test_legacy_null_anchor_survives_unmark_and_remark(self, test_client):
        """A pre-#566 row never gets a fabricated first-review moment (#566)."""
        import sqlite3

        from rootcoz import storage

        await self._seed()
        with sqlite3.connect(storage.DB_PATH) as conn:
            conn.execute(
                "INSERT INTO failure_reviews"
                " (job_id, test_name, reviewed, username)"
                " VALUES ('job-attr-1', 'test_alpha', 1, 'alice')"
            )

        unmarked = await self._put(test_client, "job-attr-1", False)
        assert unmarked.status_code == 200
        assert unmarked.json()["reviewed_at"] is None

        remarked = await self._put(test_client, "job-attr-1", True)
        assert remarked.status_code == 200
        assert remarked.json()["reviewed_at"] is None
        top = test_client.get("/results/job-attr-1").json()["result"]["failures"][0]
        assert (top["reviewed"], top["reviewed_at"]) == (True, None)

    @pytest.mark.asyncio
    async def test_a_failure_with_an_overlong_name_is_still_reviewable(
        self, test_client
    ):
        """Stored names are unbounded, so a review body must address them."""
        from rootcoz import storage

        long_name = "test_" + "x" * 3000
        await storage.save_result(
            "job-long-name",
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "",
                "failures": [
                    {
                        "test_name": long_name,
                        "error": "err",
                        "analysis": {"classification": "CODE ISSUE"},
                    }
                ],
            },
        )

        response = await self._put(
            test_client, "job-long-name", True, test_name=long_name
        )
        assert response.status_code == 200, response.text
        assert response.json()["reviewed_at"]
        reviews = test_client.get("/results/job-long-name/comments").json()["reviews"]
        assert reviews[long_name]["reviewed"] is True

    @pytest.mark.asyncio
    async def test_reviewed_at_is_selectable_via_sparse_fields(self, test_client):
        await self._seed()
        granted = await self._put(test_client, "job-attr-1", True)
        t1 = granted.json()["reviewed_at"]

        listed = test_client.get("/api/results/fields").json()["fields"]
        assert {
            "result.failures.reviewed",
            "result.failures.reviewed_by",
            "result.failures.reviewed_at",
        } <= set(listed)

        sparse = test_client.get(
            "/results/job-attr-1",
            params={
                "fields": (
                    "result.failures.test_name,"
                    "result.failures.reviewed,"
                    "result.failures.reviewed_by,"
                    "result.failures.reviewed_at"
                )
            },
        )
        assert sparse.status_code == 200
        projected = sparse.json()["result"]["failures"]
        assert projected == [
            {
                "test_name": "test_alpha",
                "reviewed": True,
                "reviewed_by": "attr-reviewer",
                "reviewed_at": t1,
            }
        ]


class TestReviewStatusEndpoint:
    @pytest.mark.asyncio
    async def test_get_review_status(self, test_client):
        from rootcoz import storage

        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [
                {
                    "test_name": "test_a",
                    "error": "err",
                    "analysis": {"classification": "CODE ISSUE"},
                },
                {
                    "test_name": "test_b",
                    "error": "err",
                    "analysis": {"classification": "PRODUCT BUG"},
                },
            ],
        }
        await storage.save_result(
            "job-rs-1", "http://jenkins", "completed", result_data
        )
        await storage.set_reviewed("job-rs-1", "test_a", reviewed=True)
        await storage.add_comment("job-rs-1", "test_a", "bug opened")
        response = test_client.get("/results/job-rs-1/review-status")
        assert response.status_code == 200
        data = response.json()
        assert data["total_failures"] == 2
        assert data["reviewed_count"] == 1
        assert data["comment_count"] == 1


class TestChildScopeValidation:
    @pytest.mark.asyncio
    async def test_comment_child_job_without_build_number_accepted(self, test_client):
        """child_job_name with child_build_number=0 should be accepted and persisted."""
        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "child-1",
                    "build_number": 5,
                    "failures": [
                        {
                            "test_name": "test_foo",
                            "error": "err",
                            "analysis": {"classification": "CODE ISSUE"},
                        }
                    ],
                    "failed_children": [],
                }
            ],
        }
        await storage.save_result(
            "job-val-1", "http://jenkins", "completed", result_data
        )
        response = test_client.post(
            "/results/job-val-1/comments",
            json={
                "test_name": "test_foo",
                "child_job_name": "child-1",
                "child_build_number": 0,
                "comment": "test",
            },
        )
        assert response.status_code == 201
        # Verify the wildcard child scope round-tripped through storage
        comments_resp = test_client.get("/results/job-val-1/comments")
        stored_comments = comments_resp.json()["comments"]
        matching = [
            c
            for c in stored_comments
            if c["test_name"] == "test_foo" and c["child_job_name"] == "child-1"
        ]
        assert len(matching) == 1
        assert matching[0]["child_build_number"] == 0

    @pytest.mark.asyncio
    async def test_comment_build_number_without_child_job_rejected(self, test_client):
        """child_build_number without child_job_name should be rejected (422)."""
        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [
                {
                    "test_name": "test_foo",
                    "error": "err",
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
        }
        await storage.save_result(
            "job-val-2", "http://jenkins", "completed", result_data
        )
        response = test_client.post(
            "/results/job-val-2/comments",
            json={
                "test_name": "test_foo",
                "child_build_number": 42,
                "comment": "test",
            },
        )
        assert response.status_code == 422


class TestGetIssuePrompt:
    """Tests for GET /results/{job_id}/issue-prompt."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("repo_url", "token", "expected_url_part", "expected_text"),
        [
            (
                "https://github.com/org/repo:release-4.19",
                FAKE_GITHUB_TOKEN,
                "ref=release-4.19",
                "Include product version info",
            ),
            (
                "https://github.com/private-org/private-repo",
                "ghp_secret123",
                "/private-org/private-repo/",
                "Private repo prompt",
            ),
        ],
    )
    async def test_returns_prompt_with_ref_and_token(
        self,
        test_client,
        repo_url: str,
        token: str,
        expected_url_part: str,
        expected_text: str,
    ):
        job_id = f"job-ip-{len(token)}"
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "",
                "failures": [],
                "request_params": encrypt_sensitive_fields(
                    {"tests_repo_url": repo_url, "tests_repo_token": token}
                ),
            },
        )
        mock_resp = httpx.Response(
            200,
            text=expected_text,
            request=httpx.Request("GET", "https://api.github.com"),
        )
        with patch("rootcoz.main.httpx.AsyncClient") as MockClient:
            inst = _mock_async_client(MockClient, mock_resp)
            resp = test_client.get(f"/results/{job_id}/issue-prompt")
        assert resp.status_code == 200 and resp.json()["prompt"] == expected_text
        assert expected_url_part in inst.get.call_args.args[0]
        assert (
            inst.get.call_args.kwargs["headers"]["Authorization"] == f"Bearer {token}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["no_job", "no_repo", "http_404", "network_error"])
    async def test_returns_empty_on_missing_or_error(self, test_client, case: str):
        job_id = f"job-ip-{case}"
        if case != "no_job":
            await storage.save_result(
                job_id,
                "http://jenkins",
                "completed",
                {
                    "status": "completed",
                    "summary": "",
                    "failures": [],
                    "request_params": {
                        "tests_repo_url": ""
                        if case == "no_repo"
                        else "https://github.com/org/repo",
                        "tests_repo_token": "",
                    },
                },
            )
        with patch("rootcoz.main.httpx.AsyncClient") as MockClient:
            if case == "http_404":
                _mock_async_client(
                    MockClient,
                    httpx.Response(
                        404,
                        text="Not Found",
                        request=httpx.Request("GET", "https://api.github.com"),
                    ),
                )
            elif case == "network_error":
                _mock_async_client(MockClient, error=httpx.ConnectError("refused"))
            resp = test_client.get(f"/results/{job_id}/issue-prompt")
        assert resp.status_code == 200 and resp.json()["prompt"] == ""


def _make_child_preview_result(
    *,
    child_a_error: str = "AssertionError",
    child_a_classification: str = "CODE ISSUE",
    child_a_details: str = "Child A failure details",
    child_a_evidence: str = "child-A artifact log line",
    child_b_evidence: str = "child-B artifact log line",
    child_b_details: str = "Child B failure details",
) -> dict:
    """Build a result_data dict with two sibling child jobs.

    This helper eliminates duplication across GitHub and Jira preview tests.
    """
    return {
        "status": "completed",
        "summary": "Pipeline failed",
        "jenkins_url": "http://jenkins/parent/1/",
        "failures": [],
        "child_job_analyses": [
            {
                "job_name": "child-A",
                "build_number": 10,
                "jenkins_url": "http://jenkins/child-A/10/",
                "failures": [
                    {
                        "test_name": "test_alpha",
                        "error": child_a_error,
                        "analysis": {
                            "classification": child_a_classification,
                            "details": child_a_details,
                            "artifacts_evidence": child_a_evidence,
                        },
                    }
                ],
            },
            {
                "job_name": "child-B",
                "build_number": 20,
                "jenkins_url": "http://jenkins/child-B/20/",
                "failures": [
                    {
                        "test_name": "test_beta",
                        "error": "RuntimeError",
                        "analysis": {
                            "classification": "PRODUCT BUG",
                            "details": child_b_details,
                            "artifacts_evidence": child_b_evidence,
                        },
                    }
                ],
            },
        ],
    }


def _single_failure_result(
    test_name: str = "test_login_success",
    classification: str = "CODE ISSUE",
    *,
    error: str = "err",
    error_signature: str = "",
    details: str = "",
    extra_analysis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Minimal completed job result with one failure for issue-endpoint tests."""
    analysis: dict[str, Any] = {"classification": classification}
    if details:
        analysis["details"] = details
    if extra_analysis:
        analysis.update(extra_analysis)
    failure: dict[str, Any] = {
        "test_name": test_name,
        "error": error,
        "analysis": analysis,
    }
    if error_signature:
        failure["error_signature"] = error_signature
    return {"status": "completed", "summary": "", "failures": [failure]}


class TestPreviewIssueEndpoints:
    """Tests for POST /results/{job_id}/preview-{github-issue,jira-bug}."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "feature", "gen_fn", "dup_fn", "classification"),
        [
            (
                "preview-github-issue",
                "github_issues_enabled",
                "rootcoz.main.generate_github_issue_content",
                "rootcoz.main.search_github_duplicates",
                "CODE ISSUE",
            ),
            (
                "preview-gitlab-issue",
                "gitlab_issues_enabled",
                "rootcoz.main.generate_github_issue_content",
                "rootcoz.main.search_gitlab_duplicates",
                "CODE ISSUE",
            ),
            (
                "preview-jira-bug",
                "jira_enabled",
                "rootcoz.main.generate_jira_bug_content",
                "rootcoz.main.search_jira_duplicates",
                "PRODUCT BUG",
            ),
        ],
    )
    async def test_preview_returns_content_and_forwards_issue_prompt(
        self,
        test_client,
        endpoint: str,
        feature: str,
        gen_fn: str,
        dup_fn: str,
        classification: str,
    ):
        """Preview returns title/body/similar_issues and forwards issue_prompt."""
        job_id = f"job-{endpoint}"
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success", classification, details="x"),
        )
        with (
            _enable_feature(feature),
            patch(
                gen_fn, return_value={"title": "Fix: title", "body": "Body"}
            ) as mock_gen,
            patch(dup_fn, return_value=[]),
        ):
            response = test_client.post(
                f"/results/{job_id}/{endpoint}",
                json={
                    "test_name": "test_login_success",
                    "ai_provider": "claude",
                    "ai_model": "opus",
                    "issue_prompt": "Include version info",
                },
            )
        assert response.status_code == 200
        data = response.json()
        assert data["title"] == "Fix: title"
        assert data["body"] == "Body"
        assert "similar_issues" in data
        assert mock_gen.call_args.kwargs["issue_prompt"] == "Include version info"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "env"),
        [
            (
                "preview-github-issue",
                {
                    "ENABLE_GITHUB_ISSUES": "false",
                    "TESTS_REPO_URL": "https://github.com/test-org/test-repo",
                    "GITHUB_TOKEN": "ghp_test_token",  # pragma: allowlist secret  # gitleaks:allow
                },
            ),
            (
                "preview-gitlab-issue",
                {
                    "ENABLE_GITLAB_ISSUES": "false",
                    "GITLAB_URL": "https://gitlab.example.com",
                    "TESTS_REPO_URL": "https://gitlab.example.com/group/project",
                },
            ),
            (
                "preview-jira-bug",
                {
                    "ENABLE_JIRA_ISSUES": "false",
                    "JIRA_URL": "https://jira.example.com",
                    "JIRA_PROJECT_KEY": "TEST",
                    "JIRA_API_TOKEN": "test_jira_token",
                },
            ),
        ],
    )
    async def test_preview_disabled_returns_403(
        self, test_client, endpoint: str, env: dict[str, str]
    ):
        with patch.dict(os.environ, env):
            clear_settings_cache()
            try:
                response = test_client.post(
                    f"/results/any-job/{endpoint}",
                    json={
                        "test_name": "test_foo",
                        "ai_provider": "claude",
                        "ai_model": "opus",
                    },
                )
            finally:
                clear_settings_cache()
        assert response.status_code == 403
        assert "disabled" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_preview_not_found_and_invalid_test(self, test_client):
        await storage.save_result(
            "job-preview-gh-2",
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        with _enable_feature("github_issues_enabled"):
            r404 = test_client.post(
                "/results/nonexistent/preview-github-issue",
                json={"test_name": "tests.TestA.test_one"},
            )
            r400 = test_client.post(
                "/results/job-preview-gh-2/preview-github-issue",
                json={"test_name": "nonexistent_test"},
            )
        assert r404.status_code == 404
        assert r400.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "feature", "gen_fn", "dup_fn"),
        [
            (
                "preview-github-issue",
                "github_issues_enabled",
                "rootcoz.main.generate_github_issue_content",
                "rootcoz.main.search_github_duplicates",
            ),
            (
                "preview-gitlab-issue",
                "gitlab_issues_enabled",
                "rootcoz.main.generate_github_issue_content",
                "rootcoz.main.search_gitlab_duplicates",
            ),
            (
                "preview-jira-bug",
                "jira_enabled",
                "rootcoz.main.generate_jira_bug_content",
                "rootcoz.main.search_jira_duplicates",
            ),
        ],
    )
    async def test_preview_child_job_uses_child_url_without_sibling_leak(
        self, test_client, endpoint: str, feature: str, gen_fn: str, dup_fn: str
    ):
        """Child job preview uses child's jenkins_url and excludes sibling artifacts."""
        result_data = _make_child_preview_result(
            child_a_details="Child A failure",
            child_a_evidence="child-A evidence only",
            child_b_details="Child B failure",
            child_b_evidence="child-B evidence only",
        )
        job_id = f"job-child-{endpoint}"
        await storage.save_result(
            job_id, "http://jenkins/parent/1/", "completed", result_data
        )
        with (
            _enable_feature(feature),
            patch(gen_fn, return_value={"title": "T", "body": "B"}) as mock_gen,
            patch(dup_fn, return_value=[]),
        ):
            response = test_client.post(
                f"/results/{job_id}/{endpoint}",
                json={
                    "test_name": "test_alpha",
                    "child_job_name": "child-A",
                    "child_build_number": 10,
                },
            )
        assert response.status_code == 200
        kwargs = mock_gen.call_args.kwargs
        assert kwargs["jenkins_url"] == "http://jenkins/child-A/10/"
        assert "parent" not in kwargs["jenkins_url"]
        assert "child-B" not in kwargs["jenkins_url"]
        assert kwargs["failure"].test_name == "test_alpha"
        assert kwargs["failure"].analysis.artifacts_evidence == "child-A evidence only"
        assert "child-B" not in kwargs["failure"].analysis.artifacts_evidence

    @pytest.mark.asyncio
    async def test_preview_gitlab_unconfigured_400_and_viewer_403(
        self, test_client, monkeypatch: pytest.MonkeyPatch
    ):
        """preview-gitlab-issue returns 400 when GITLAB_URL is unset and 403 for viewers."""
        job_id = "job-preview-gitlab-guards"
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        monkeypatch.delenv("GITLAB_URL", raising=False)
        monkeypatch.delenv("ENABLE_GITLAB_ISSUES", raising=False)
        clear_settings_cache()
        try:
            r400 = test_client.post(
                f"/results/{job_id}/preview-gitlab-issue",
                json={"test_name": "test_login_success"},
            )
        finally:
            clear_settings_cache()
        assert r400.status_code == 400
        assert r400.json()["detail"]

        _, viewer_key = await storage.create_user("viewer-gitlab-prev", role="viewer")
        with _with_gitlab_issue_config():
            r403 = test_client.post(
                f"/results/{job_id}/preview-gitlab-issue",
                json={"test_name": "test_login_success"},
                headers={"Authorization": f"Bearer {viewer_key}"},
            )
        assert r403.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("filter_verdict", ["filtered", "unjudged"])
    async def test_preview_jira_ai_filter_and_unjudged_fallback(
        self, test_client, caplog, filter_verdict: str
    ):
        """AI-filtered matches normalize schema; None verdict falls back to raw candidates."""
        from rootcoz.models import JiraMatch

        job_id = f"job-ai-filter-{filter_verdict}"
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result(
                "test_network", "PRODUCT BUG", error="ConnectionError"
            ),
        )
        candidates = [
            {
                "key": "TEST-100",
                "title": "Connection refused in prod",
                "summary": "Connection refused in prod",
                "description": "Detailed description",
                "url": "https://jira.example.com/browse/TEST-100",
                "status": "Open",
            },
            {
                "key": "TEST-200",
                "title": "Unrelated issue",
                "summary": "Unrelated issue",
                "description": "Not relevant",
                "url": "https://jira.example.com/browse/TEST-200",
                "status": "Closed",
            },
        ]
        ai_return = (
            [
                JiraMatch(
                    key="TEST-100",
                    summary="Connection refused in prod",
                    status="Open",
                    priority="High",
                    url="https://jira.example.com/browse/TEST-100",
                    score=0.85,
                )
            ]
            if filter_verdict == "filtered"
            else None
        )
        headers = await _tracker_user(
            f"ai-filter-{filter_verdict}", jira_token="user_jira_token"
        )
        with (
            _enable_feature("jira_enabled"),
            patch(
                "rootcoz.main.generate_jira_bug_content",
                return_value={"title": "Connection refused", "body": "Body"},
            ),
            patch("rootcoz.main.search_jira_duplicates", return_value=candidates),
            patch(
                "rootcoz.main.filter_matches_with_ai",
                new_callable=AsyncMock,
                return_value=ai_return,
            ),
            capture_main_logs(caplog),
        ):
            response = test_client.post(
                f"/results/{job_id}/preview-jira-bug",
                json={
                    "test_name": "test_network",
                    "ai_provider": "claude",
                    "ai_model": "opus",
                },
                headers=headers,
            )
        assert response.status_code == 200
        similar = response.json()["similar_issues"]
        if filter_verdict == "filtered":
            assert len(similar) == 1
            match = similar[0]
            assert match["key"] == "TEST-100"
            assert match["title"] == "Connection refused in prod"
            assert match["summary"] == "Connection refused in prod"
            assert match["url"] == "https://jira.example.com/browse/TEST-100"
            assert match["status"] == "Open"
            assert match["score"] == 0.85
            assert "description" in match
        else:
            assert [m["key"] for m in similar] == ["TEST-100", "TEST-200"]
            assert all("score" not in m for m in similar)
            assert "returned no verdict for 2 candidate(s)" in caplog.text
            assert "AI relevance filtering failed" not in caplog.text

    @pytest.mark.asyncio
    async def test_preview_default_ai_uses_server_settings_for_draft_and_filter(
        self, test_client, monkeypatch
    ):
        """Empty AI override uses server settings for both draft and duplicate filter, not analysis request_params."""
        result_data = {
            **_single_failure_result(
                "test_network",
                "PRODUCT BUG",
                error="ConnectionError",
                details="Connection refused",
            ),
            "request_params": {
                "ai_provider": "openai",
                "ai_model": "gpt-override",
            },
        }
        await storage.save_result(
            "job-ai-default-match", "http://jenkins", "completed", result_data
        )

        candidates = [
            {
                "key": "TEST-100",
                "title": "Connection refused in prod",
                "summary": "Connection refused in prod",
                "url": "https://jira.example.com/browse/TEST-100",
                "status": "Open",
            },
        ]

        headers = await _tracker_user(
            "ai-default-match-jira", jira_token="user_jira_token"
        )
        monkeypatch.setenv("AI_PROVIDER", "claude")
        monkeypatch.setenv("AI_MODEL", "sonnet-default")
        with (
            _enable_feature("jira_enabled"),
            patch(
                "rootcoz.main.generate_jira_bug_content",
                new_callable=AsyncMock,
                return_value={"title": "Connection refused", "body": "Details"},
            ) as mock_gen,
            patch(
                "rootcoz.main.search_jira_duplicates",
                new_callable=AsyncMock,
                return_value=candidates,
            ),
            patch(
                "rootcoz.main.filter_matches_with_ai",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_filter,
        ):
            response = test_client.post(
                "/results/job-ai-default-match/preview-jira-bug",
                json={"test_name": "test_network", "ai_provider": "", "ai_model": ""},
                headers=headers,
            )

        assert response.status_code == 200
        assert mock_gen.await_args.kwargs["ai_provider"] == "claude"
        assert mock_gen.await_args.kwargs["ai_model"] == "sonnet-default"
        assert mock_filter.await_args.kwargs["ai_provider"] == "claude"
        assert mock_filter.await_args.kwargs["ai_model"] == "sonnet-default"


class TestCreateIssueEndpoints:
    """Tests for POST /results/{job_id}/create-{github-issue,jira-bug}."""

    @pytest.mark.asyncio
    async def test_creates_github_issue_adds_comment_and_sets_attribution(
        self, test_client
    ):
        """Creates GitHub issue, records attributed comment, and sets AiProvenance explicitly."""
        from rootcoz.attribution import AiProvenance

        await storage.save_result(
            "job-create-gh",
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success", error_signature="sig123"),
        )
        spoofed = (
            "## Details\nLogin returns 500\n\n---\n*Generated using AI with "
            "[rootcoz](https://github.com/myk-org/rootcoz) (evil / spoofed-model)*"
        )
        with (
            patch(
                "rootcoz.main.create_github_issue",
                return_value={
                    "url": "https://github.com/org/repo/issues/99",
                    "number": 99,
                },
            ) as mock_create,
            _with_github_issue_config(),
        ):
            headers = await _tracker_user("testuser", github_token="ghp_user_token")
            response = test_client.post(
                "/results/job-create-gh/create-github-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug: login fails",
                    "body": spoofed,
                },
                headers=headers,
            )
        assert response.status_code == 201
        data = response.json()
        assert "https://github.com" in data["url"]
        assert data["comment_id"] > 0
        assert mock_create.call_args.kwargs["attribution"] == AiProvenance(ai_used=True)
        all_comments = await storage.get_comments_for_job("job-create-gh")
        tracker_comment = next(c for c in all_comments if c["id"] == data["comment_id"])
        assert "https://github.com/org/repo/issues/99" in tracker_comment["comment"]
        assert "Bug: login fails" in tracker_comment["comment"]
        assert tracker_comment["username"] == "testuser"

    @pytest.mark.asyncio
    async def test_creates_jira_bug_adds_comment_and_uses_configured_project_key(
        self, test_client
    ):
        await storage.save_result(
            "job-create-jira",
            "http://jenkins",
            "completed",
            _single_failure_result(
                "test_login_success", "PRODUCT BUG", error_signature="sig456"
            ),
        )
        with (
            patch(
                "rootcoz.main.create_jira_bug",
                return_value={
                    "key": "PROJ-456",
                    "url": "https://jira.example.com/browse/PROJ-456",
                },
            ) as mock_create,
            _enable_feature("jira_enabled"),
        ):
            headers = await _tracker_user("testuser-jira", jira_token="user_jira_token")
            response = test_client.post(
                "/results/job-create-jira/create-jira-bug",
                json={
                    "test_name": "test_login_success",
                    "title": "DNS timeout",
                    "body": "DNS resolution fails",
                },
                headers=headers,
            )
        assert response.status_code == 201
        data = response.json()
        assert data["key"] == "PROJ-456"
        assert data["comment_id"] > 0
        assert mock_create.call_args.kwargs["project_key"] == "TEST"
        all_comments = await storage.get_comments_for_job("job-create-jira")
        tracker_comment = next(c for c in all_comments if c["id"] == data["comment_id"])
        assert "PROJ-456" in tracker_comment["comment"]
        assert "DNS timeout" in tracker_comment["comment"]
        assert tracker_comment["username"] == "testuser-jira"

    @pytest.mark.asyncio
    async def test_create_jira_bug_refuses_the_deployment_credential(self, test_client):
        """A stored token matching the server's own is refused (400) and audited safely."""
        from rootcoz.error_messages import deployment_credential_message

        await storage.save_result(
            "job-jira-deploy-cred",
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success", "PRODUCT BUG"),
        )
        headers = await _tracker_user("jira-deploy-cred", jira_token="test_jira_token")
        with (
            _enable_feature("jira_enabled"),
            patch("rootcoz.bug_creation.httpx.AsyncClient") as AsyncClient,
        ):
            response = test_client.post(
                "/results/job-jira-deploy-cred/create-jira-bug",
                json={
                    "test_name": "test_login_success",
                    "title": "Forbidden title",
                    "body": "Forbidden body",
                },
                headers=headers,
            )
        AsyncClient.assert_not_called()
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == deployment_credential_message()
        events = (await storage.list_audit_events(action="issue.create"))["events"]
        assert len(events) == 1
        assert events[0]["outcome"] == "denied"
        assert events[0]["target_type"] == "job"
        assert events[0]["target_id"] == "job-jira-deploy-cred"
        assert set(events[0]["details"]) == {"reason"}
        serialized = json.dumps(events[0])
        assert "Forbidden title" not in serialized
        assert "Forbidden body" not in serialized

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "env"),
        [
            (
                "create-github-issue",
                {
                    "ENABLE_GITHUB_ISSUES": "false",
                    "TESTS_REPO_URL": "https://github.com/test-org/test-repo",
                    "GITHUB_TOKEN": "ghp_test_token",  # pragma: allowlist secret  # gitleaks:allow
                },
            ),
            (
                "create-gitlab-issue",
                {
                    "ENABLE_GITLAB_ISSUES": "false",
                    "GITLAB_URL": "https://gitlab.example.com",
                    "TESTS_REPO_URL": "https://gitlab.example.com/group/project",
                },
            ),
            (
                "create-jira-bug",
                {
                    "ENABLE_JIRA_ISSUES": "false",
                    "JIRA_URL": "https://jira.example.com",
                    "JIRA_PROJECT_KEY": "TEST",
                    "JIRA_API_TOKEN": "test_jira_token",
                },
            ),
        ],
    )
    async def test_create_disabled_returns_403(
        self, test_client, endpoint: str, env: dict[str, str]
    ):
        job_id = f"job-{endpoint}-off"
        await storage.save_result(
            job_id, "http://jenkins", "completed", _single_failure_result("test_foo")
        )
        with patch.dict(os.environ, env):
            clear_settings_cache()
            try:
                response = test_client.post(
                    f"/results/{job_id}/{endpoint}",
                    json={"test_name": "test_foo", "title": "Bug", "body": "Details"},
                )
            finally:
                clear_settings_cache()
        assert response.status_code == 403
        assert "disabled" in response.json()["detail"].lower()
        if endpoint == "create-gitlab-issue":
            events = (await storage.list_audit_events(action="issue.create"))["events"]
            assert any(
                e["target_id"] == job_id
                and e["outcome"] == "denied"
                and e["details"].get("tracker") == "gitlab"
                for e in events
            )

    @pytest.mark.asyncio
    async def test_creates_gitlab_issue_attribution_attachments_tracked_in_and_audit(
        self, test_client
    ):
        """create-gitlab-issue files with caller token, AI attribution, Markdown attachments, tracked_in_type=gitlab, and audit row."""
        from uuid import uuid4

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success", error_signature="sig-gl-1"),
        )
        caller_token = (
            "glpat-caller-only-token-123"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            "gl-filer",
            gitlab_token=caller_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        captured: dict[str, Any] = {}

        async def _fake_post(
            url: str, *, json: dict[str, Any], headers: dict[str, str]
        ):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            req = httpx.Request("POST", url)
            return httpx.Response(
                201,
                json={
                    "web_url": "https://gitlab.example.com/group/project/-/issues/42",
                    "iid": 42,
                    "title": json["title"],
                },
                request=req,
            )

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.side_effect = _fake_post

        with (
            patch(
                "rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client
            ) as mock_cls,
            _with_gitlab_issue_config(PUBLIC_BASE_URL="https://rootcoz.example.com"),
        ):
            response = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug: gitlab login failure",
                    "body": "## Details\nLogin returns 500",
                    "attachments": [
                        {
                            "filename": "evidence.log",
                            "data_b64": base64.b64encode(b"trace line").decode("ascii"),
                        }
                    ],
                },
                headers=headers,
            )

        assert response.status_code == 201, response.text
        data = response.json()
        assert data["url"] == "https://gitlab.example.com/group/project/-/issues/42"
        assert data["number"] == 42
        assert data["title"] == "Bug: gitlab login failure"
        assert data["comment_id"] > 0

        assert mock_cls.call_args.kwargs["follow_redirects"] is False
        assert (
            captured["url"]
            == "https://gitlab.example.com/api/v4/projects/group%2Fproject/issues"
        )
        assert captured["headers"]["PRIVATE-TOKEN"] == caller_token
        desc = captured["json"]["description"]
        assert "Generated using AI" in desc
        assert "https://rootcoz.example.com/api/issue-attachments/" in desc
        assert r"- [evidence\.log](" in desc

        all_comments = await storage.get_comments_for_job(job_id)
        tracker_comment = next(c for c in all_comments if c["id"] == data["comment_id"])
        assert data["url"] in tracker_comment["comment"]
        assert "Bug: gitlab login failure" in tracker_comment["comment"]
        assert tracker_comment["username"] == "gl-filer"

        tracked = await storage.get_tracked_in_for_job(job_id)
        links = [link for group in tracked.values() for link in group]
        assert any(
            link["tracked_in_type"] == "gitlab"
            and link["tracked_in_url"] == data["url"]
            for link in links
        )

        events = (await storage.list_audit_events(action="issue.create"))["events"]
        assert any(
            e["target_id"] == job_id
            and e["outcome"] == "success"
            and e["details"].get("tracker") == "gitlab"
            for e in events
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("side_effect_kind", "expected_status", "expected_outcome"),
        [
            ("redirect", 502, "failure"),
            ("unexpected", 500, "failure"),
        ],
    )
    async def test_create_gitlab_issue_rejects_redirect_and_audits_failures(
        self,
        test_client,
        side_effect_kind: str,
        expected_status: int,
        expected_outcome: str,
    ):
        """3xx redirects are rejected without following; refusals & failures audit tracker=gitlab."""
        job_id = f"job-create-gl-{side_effect_kind}"
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        caller_token = (
            "glpat-caller-redir-token-123"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            f"gl-{side_effect_kind}",
            gitlab_token=caller_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        if side_effect_kind == "redirect":
            req = httpx.Request(
                "POST",
                "https://gitlab.example.com/api/v4/projects/group%2Fproject/issues",
            )
            fake_client.post.return_value = httpx.Response(
                302, headers={"location": "https://evil.example/steal"}, request=req
            )
            ctx_patch = patch(
                "rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client
            )
        else:
            ctx_patch = patch(
                "rootcoz.main.create_gitlab_issue",
                side_effect=RuntimeError("boom"),
            )

        with ctx_patch, _with_gitlab_issue_config():
            if side_effect_kind == "unexpected":
                with pytest.raises(RuntimeError, match="boom"):
                    test_client.post(
                        f"/results/{job_id}/create-gitlab-issue",
                        json={
                            "test_name": "test_login_success",
                            "title": "Bug",
                            "body": "Details",
                        },
                        headers=headers,
                    )
            else:
                response = test_client.post(
                    f"/results/{job_id}/create-gitlab-issue",
                    json={
                        "test_name": "test_login_success",
                        "title": "Bug",
                        "body": "Details",
                    },
                    headers=headers,
                )
                assert response.status_code == expected_status
                detail = response.json()["detail"]
                assert detail
                assert "not filed" in detail
                assert "evil.example" not in detail

        events = (await storage.list_audit_events(action="issue.create"))["events"]
        matching = [e for e in events if e["target_id"] == job_id]
        assert len(matching) == 1
        assert matching[0]["outcome"] == expected_outcome
        assert matching[0]["details"].get("tracker") == "gitlab"
        if side_effect_kind == "redirect":
            assert matching[0]["details"].get("upstream_status") == 302

    @pytest.mark.asyncio
    async def test_create_gitlab_issue_refuses_deployment_token_without_http_call(
        self, test_client
    ):
        """Caller token matching deployment GITLAB_TOKEN is refused (400), makes no HTTP call, never echoes token, and audits."""
        from uuid import uuid4

        from rootcoz.gitlab import (
            GitLabDeploymentCredentialRefused,
            create_gitlab_issue,
        )

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        server_token = (
            "$$GLTOKEN_deploy9999$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            "gl-same-as-deploy",
            gitlab_token=server_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            _with_gitlab_issue_config(
                GITLAB_TOKEN=server_token,
                PUBLIC_BASE_URL="https://rootcoz.example.com",
            ),
        ):
            with pytest.raises(GitLabDeploymentCredentialRefused) as direct_exc:
                await create_gitlab_issue(
                    title="Bug",
                    body="Details",
                    repo_url="https://gitlab.example.com/group/project",
                    gitlab_url="https://gitlab.example.com",
                    gitlab_token=server_token,
                )
            assert str(direct_exc.value)
            assert server_token not in str(direct_exc.value)

            response = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug",
                    "body": "Details",
                    "attachments": [
                        {
                            "filename": "trace.log",
                            "data_b64": base64.b64encode(b"line").decode("ascii"),
                        }
                    ],
                },
                headers=headers,
            )

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert detail
        assert server_token not in detail
        fake_client.post.assert_not_called()

        events = (await storage.list_audit_events(action="issue.create"))["events"]
        matching = [e for e in events if e["target_id"] == job_id]
        assert len(matching) == 1
        assert matching[0]["outcome"] == "denied"
        assert matching[0]["details"].get("tracker") == "gitlab"

    @pytest.mark.asyncio
    async def test_create_gitlab_issue_connect_timeout_unreachable_and_rolls_back_attachments(
        self, test_client
    ):
        """ConnectTimeout reports GitLab API unreachable (not 'may already be filed') and rolls back reserved attachments."""
        from uuid import uuid4

        from rootcoz import issue_attachments

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        caller_token = (
            "$$GLTOKEN_conn_timeout$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            "gl-conn-timeout",
            gitlab_token=caller_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.side_effect = httpx.ConnectTimeout("timed out connecting")

        deleted_ids: list[str] = []
        orig_delete = issue_attachments.delete_stored

        async def _spy_delete(rows):
            deleted_ids.extend(row["id"] for row in rows)
            return await orig_delete(rows)

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            patch("rootcoz.issue_attachments.delete_stored", side_effect=_spy_delete),
            _with_gitlab_issue_config(PUBLIC_BASE_URL="https://rootcoz.example.com"),
        ):
            response = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug",
                    "body": "Details",
                    "attachments": [
                        {
                            "filename": "evidence.log",
                            "data_b64": base64.b64encode(b"trace").decode("ascii"),
                        }
                    ],
                },
                headers=headers,
            )

        assert response.status_code == 502, response.text
        assert "not filed" in response.json()["detail"]
        assert len(deleted_ids) == 1
        assert await storage.get_issue_attachment(deleted_ids[0]) is None

    @pytest.mark.asyncio
    async def test_create_gitlab_issue_504_retains_hosted_attachments(
        self, test_client
    ):
        """Upstream 504 may have already filed the issue: returns 502 and retains hosted attachments."""
        import re
        from uuid import uuid4

        from rootcoz import issue_attachments

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        caller_token = (
            "$$GLTOKEN_gateway504$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            "gl-gateway-504",
            gitlab_token=caller_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        req = httpx.Request(
            "POST",
            "https://gitlab.example.com/api/v4/projects/group%2Fproject/issues",
        )
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.return_value = httpx.Response(
            504, text="Gateway Timeout", request=req
        )

        deleted_ids: list[str] = []
        orig_delete = issue_attachments.delete_stored

        async def _spy_delete(rows):
            deleted_ids.extend(row["id"] for row in rows)
            return await orig_delete(rows)

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            patch("rootcoz.issue_attachments.delete_stored", side_effect=_spy_delete),
            _with_gitlab_issue_config(PUBLIC_BASE_URL="https://rootcoz.example.com"),
        ):
            response = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug",
                    "body": "Details",
                    "attachments": [
                        {
                            "filename": "evidence.log",
                            "data_b64": base64.b64encode(b"trace").decode("ascii"),
                        }
                    ],
                },
                headers=headers,
            )

        assert response.status_code == 502, response.text
        assert "not filed" not in response.json()["detail"]
        assert deleted_ids == []
        posted_desc = fake_client.post.call_args.kwargs["json"]["description"]
        match = re.search(
            r"https://rootcoz\.example\.com/api/issue-attachments/([0-9a-f-]+)",
            posted_desc,
        )
        assert match is not None
        att_id = match.group(1)
        assert await storage.get_issue_attachment(att_id) is not None
        dl = test_client.get(f"/api/issue-attachments/{att_id}", headers=headers)
        assert dl.status_code == 200
        assert dl.content == b"trace"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw_body",
        [
            pytest.param(b"\xff\xfe", id="invalid-utf8"),
            pytest.param(b"{malformed-json", id="malformed-json"),
            pytest.param(b"[]", id="non-object-json"),
        ],
    )
    async def test_create_gitlab_issue_unreadable_2xx_returns_502_and_retains_attachments(
        self, test_client, raw_body: bytes
    ):
        """Undecodable or malformed 201 create replies answer 502 and keep hosted attachments."""
        import base64
        import re
        from uuid import uuid4

        from rootcoz import issue_attachments

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        caller_token = (
            "$$GLTOKEN_unreadable2xx$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            f"gl-unreadable-{uuid4().hex[:8]}",
            gitlab_token=caller_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        req = httpx.Request(
            "POST",
            "https://gitlab.example.com/api/v4/projects/group%2Fproject/issues",
        )
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.return_value = httpx.Response(
            201, content=raw_body, request=req
        )

        deleted_ids: list[str] = []
        orig_delete = issue_attachments.delete_stored

        async def _spy_delete(rows):
            deleted_ids.extend(row["id"] for row in rows)
            return await orig_delete(rows)

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            patch("rootcoz.issue_attachments.delete_stored", side_effect=_spy_delete),
            _with_gitlab_issue_config(PUBLIC_BASE_URL="https://rootcoz.example.com"),
        ):
            response = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug",
                    "body": "Details",
                    "attachments": [
                        {
                            "filename": "evidence.log",
                            "data_b64": base64.b64encode(b"trace").decode("ascii"),
                        }
                    ],
                },
                headers=headers,
            )

        assert response.status_code == 502, response.text
        assert "may already be filed" in response.json()["detail"]
        assert deleted_ids == []
        posted_desc = fake_client.post.call_args.kwargs["json"]["description"]
        match = re.search(
            r"https://rootcoz\.example\.com/api/issue-attachments/([0-9a-f-]+)",
            posted_desc,
        )
        assert match is not None
        assert await storage.get_issue_attachment(match.group(1)) is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode",
        [
            pytest.param(
                "different_instance", id="saved-for-gitlab-a-used-on-gitlab-b"
            ),
            pytest.param("unbound_legacy", id="legacy-token-without-bound-url"),
        ],
    )
    async def test_gitlab_token_instance_binding_refuses_mismatch_and_resave_rebinds(
        self, test_client, mode: str
    ):
        """Saved GitLab tokens are bound to GITLAB_URL: mismatches and unbound tokens make zero HTTP calls."""
        from uuid import uuid4

        gitlab_a = "https://gitlab-a.example.com"
        gitlab_b = "https://gitlab-b.example.com"
        caller_token = (
            "$$GLTOKEN_instance_bound$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        username = f"gl-bound-{mode}-{uuid4().hex[:8]}"
        headers = await _tracker_user(username)

        if mode == "different_instance":
            with _with_gitlab_issue_config(
                GITLAB_URL=gitlab_a,
                TESTS_REPO_URL=f"{gitlab_a}/group/project",
            ):
                save_resp = test_client.put(
                    "/api/user/tokens",
                    json={"gitlab_token": caller_token},
                    headers=headers,
                )
            assert save_resp.status_code == 200, save_resp.text
            assert await storage.get_user_gitlab_token_with_url(username) == (
                caller_token,
                gitlab_a,
            )
        else:
            await storage.save_user_tokens(
                username, gitlab_token=caller_token, gitlab_token_url=""
            )
            assert await storage.get_user_gitlab_token_with_url(username) == (
                caller_token,
                "",
            )

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient") as mock_gl_client,
            patch(
                "rootcoz.main.generate_github_issue_content",
                new_callable=AsyncMock,
                return_value={"title": "Draft", "body": "Body"},
            ),
            _with_gitlab_issue_config(
                GITLAB_URL=gitlab_b,
                TESTS_REPO_URL=f"{gitlab_b}/group/project",
            ),
        ):
            test_resp = test_client.post(
                "/api/user/tokens/test/gitlab", headers=headers
            )
            preview_resp = test_client.post(
                f"/results/{job_id}/preview-gitlab-issue",
                json={"test_name": "test_login_success"},
                headers=headers,
            )
            create_resp = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug",
                    "body": "Details",
                },
                headers=headers,
            )

            mock_gl_client.assert_not_called()
            assert test_resp.status_code == 200, test_resp.text
            assert test_resp.json()["ok"] is False
            assert "Profile Settings" in test_resp.json()["message"]

            assert preview_resp.status_code == 200, preview_resp.text
            assert preview_resp.json()["similar_issues"] == []

            assert create_resp.status_code == 400, create_resp.text
            assert "Profile Settings" in create_resp.json()["detail"]

            # Re-saving the same token under gitlab_b re-binds it, audits the update, and succeeds.
            resave_resp = test_client.put(
                "/api/user/tokens",
                json={"gitlab_token": caller_token},
                headers=headers,
            )
            assert resave_resp.status_code == 200, resave_resp.text
            assert await storage.get_user_gitlab_token_with_url(username) == (
                caller_token,
                gitlab_b,
            )
            events = (
                await storage.list_audit_events(
                    action="user.tracker_token_set", actor=username
                )
            )["events"]
            expected_set_count = 2 if mode == "different_instance" else 1
            assert (
                sum(1 for e in events if e["details"].get("field") == "gitlab_token")
                == expected_set_count
            )

            fake_ok = AsyncMock()
            fake_ok.__aenter__.return_value = fake_ok
            fake_ok.__aexit__.return_value = False
            fake_ok.get.return_value = httpx.Response(
                200,
                json={"username": "gl-user-b"},
                request=httpx.Request("GET", f"{gitlab_b}/api/v4/user"),
            )
            fake_ok.post.return_value = httpx.Response(
                201,
                json={
                    "web_url": f"{gitlab_b}/group/project/-/issues/5",
                    "iid": 5,
                    "title": "Bug",
                },
                request=httpx.Request(
                    "POST", f"{gitlab_b}/api/v4/projects/group%2Fproject/issues"
                ),
            )
            mock_gl_client.return_value = fake_ok

            ok_test = test_client.post("/api/user/tokens/test/gitlab", headers=headers)
            ok_create = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug",
                    "body": "Details",
                },
                headers=headers,
            )
            assert ok_test.status_code == 200 and ok_test.json()["ok"] is True
            assert ok_create.status_code == 201, ok_create.text
            assert ok_create.json()["url"] == f"{gitlab_b}/group/project/-/issues/5"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "case",
            "next_gitlab_url",
            "extra_fields",
            "expected_bound_url",
            "expected_gl_audits",
        ),
        [
            pytest.param(
                "multi-field-instance-switch",
                "https://gitlab-b.example.com",
                {"github_token": "ghp_updated_token"},  # pragma: allowlist secret
                "https://gitlab-a.example.com",
                1,
                id="multi-field-save-preserves-binding-on-instance-switch",
            ),
            pytest.param(
                "multi-field-gitlab-url-unset",
                "",
                {"github_token": "ghp_updated_token"},  # pragma: allowlist secret
                "https://gitlab-a.example.com",
                1,
                id="multi-field-save-preserves-binding-when-gitlab-url-unset",
            ),
            pytest.param(
                "single-field-resave-rebinds",
                "https://gitlab-b.example.com",
                {},
                "https://gitlab-b.example.com",
                2,
                id="single-field-resave-rebinds-and-audits",
            ),
        ],
    )
    async def test_save_user_tokens_gitlab_rebind_rules(
        self,
        test_client,
        case: str,
        next_gitlab_url: str,
        extra_fields: dict[str, str],
        expected_bound_url: str,
        expected_gl_audits: int,
    ):
        """Multi-field saves never silently rebind or wipe untouched gitlab_token; single-field resave rebinds."""
        from uuid import uuid4

        gitlab_a = "https://gitlab-a.example.com"
        caller_token = (
            "$$GLTOKEN_rebind_guard$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        username = f"gl-rebind-{case}-{uuid4().hex[:8]}"
        headers = await _tracker_user(username)

        with _with_gitlab_issue_config(
            GITLAB_URL=gitlab_a,
            TESTS_REPO_URL=f"{gitlab_a}/group/project",
        ):
            init_resp = test_client.put(
                "/api/user/tokens",
                json={"gitlab_token": caller_token},
                headers=headers,
            )
        assert init_resp.status_code == 200, init_resp.text

        payload = {"gitlab_token": caller_token, **extra_fields}
        with _with_gitlab_issue_config(
            GITLAB_URL=next_gitlab_url,
            TESTS_REPO_URL=(
                f"{next_gitlab_url}/group/project" if next_gitlab_url else ""
            ),
        ):
            save_resp = test_client.put(
                "/api/user/tokens",
                json=payload,
                headers=headers,
            )
            assert save_resp.status_code == 200, save_resp.text

            tokens, bound_url = await storage.get_user_tokens_with_gitlab_url(username)
            assert tokens["gitlab_token"] == caller_token
            assert bound_url == expected_bound_url
            for field, val in extra_fields.items():
                assert tokens[field] == val

            events = (
                await storage.list_audit_events(
                    action="user.tracker_token_set", actor=username
                )
            )["events"]
            assert (
                sum(1 for e in events if e["details"].get("field") == "gitlab_token")
                == expected_gl_audits
            )

            if case == "multi-field-instance-switch":
                job_id = str(uuid4())
                await storage.save_result(
                    job_id,
                    "http://jenkins",
                    "completed",
                    _single_failure_result("test_login_success"),
                )
                with patch("rootcoz.gitlab.httpx.AsyncClient") as mock_gl_client:
                    probe_resp = test_client.post(
                        "/api/user/tokens/test/gitlab", headers=headers
                    )
                    create_resp = test_client.post(
                        f"/results/{job_id}/create-gitlab-issue",
                        json={
                            "test_name": "test_login_success",
                            "title": "Bug",
                            "body": "Details",
                        },
                        headers=headers,
                    )
                    mock_gl_client.assert_not_called()
                    assert probe_resp.status_code == 200
                    assert probe_resp.json()["ok"] is False
                    assert create_resp.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "server_gitlab_url",
            "payload",
            "expected_status",
            "expected_token",
            "expected_bound_url",
        ),
        [
            pytest.param(
                "https://gitlab-b.example.com",
                {
                    "gitlab_token": "gl-new-token-value",  # pragma: allowlist secret
                    "expected_gitlab_url": "https://gitlab-a.example.com",
                },
                409,
                "gl-initial-token-value",  # pragma: allowlist secret
                "https://gitlab-a.example.com",
                id="new-token-mismatched-expected-url-returns-409",
            ),
            pytest.param(
                "https://gitlab-b.example.com",
                {
                    "gitlab_token": "gl-initial-token-value",  # pragma: allowlist secret
                    "expected_gitlab_url": "https://gitlab-a.example.com",
                },
                409,
                "gl-initial-token-value",  # pragma: allowlist secret
                "https://gitlab-a.example.com",
                id="single-field-rebind-mismatched-expected-url-returns-409",
            ),
            pytest.param(
                "https://gitlab-b.example.com",
                {
                    "gitlab_token": "gl-new-token-value",  # pragma: allowlist secret
                    "expected_gitlab_url": "https://GITLAB-B.EXAMPLE.COM:443/",
                },
                200,
                "gl-new-token-value",  # pragma: allowlist secret
                "https://gitlab-b.example.com",
                id="new-token-canonical-match-succeeds-and-rebinds",
            ),
            pytest.param(
                "",
                {
                    "gitlab_token": "gl-new-token-value",  # pragma: allowlist secret
                    "expected_gitlab_url": "",
                },
                200,
                "gl-new-token-value",  # pragma: allowlist secret
                "",
                id="new-token-both-expected-and-server-empty-succeeds",
            ),
            pytest.param(
                "https://gitlab-b.example.com",
                {
                    "gitlab_token": "",
                    "expected_gitlab_url": "https://gitlab-a.example.com",
                },
                200,
                "",
                "",
                id="clearing-token-succeeds-despite-expected-url-mismatch",
            ),
            pytest.param(
                "https://gitlab-b.example.com",
                {
                    "gitlab_token": "gl-initial-token-value",  # pragma: allowlist secret
                    "github_token": "ghp_updated_gh_token",  # pragma: allowlist secret
                    "expected_gitlab_url": "https://gitlab-a.example.com",
                },
                200,
                "gl-initial-token-value",  # pragma: allowlist secret
                "https://gitlab-a.example.com",
                id="multi-field-unchanged-gitlab-token-succeeds-and-preserves-binding",
            ),
            pytest.param(
                "https://gitlab-a.example.com",
                {
                    "gitlab_token": "gl-new-token-value",  # pragma: allowlist secret
                    "expected_gitlab_url": 123,
                },
                400,
                "gl-initial-token-value",  # pragma: allowlist secret
                "https://gitlab-a.example.com",
                id="non-string-expected-url-returns-400",
            ),
        ],
    )
    async def test_save_user_tokens_expected_gitlab_url_guard(
        self,
        test_client,
        server_gitlab_url: str,
        payload: dict[str, Any],
        expected_status: int,
        expected_token: str,
        expected_bound_url: str,
    ):
        """PUT /api/user/tokens rejects mismatched expected_gitlab_url on bind/rebind without mutating storage."""
        from uuid import uuid4

        gitlab_a = "https://gitlab-a.example.com"
        initial_token = "gl-initial-token-value"  # pragma: allowlist secret
        username = f"gl-exp-{uuid4().hex[:8]}"
        headers = await _tracker_user(username)

        with _with_gitlab_issue_config(
            GITLAB_URL=gitlab_a,
            TESTS_REPO_URL=f"{gitlab_a}/group/project",
        ):
            init_resp = test_client.put(
                "/api/user/tokens",
                json={"gitlab_token": initial_token},
                headers=headers,
            )
        assert init_resp.status_code == 200, init_resp.text

        with _with_gitlab_issue_config(
            GITLAB_URL=server_gitlab_url,
            TESTS_REPO_URL=(
                f"{server_gitlab_url}/group/project" if server_gitlab_url else ""
            ),
        ):
            resp = test_client.put("/api/user/tokens", json=payload, headers=headers)

        assert resp.status_code == expected_status, resp.text
        tokens, bound_url = await storage.get_user_tokens_with_gitlab_url(username)
        assert tokens["gitlab_token"] == expected_token
        assert bound_url == expected_bound_url
        if "github_token" in payload and expected_status == 200:
            assert tokens["github_token"] == payload["github_token"]
        if expected_status == 409:
            refusals = (
                await storage.list_audit_events(
                    action="user.tracker_token_set", actor=username
                )
            )["events"]
            assert any(
                e["outcome"] == "failure" and e["details"].get("reason") == "conflict"
                for e in refusals
            )

    @pytest.mark.parametrize(
        ("stored_url", "target_url", "expected"),
        [
            ("https://GitLab.Example.com:443", "https://gitlab.example.com", True),
            ("https://gitlab.example.com", "HTTPS://GITLAB.EXAMPLE.COM:443/", True),
            ("http://gitlab.local:80", "http://gitlab.local", True),
            ("http://GITLAB.LOCAL:80/sub/", "http://gitlab.local/sub", True),
            (
                "https://gitlab.example.com/subpath/",
                "https://gitlab.example.com/subpath",
                True,
            ),
            ("https://gitlab.example.com:8443", "https://gitlab.example.com", False),
            ("http://gitlab.example.com:443", "http://gitlab.example.com", False),
            ("https://gitlab.example.com:80", "https://gitlab.example.com", False),
            ("http://gitlab.example.com", "https://gitlab.example.com", False),
            ("https://gitlab-a.example.com", "https://gitlab-b.example.com", False),
            (
                "https://gitlab.example.com/sub",
                "https://gitlab.example.com/other",
                False,
            ),
            ("https://gitlab.example.com/sub", "https://gitlab.example.com/Sub", False),
            ("", "https://gitlab.example.com", False),
            ("https://gitlab.example.com", "", False),
            ("not-a-url", "https://gitlab.example.com", False),
            ("https://gitlab.example.com", "ftp://gitlab.example.com", False),
        ],
    )
    def test_gitlab_token_matches_instance_canonical_comparison(
        self, stored_url: str, target_url: str, expected: bool
    ):
        """Instance matching normalizes host casing and default ports while failing closed on differences."""
        from rootcoz.main import _gitlab_token_matches_instance

        assert _gitlab_token_matches_instance(stored_url, target_url) is expected

    @pytest.mark.asyncio
    async def test_create_gitlab_issue_non_ascii_caller_token_refused_pre_send(
        self, test_client
    ):
        """Non-ASCII caller token fails pre-send validation (400) even when deployment GITLAB_TOKEN is set."""
        from uuid import uuid4

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        headers = await _tracker_user(
            "gl-non-ascii",
            gitlab_token="glpat-héllo-token",  # pragma: allowlist secret
            gitlab_token_url="https://gitlab.example.com",
        )
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            patch(
                "rootcoz.storage.reserve_issue_attachments",
                wraps=storage.reserve_issue_attachments,
            ) as reserve_spy,
            _with_gitlab_issue_config(
                GITLAB_TOKEN="$$GLTOKEN_deploy_ascii$$",  # pragma: allowlist secret  # gitleaks:allow
                PUBLIC_BASE_URL="https://rootcoz.example.com",
            ),
        ):
            response = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug",
                    "body": "Details",
                    "attachments": [
                        {
                            "filename": "evidence.log",
                            "data_b64": base64.b64encode(b"trace").decode("ascii"),
                        }
                    ],
                },
                headers=headers,
            )

        assert response.status_code == 400, response.text
        assert "Invalid GitLab token format" in response.json()["detail"]
        fake_client.post.assert_not_called()
        reserve_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_create_gitlab_issue_invalid_url_returns_400_without_echoing_and_rolls_back_attachments(
        self, test_client
    ):
        """httpx.InvalidURL from client.post returns 400 without echoing URL/exception and rolls back attachments."""
        from uuid import uuid4

        from rootcoz import issue_attachments

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        caller_token = (
            "$$GLTOKEN_invalid_url$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            "gl-invalid-url",
            gitlab_token=caller_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        sentinel = "secret-internal-host-12345"
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.side_effect = httpx.InvalidURL(
            f"Invalid port in https://{sentinel}:bad/api/v4"
        )

        deleted_ids: list[str] = []
        orig_delete = issue_attachments.delete_stored

        async def _spy_delete(rows):
            deleted_ids.extend(row["id"] for row in rows)
            return await orig_delete(rows)

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            patch("rootcoz.issue_attachments.delete_stored", side_effect=_spy_delete),
            _with_gitlab_issue_config(PUBLIC_BASE_URL="https://rootcoz.example.com"),
        ):
            response = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json={
                    "test_name": "test_login_success",
                    "title": "Bug",
                    "body": "Details",
                    "attachments": [
                        {
                            "filename": "evidence.log",
                            "data_b64": base64.b64encode(b"trace").decode("ascii"),
                        }
                    ],
                },
                headers=headers,
            )

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert detail
        assert sentinel not in detail
        assert len(deleted_ids) == 1
        assert await storage.get_issue_attachment(deleted_ids[0]) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("job_repo", "additional_repos", "server_repo", "override_url", "expected"),
        [
            pytest.param(
                "https://github.com/org/tests",
                [],
                "https://gitlab.example.com/group/server-default",
                "",
                "https://gitlab.example.com/group/server-default",
                id="github-job-falls-back-to-gitlab-server-default",
            ),
            pytest.param(
                "https://github.com/org/tests",
                [
                    {"name": "gh-extra", "url": "https://github.com/org/other"},
                    {
                        "name": "gl-extra",
                        "url": "https://gitlab.example.com/group/extra-repo",
                    },
                ],
                "https://gitlab.example.com/group/server-default",
                "",
                "https://gitlab.example.com/group/server-default",
                id="github-job-skips-gitlab-additional-repo-for-server-default",
            ),
            pytest.param(
                "https://github.com/org/tests",
                [
                    {
                        "name": "gl-extra",
                        "url": "https://gitlab.example.com/group/extra-repo",
                    }
                ],
                "https://github.com/org/server-tests",
                "",
                "",
                id="gitlab-additional-repo-not-auto-picked-when-no-usable-default",
            ),
            pytest.param(
                "https://github.com/org/tests",
                [
                    {
                        "name": "gl-extra",
                        "url": "https://gitlab.example.com/group/extra-repo",
                    }
                ],
                "https://github.com/org/server-tests",
                "https://gitlab.example.com/group/extra-repo",
                "https://gitlab.example.com/group/extra-repo",
                id="explicit-gitlab-override-to-additional-repo-works",
            ),
            pytest.param(
                "https://github.com/org/tests",
                [{"name": "gh-extra", "url": "https://github.com/org/other"}],
                "https://github.com/org/server-tests",
                "",
                "",
                id="no-gitlab-candidate-returns-empty",
            ),
            pytest.param(
                "https://gitlab.example.com/group/job-repo",
                [],
                "https://gitlab.example.com/group/server-default",
                "https://github.com/org/explicit-non-gitlab",
                "https://github.com/org/explicit-non-gitlab",
                id="explicit-non-gitlab-override-returned-verbatim",
            ),
        ],
    )
    async def test_gitlab_repo_url_resolution_and_endpoints(
        self,
        test_client,
        job_repo: str,
        additional_repos: list[dict[str, str]],
        server_repo: str,
        override_url: str,
        expected: str,
    ):
        """Implicit GitLab repo resolution skips non-GitLab hosts; explicit overrides fail with 400."""
        from urllib.parse import quote
        from uuid import uuid4

        from rootcoz.config import get_settings
        from rootcoz.main import _resolve_gitlab_repo_url

        job_id = str(uuid4())
        result_data = {
            **_single_failure_result("test_login_success"),
            "request_params": {
                "tests_repo_url": job_repo,
                "additional_repos": additional_repos,
            },
        }
        await storage.save_result(job_id, "http://jenkins", "completed", result_data)
        caller_token = (
            "$$GLTOKEN_resolve123$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            f"gl-resolve-{uuid4().hex[:8]}",
            gitlab_token=caller_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        captured_urls: list[str] = []

        async def _fake_post(
            url: str, *, json: dict[str, Any], headers: dict[str, str]
        ):
            captured_urls.append(url)
            req = httpx.Request("POST", url)
            return httpx.Response(
                201,
                json={
                    "web_url": "https://gitlab.example.com/group/project/-/issues/7",
                    "iid": 7,
                    "title": json["title"],
                },
                request=req,
            )

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.side_effect = _fake_post

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            patch(
                "rootcoz.main.generate_github_issue_content",
                new_callable=AsyncMock,
                return_value={"title": "Draft title", "body": "Draft body"},
            ),
            patch(
                "rootcoz.main.search_gitlab_duplicates",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_dup_search,
            _with_gitlab_issue_config(TESTS_REPO_URL=server_repo),
        ):
            assert (
                _resolve_gitlab_repo_url(get_settings(), result_data, override_url)
                == expected
            )

            create_body: dict[str, Any] = {
                "test_name": "test_login_success",
                "title": "Bug",
                "body": "Details",
            }
            if override_url:
                create_body["gitlab_repo_url"] = override_url

            create_resp = test_client.post(
                f"/results/{job_id}/create-gitlab-issue",
                json=create_body,
                headers=headers,
            )

            if expected.startswith("https://gitlab.example.com/"):
                assert create_resp.status_code == 201, create_resp.text
                project_path = expected.removeprefix("https://gitlab.example.com/")
                assert captured_urls == [
                    f"https://gitlab.example.com/api/v4/projects/{quote(project_path, safe='')}/issues"
                ]
            else:
                assert create_resp.status_code == 400, create_resp.text
                assert create_resp.json()["detail"]
                if not override_url:
                    assert "additional_repos" not in create_resp.json()["detail"]
                fake_client.post.assert_not_called()

            if not expected:
                preview_resp = test_client.post(
                    f"/results/{job_id}/preview-gitlab-issue",
                    json={"test_name": "test_login_success"},
                    headers=headers,
                )
                assert preview_resp.status_code == 200, preview_resp.text
                assert preview_resp.json()["similar_issues"] == []
                mock_dup_search.assert_not_awaited()
            elif override_url and not expected.startswith(
                "https://gitlab.example.com/"
            ):
                preview_resp = test_client.post(
                    f"/results/{job_id}/preview-gitlab-issue",
                    json={
                        "test_name": "test_login_success",
                        "gitlab_repo_url": override_url,
                    },
                    headers=headers,
                )
                assert preview_resp.status_code == 400, preview_resp.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("job_repo", "additional_repos", "server_repo", "override_url", "expected"),
        [
            pytest.param(
                "https://github.com/org/job-repo",
                [],
                "https://github.com/org/server-default",
                "https://github.com/org/explicit-repo",
                "https://github.com/org/explicit-repo",
                id="explicit-github-override-wins",
            ),
            pytest.param(
                "https://github.com/org/job-repo:main",
                [{"name": "extra", "url": "https://github.com/org/extra-repo"}],
                "https://github.com/org/server-default",
                "",
                "https://github.com/org/job-repo",
                id="job-tests-repo-url-beats-additional-and-server",
            ),
            pytest.param(
                "https://gitlab.example.com/group/project",
                [
                    {
                        "name": "gl-extra",
                        "url": "https://gitlab.example.com/group/other",
                    },
                    {"name": "gh-extra", "url": "https://github.com/org/extra-repo"},
                ],
                "https://github.com/org/server-default",
                "",
                "https://github.com/org/server-default",
                id="gitlab-job-skips-github-additional-repo-for-server-default",
            ),
            pytest.param(
                "https://gitlab.example.com/group/project",
                [{"name": "gh-extra", "url": "https://github.com/org/extra-repo"}],
                "https://gitlab.example.com/group/server-default",
                "",
                "",
                id="github-additional-repo-not-auto-picked-when-no-usable-default",
            ),
            pytest.param(
                "https://gitlab.example.com/group/project",
                [{"name": "gh-extra", "url": "https://github.com/org/extra-repo"}],
                "https://gitlab.example.com/group/server-default",
                "https://github.com/org/extra-repo",
                "https://github.com/org/extra-repo",
                id="explicit-github-override-to-additional-repo-works",
            ),
            pytest.param(
                "https://gitlab.example.com/group/project",
                [],
                "https://github.com/org/server-default",
                "",
                "https://github.com/org/server-default",
                id="gitlab-job-falls-back-to-github-server-default",
            ),
            pytest.param(
                "https://gitlab.example.com/group/project",
                [
                    {
                        "name": "gl-extra",
                        "url": "https://gitlab.example.com/group/other",
                    }
                ],
                "https://gitlab.example.com/group/server-default",
                "",
                "",
                id="no-github-candidate-returns-empty",
            ),
            pytest.param(
                "https://github.com/org/job-repo",
                [],
                "https://github.com/org/server-default",
                "https://github.com:443/org/explicit-repo",
                "https://github.com:443/org/explicit-repo",
                id="explicit-github-default-port-443-works",
            ),
            pytest.param(
                "https://github.com/org/job-repo",
                [],
                "https://github.com/org/server-default",
                "https://gitlab.example.com/group/non-github",
                "https://gitlab.example.com/group/non-github",
                id="explicit-non-github-override-rejected",
            ),
            pytest.param(
                "https://github.com/org/job-repo",
                [],
                "https://github.com/org/server-default",
                "not-a-valid-url",
                "not-a-valid-url",
                id="explicit-malformed-override-rejected",
            ),
        ],
    )
    async def test_github_repo_url_resolution_and_endpoints(
        self,
        test_client,
        job_repo: str,
        additional_repos: list[dict[str, str]],
        server_repo: str,
        override_url: str,
        expected: str,
    ):
        """GitHub preview/create honor explicit override -> job repo -> server default (skipping additional_repos)."""
        from uuid import uuid4

        from rootcoz.config import get_settings
        from rootcoz.main import _resolve_github_repo_url

        job_id = str(uuid4())
        result_data = {
            **_single_failure_result("test_login_success"),
            "request_params": {
                "tests_repo_url": job_repo,
                "additional_repos": additional_repos,
            },
        }
        await storage.save_result(job_id, "http://jenkins", "completed", result_data)
        headers = await _tracker_user(
            f"gh-resolve-{uuid4().hex[:8]}",
            github_token="ghp_resolve123",  # pragma: allowlist secret  # gitleaks:allow
        )

        with (
            patch(
                "rootcoz.main.create_github_issue",
                new_callable=AsyncMock,
                side_effect=lambda **kw: (
                    (_ for _ in ()).throw(
                        ValueError(f"Cannot parse GitHub repo URL: {kw['repo_url']}")
                    )
                    if not kw["repo_url"].startswith(
                        ("https://github.com/", "https://github.com:443/")
                    )
                    else {
                        "url": f"{kw['repo_url']}/issues/11",
                        "number": 11,
                        "title": kw["title"],
                    }
                ),
            ) as mock_create,
            patch(
                "rootcoz.main.generate_github_issue_content",
                new_callable=AsyncMock,
                return_value={"title": "Draft title", "body": "Draft body"},
            ),
            patch(
                "rootcoz.main.search_github_duplicates",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_dup_search,
            _with_github_issue_config(TESTS_REPO_URL=server_repo),
        ):
            assert (
                _resolve_github_repo_url(get_settings(), result_data, override_url)
                == expected
            )

            preview_body: dict[str, Any] = {"test_name": "test_login_success"}
            create_body: dict[str, Any] = {
                "test_name": "test_login_success",
                "title": "Bug",
                "body": "Details",
            }
            if override_url:
                preview_body["github_repo_url"] = override_url
                create_body["github_repo_url"] = override_url

            preview_resp = test_client.post(
                f"/results/{job_id}/preview-github-issue",
                json=preview_body,
                headers=headers,
            )
            create_resp = test_client.post(
                f"/results/{job_id}/create-github-issue",
                json=create_body,
                headers=headers,
            )

            if expected.startswith(("https://github.com/", "https://github.com:443/")):
                assert preview_resp.status_code == 200, preview_resp.text
                mock_dup_search.assert_awaited_once()
                assert mock_dup_search.call_args.kwargs["repo_url"] == expected
                assert create_resp.status_code == 201, create_resp.text
                mock_create.assert_awaited_once()
                assert mock_create.call_args.kwargs["repo_url"] == expected
            elif override_url:
                assert preview_resp.status_code == 400, preview_resp.text
                assert create_resp.status_code == 400, create_resp.text
                assert "TESTS_REPO_URL" not in create_resp.json()["detail"]
                assert "github_repo_url" in create_resp.json()["detail"]
                mock_dup_search.assert_not_awaited()
            else:
                assert preview_resp.status_code == 200, preview_resp.text
                assert preview_resp.json()["similar_issues"] == []
                mock_dup_search.assert_not_awaited()
                assert create_resp.status_code == 400, create_resp.text
                assert "additional_repos" not in create_resp.json()["detail"]
                mock_create.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "endpoint",
        ["preview-gitlab-issue", "create-gitlab-issue"],
    )
    async def test_gitlab_issue_endpoints_refuse_user_outside_allowed_users(
        self, test_client, endpoint: str
    ):
        """Authenticated reviewers outside ALLOWED_USERS get 403 on GitLab preview/create, with denied audit on create and no GitLab HTTP call."""
        from uuid import uuid4

        job_id = str(uuid4())
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success"),
        )
        caller_token = (
            "$$GLTOKEN_not_allowed$$"  # pragma: allowlist secret  # gitleaks:allow
        )
        headers = await _tracker_user(
            f"unlisted-reviewer-{uuid4().hex[:8]}",
            gitlab_token=caller_token,
            gitlab_token_url="https://gitlab.example.com",
        )

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False

        payload: dict[str, Any] = {"test_name": "test_login_success"}
        if endpoint == "create-gitlab-issue":
            payload.update({"title": "Bug", "body": "Details"})

        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            patch(
                "rootcoz.main.search_gitlab_duplicates",
                new_callable=AsyncMock,
            ) as mock_dup_search,
            _with_gitlab_issue_config(ALLOWED_USERS="only-permitted-user"),
        ):
            response = test_client.post(
                f"/results/{job_id}/{endpoint}",
                json=payload,
                headers=headers,
            )

        assert response.status_code == 403, response.text
        fake_client.post.assert_not_called()
        fake_client.get.assert_not_called()
        mock_dup_search.assert_not_awaited()

        if endpoint == "create-gitlab-issue":
            events = (await storage.list_audit_events(action="issue.create"))["events"]
            matching = [e for e in events if e["target_id"] == job_id]
            assert len(matching) == 1
            assert matching[0]["outcome"] == "denied"
            assert matching[0]["details"].get("tracker") == "gitlab"


class TestTrackerCredentialComesFromTheRow:
    """Issue creation and duplicate search read credentials ONLY from the caller's row.

    Server tokens never serve as fallback, body credentials are ignored, legacy
    non-ATOA service-account secrets fail closed, and report + chat paths agree.
    """

    async def _stored_run(self, job_id: str, **params: str) -> str:
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            {
                **_single_failure_result("test_row"),
                "request_params": {"job_name": job_id, "build_number": 1, **params},
            },
        )
        return job_id

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tracker", "endpoint", "body_field", "body_val", "use_bootstrap_admin"),
        [
            ("GitHub", "create-github-issue", "github_token", "", False),
            (
                "GitHub",
                "create-github-issue",
                "github_token",
                "ghp_body",  # pragma: allowlist secret  # gitleaks:allow
                False,
            ),
            ("GitLab", "create-gitlab-issue", "gitlab_token", "", False),
            (
                "GitLab",
                "create-gitlab-issue",
                "gitlab_token",
                "glpat-body",  # pragma: allowlist secret  # gitleaks:allow
                False,
            ),
            ("GitLab", "create-gitlab-issue", "gitlab_token", "", True),
            ("Jira", "create-jira-bug", "jira_token", "", False),
            ("Jira", "create-jira-bug", "jira_token", "body-tok", False),
        ],
    )
    async def test_create_without_row_token_refuses_even_with_server_or_body_token(
        self,
        test_client,
        tracker: str,
        endpoint: str,
        body_field: str,
        body_val: str,
        use_bootstrap_admin: bool,
    ):
        """Empty account row (or bootstrap admin) refuses (400); never falls back to server or body credentials."""
        from rootcoz.error_messages import tracker_credential_message

        job_id = f"job-empty-{tracker.lower()}-{bool(body_val)}-{use_bootstrap_admin}"
        await self._stored_run(job_id)
        headers = (
            None
            if use_bootstrap_admin
            else await _tracker_user(f"empty-{tracker.lower()}-{bool(body_val)}")
        )
        create_fn = {
            "GitHub": "rootcoz.main.create_github_issue",
            "GitLab": "rootcoz.main.create_gitlab_issue",
            "Jira": "rootcoz.main.create_jira_bug",
        }[tracker]
        ctx = (
            _with_github_issue_config()
            if tracker == "GitHub"
            else (
                _with_gitlab_issue_config()
                if tracker == "GitLab"
                else _enable_feature("jira_enabled")
            )
        )
        with patch(create_fn) as mock_create, ctx:
            response = test_client.post(
                f"/results/{job_id}/{endpoint}",
                json={
                    "test_name": "test_row",
                    "title": "Bug",
                    "body": "Details",
                    body_field: body_val,
                },
                headers=headers,
            )
        assert response.status_code == 400
        assert response.json()["detail"] == tracker_credential_message(
            tracker, has_profile=not use_bootstrap_admin
        )
        mock_create.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tracker", ["github", "gitlab", "jira"])
    async def test_create_uses_row_credential_and_ignores_body_token(
        self, test_client, tracker: str
    ):
        """A body token cannot override the caller's row credential."""
        job_id = f"job-row-{tracker}"
        await self._stored_run(job_id)
        if tracker == "github":
            headers = await _tracker_user("row-gh", github_token="ghp_row")
            with (
                patch(
                    "rootcoz.main.create_github_issue",
                    return_value={
                        "url": "https://github.com/org/repo/issues/1",
                        "number": 1,
                    },
                ) as mock_create,
                _with_github_issue_config(),
            ):
                response = test_client.post(
                    f"/results/{job_id}/create-github-issue",
                    json={
                        "test_name": "test_row",
                        "title": "Bug",
                        "body": "Details",
                        "github_token": "ghp_body",
                    },
                    headers=headers,
                )
            assert response.status_code == 201, response.text
            assert mock_create.call_args[1]["github_token"] == "ghp_row"
        elif tracker == "gitlab":
            row_tok = (
                "glpat-row-caller-token"  # pragma: allowlist secret  # gitleaks:allow
            )
            headers = await _tracker_user(
                "row-gl",
                gitlab_token=row_tok,
                gitlab_token_url="https://gitlab.example.com",
            )
            with (
                patch(
                    "rootcoz.main.create_gitlab_issue",
                    return_value={
                        "url": "https://gitlab.example.com/group/project/-/issues/7",
                        "number": 7,
                        "title": "Bug",
                    },
                ) as mock_create,
                _with_gitlab_issue_config(),
            ):
                response = test_client.post(
                    f"/results/{job_id}/create-gitlab-issue",
                    json={
                        "test_name": "test_row",
                        "title": "Bug",
                        "body": "Details",
                        "gitlab_token": "glpat-body-ignored",  # pragma: allowlist secret  # gitleaks:allow
                    },
                    headers=headers,
                )
            assert response.status_code == 201, response.text
            assert mock_create.call_args[1]["gitlab_token"] == row_tok
        else:
            headers = await _tracker_user("row-jira", jira_token="row-jira-pat")
            with (
                patch(
                    "rootcoz.main.create_jira_bug",
                    return_value={
                        "key": "PROJ-1",
                        "url": "https://jira.example.com/browse/PROJ-1",
                    },
                ) as mock_create,
                _enable_feature("jira_enabled"),
            ):
                response = test_client.post(
                    f"/results/{job_id}/create-jira-bug",
                    json={
                        "test_name": "test_row",
                        "title": "Bug",
                        "body": "Details",
                        "jira_token": "body-tok",
                    },
                    headers=headers,
                )
            assert response.status_code == 201, response.text
            conn = mock_create.call_args[1]["connection"]
            assert conn.mode == "server"
            assert conn.headers["Authorization"] == "Bearer row-jira-pat"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tracker", "has_row_token", "row_read_fails"),
        [
            ("github", True, False),
            ("github", False, False),
            ("github", True, True),
            ("gitlab", True, False),
            ("gitlab", False, False),
            ("gitlab", True, True),
            ("jira", True, False),
            ("jira", False, False),
            ("jira", True, True),
        ],
    )
    async def test_preview_duplicate_search_uses_row_or_skips_cleanly(
        self, test_client, tracker: str, has_row_token: bool, row_read_fails: bool
    ):
        """Preview uses row token (ignoring body/server); empty row or failed read skips duplicates."""
        job_id = f"job-prev-{tracker}-{has_row_token}-{row_read_fails}"
        await self._stored_run(job_id)
        tokens: dict[str, str] = {}
        if has_row_token:
            tokens = {
                "github": {"github_token": "ghp_row"},
                "gitlab": {
                    "gitlab_token": "glpat-row-dup-token",  # pragma: allowlist secret  # gitleaks:allow
                    "gitlab_token_url": "https://gitlab.example.com",
                },
                "jira": {"jira_token": "row-jira-pat"},
            }[tracker]
        headers = await _tracker_user(
            f"prev-{tracker}-{has_row_token}-{row_read_fails}", **tokens
        )
        gen_fn = (
            "rootcoz.main.generate_jira_bug_content"
            if tracker == "jira"
            else "rootcoz.main.generate_github_issue_content"
        )
        dup_fn = {
            "github": "rootcoz.main.search_github_duplicates",
            "gitlab": "rootcoz.main.search_gitlab_duplicates",
            "jira": "rootcoz.main.search_jira_duplicates",
        }[tracker]
        feature = {
            "github": "github_issues_enabled",
            "gitlab": "gitlab_issues_enabled",
            "jira": "jira_enabled",
        }[tracker]
        endpoint = {
            "github": "preview-github-issue",
            "gitlab": "preview-gitlab-issue",
            "jira": "preview-jira-bug",
        }[tracker]
        body_cred = {
            "github": {"github_token": "ghp_body"},
            "gitlab": {
                "gitlab_token": "glpat-body-ignored",  # pragma: allowlist secret  # gitleaks:allow
            },
            "jira": {"jira_token": "body-tok"},
        }[tracker]
        row_patch = (
            patch(
                "rootcoz.main.storage.get_user_gitlab_token_with_url"
                if tracker == "gitlab"
                else "rootcoz.main.storage.get_user_tokens",
                side_effect=RuntimeError("db unavailable"),
            )
            if row_read_fails
            else nullcontext()
        )
        sample_dup = {
            "github": [{"url": "https://github.com/org/repo/issues/1", "title": "dup"}],
            "gitlab": [
                {
                    "number": 3,
                    "url": "https://gitlab.example.com/group/project/-/issues/3",
                    "title": "dup",
                    "status": "opened",
                }
            ],
            "jira": [
                {
                    "key": "PROJ-1",
                    "url": "https://jira.example.com/browse/PROJ-1",
                    "title": "dup",
                }
            ],
        }[tracker]
        with (
            patch(gen_fn, return_value={"title": "T", "body": "B"}),
            patch(dup_fn, return_value=sample_dup) as mock_dup,
            row_patch,
            _enable_feature(feature),
        ):
            response = test_client.post(
                f"/results/{job_id}/{endpoint}",
                json={"test_name": "test_row", **body_cred},
                headers=headers,
            )
        assert response.status_code == 200, response.text
        if has_row_token and not row_read_fails:
            mock_dup.assert_called_once()
            assert len(response.json()["similar_issues"]) == 1
            if tracker == "github":
                assert mock_dup.call_args[1]["github_token"] == "ghp_row"
            elif tracker == "gitlab":
                expected_tok = (
                    "glpat-row-dup-token"  # pragma: allowlist secret  # gitleaks:allow
                )
                assert mock_dup.call_args[1]["gitlab_token"] == expected_tok
            else:
                assert (
                    mock_dup.call_args[1]["settings"].jira_pat.get_secret_value()
                    == "row-jira-pat"
                )
        else:
            mock_dup.assert_not_called()
            assert response.json()["similar_issues"] == []

    @staticmethod
    def _start_asgi_post(
        path: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        multi_chunk: bool = False,
    ) -> tuple[asyncio.Task[None], Any, dict[str, Any]]:
        """Drive the real ``main.app`` ASGI stack with queue-controlled disconnect."""
        from rootcoz import main

        raw_body = json.dumps(payload).encode("utf-8")
        parts = (
            [raw_body[: len(raw_body) // 2], raw_body[len(raw_body) // 2 :]]
            if multi_chunk
            else [raw_body]
        )
        receive_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        for idx, chunk in enumerate(parts):
            receive_queue.put_nowait(
                {
                    "type": "http.request",
                    "body": chunk,
                    "more_body": idx < len(parts) - 1,
                }
            )

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw_body)).encode("ascii")),
                *(
                    (k.lower().encode("ascii"), v.encode("ascii"))
                    for k, v in headers.items()
                ),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        captured: dict[str, Any] = {"status": None, "body": bytearray()}

        async def _send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
            elif message["type"] == "http.response.body":
                captured["body"].extend(message.get("body", b""))

        def _disconnect() -> None:
            receive_queue.put_nowait({"type": "http.disconnect"})

        task = asyncio.create_task(main.app(scope, receive_queue.get, _send))
        return task, _disconnect, captured

    @staticmethod
    def _bind_preview_sidecar(
        monkeypatch: pytest.MonkeyPatch,
        handler: Any,
    ) -> tuple[Any, list[httpx.Request]]:
        """Wire preview AI generation through real ``_run_session_prompt`` + mock sidecar."""
        import pi_sidecar_client

        from rootcoz import ai_client, bug_creation

        requests: list[httpx.Request] = []

        async def _record_and_handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return await handler(request)

        client = pi_sidecar_client.SidecarClient(base_url="http://sidecar.invalid")
        client._client = httpx.AsyncClient(
            base_url="http://sidecar.invalid",
            transport=httpx.MockTransport(_record_and_handle),
        )

        async def _call_via_run_session_prompt(
            prompt: str,
            *,
            ai_provider: str = "",
            ai_model: str = "",
            **_kwargs: Any,
        ) -> ai_client.AIResult:
            provider = ai_provider or "claude"
            model = ai_model or "test-model"
            return await ai_client._run_session_prompt(
                prompt,
                ai_provider=provider,
                ai_model=model,
                create=lambda c: c.create_session(
                    provider=provider,
                    model=model,
                    system_prompt="test",
                ),
                once=True,
            )

        monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
        monkeypatch.setattr(bug_creation, "call_ai_once", _call_via_run_session_prompt)
        return client, requests

    @staticmethod
    async def _cleanup_preview_test(
        client: Any,
        release_event: asyncio.Event,
        app_task: asyncio.Task[None] | None,
        pending_before: set[asyncio.Task[None]],
    ) -> None:
        from rootcoz import ai_client

        release_event.set()
        if app_task is not None and not app_task.done():
            app_task.cancel()
            await asyncio.gather(app_task, return_exceptions=True)
        pending_reapers = ai_client._PENDING_CANCELLED_CLEANUPS - pending_before
        if pending_reapers:
            await asyncio.gather(*pending_reapers, return_exceptions=True)
        await client.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tracker", ["github", "jira"])
    async def test_preview_mid_prompt_disconnect_through_full_asgi_stack(
        self,
        test_client,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tracker: str,
    ):
        """Real ASGI disconnect mid-prompt cancels AI, aborts+deletes session, skips duplicates, returns 499."""
        from rootcoz import ai_client

        job_id = f"job-prev-disconnect-{tracker}"
        await self._stored_run(job_id)
        tokens = (
            {"github_token": "ghp_row"}
            if tracker == "github"
            else {"jira_token": "row-jira-pat"}
        )
        headers = await _tracker_user(f"prev-disconnect-{tracker}", **tokens)
        dup_fn = (
            "rootcoz.main.search_github_duplicates"
            if tracker == "github"
            else "rootcoz.main.search_jira_duplicates"
        )
        feature = "github_issues_enabled" if tracker == "github" else "jira_enabled"
        endpoint = "preview-github-issue" if tracker == "github" else "preview-jira-bug"

        session_id = f"s-disconnect-prompt-{tracker}"
        prompt_started = asyncio.Event()
        prompt_release = asyncio.Event()

        async def _sidecar_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/sessions":
                return httpx.Response(200, json={"session_id": session_id})
            if (
                request.method == "POST"
                and request.url.path == f"/sessions/{session_id}/prompt"
            ):
                prompt_started.set()
                await prompt_release.wait()
                return httpx.Response(200, json={"text": "Title\n\nBody"})
            return httpx.Response(204)

        client, requests = self._bind_preview_sidecar(monkeypatch, _sidecar_handler)
        pending_before = set(ai_client._PENDING_CANCELLED_CLEANUPS)
        app_task: asyncio.Task[None] | None = None
        try:
            with (
                patch(dup_fn) as mock_dup,
                _enable_feature(feature),
                capture_main_logs(
                    caplog,
                    logging.ERROR,
                    logger=(
                        "rootcoz.main",
                        "rootcoz.ai_client",
                        "rootcoz.bug_creation",
                    ),
                ),
            ):
                app_task, send_disconnect, captured = self._start_asgi_post(
                    f"/results/{job_id}/{endpoint}",
                    {"test_name": "test_row"},
                    headers,
                    multi_chunk=True,
                )
                await asyncio.wait_for(prompt_started.wait(), timeout=2.0)
                send_disconnect()
                await asyncio.wait_for(app_task, timeout=2.0)
        finally:
            await self._cleanup_preview_test(
                client, prompt_release, app_task, pending_before
            )

        assert captured["status"] == 499, captured["body"].decode("utf-8", "replace")
        assert [(r.method, r.url.path) for r in requests] == [
            ("POST", "/sessions"),
            ("POST", f"/sessions/{session_id}/prompt"),
            ("POST", f"/sessions/{session_id}/abort"),
            ("DELETE", f"/sessions/{session_id}"),
        ]
        mock_dup.assert_not_called()
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_preview_mid_create_disconnect_through_full_asgi_stack(
        self,
        test_client,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """Real ASGI disconnect during POST /sessions returns 499 immediately and reaps session in background."""
        from rootcoz import ai_client

        job_id = "job-prev-disconnect-mid-create"
        await self._stored_run(job_id)
        headers = await _tracker_user("prev-disconnect-create", github_token="ghp_row")

        session_id = "s-disconnect-mid-create"
        create_started = asyncio.Event()
        allow_create_finish = asyncio.Event()

        async def _sidecar_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/sessions":
                create_started.set()
                await allow_create_finish.wait()
                return httpx.Response(200, json={"session_id": session_id})
            return httpx.Response(204)

        client, requests = self._bind_preview_sidecar(monkeypatch, _sidecar_handler)
        pending_before = set(ai_client._PENDING_CANCELLED_CLEANUPS)
        app_task: asyncio.Task[None] | None = None
        try:
            with (
                patch("rootcoz.main.search_github_duplicates") as mock_dup,
                _enable_feature("github_issues_enabled"),
                capture_main_logs(
                    caplog,
                    logging.ERROR,
                    logger=(
                        "rootcoz.main",
                        "rootcoz.ai_client",
                        "rootcoz.bug_creation",
                    ),
                ),
            ):
                app_task, send_disconnect, captured = self._start_asgi_post(
                    f"/results/{job_id}/preview-github-issue",
                    {"test_name": "test_row"},
                    headers,
                    multi_chunk=False,
                )
                await asyncio.wait_for(create_started.wait(), timeout=2.0)
                send_disconnect()
                # Must return 499 immediately while POST /sessions is still blocked.
                await asyncio.wait_for(app_task, timeout=1.0)
                assert captured["status"] == 499, captured["body"].decode(
                    "utf-8", "replace"
                )
                assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
                assert [(r.method, r.url.path) for r in requests] == [
                    ("POST", "/sessions")
                ]

                reapers = ai_client._PENDING_CANCELLED_CLEANUPS - pending_before
                assert len(reapers) == 1
                allow_create_finish.set()
                await asyncio.wait_for(asyncio.gather(*reapers), timeout=2.0)
        finally:
            await self._cleanup_preview_test(
                client, allow_create_finish, app_task, pending_before
            )

        assert not any(r.url.path.endswith("/prompt") for r in requests)
        assert [(r.method, r.url.path) for r in requests] == [
            ("POST", "/sessions"),
            ("POST", f"/sessions/{session_id}/abort"),
            ("DELETE", f"/sessions/{session_id}"),
        ]
        mock_dup.assert_not_called()
        assert ai_client._PENDING_CANCELLED_CLEANUPS == set()
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "extra_tokens"),
        [
            ("create-jira-bug", {}),
            ("create-jira-bug", {"jira_token": "user_jira_pat"}),
            ("preview-jira-bug", {}),
        ],
    )
    async def test_legacy_non_atoa_sa_token_is_refused(
        self, test_client, endpoint: str, extra_tokens: dict[str, str]
    ):
        """Legacy non-ATOA SA secret fails closed (400) on create and preview, even with regular token."""
        job_id = f"job-legacy-sa-{endpoint}-{bool(extra_tokens)}"
        await self._stored_run(job_id)
        headers = await _tracker_user(
            f"legacy-sa-{endpoint}-{bool(extra_tokens)}",
            jira_sa_token="legacy-secret-token",  # pragma: allowlist secret
            **extra_tokens,
        )
        payload: dict[str, str] = {"test_name": "test_row"}
        if endpoint == "create-jira-bug":
            payload.update({"title": "Bug", "body": "Details"})
        with (
            patch("rootcoz.main.create_jira_bug") as mock_create,
            _enable_feature("jira_enabled"),
        ):
            response = test_client.post(
                f"/results/{job_id}/{endpoint}", json=payload, headers=headers
            )
        assert response.status_code == 400
        assert "not a recognized" in response.json()["detail"]
        mock_create.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mode", "connection_mode", "row_token"),
        [
            ("oauth", "sa", "ATOA-row-client-secret"),
            ("atst", "atst", "ATST-row-scoped-token"),
        ],
    )
    async def test_row_jira_sa_token_drives_create_jira_bug(
        self, test_client, mode: str, connection_mode: str, row_token: str
    ):
        """A row ATOA/ATST credential files the bug without personal basic auth."""
        from rootcoz.main import app, get_settings

        await self._stored_run(f"job-row-sa-{mode}")
        headers = await _tracker_user(f"row-sa-{mode}", jira_sa_token=row_token)
        sa_settings = _build_wait_settings(
            jira_auth_mode=mode,
            atlassian_oauth_client_id="test-client-id",
            atlassian_oauth_cloud_id="2b9e35e3-6bd3-4cec-b838-f4249ee02432",
            jira_site_url="https://myorg.atlassian.net",
            jira_project_key="PROJ",
        )
        app.dependency_overrides[get_settings] = lambda: sa_settings
        try:
            with patch(
                "rootcoz.main.create_jira_bug",
                return_value={
                    "key": "PROJ-1",
                    "url": "https://myorg.atlassian.net/browse/PROJ-1",
                },
            ) as mock_create:
                response = test_client.post(
                    f"/results/job-row-sa-{mode}/create-jira-bug",
                    json={"test_name": "test_row", "title": "Bug", "body": "Details"},
                    headers=headers,
                )
        finally:
            app.dependency_overrides.pop(get_settings, None)
        assert response.status_code == 201, response.text
        conn = mock_create.call_args[1]["connection"]
        assert conn.mode == connection_mode
        if connection_mode == "sa":
            assert conn.sa_client_secret == row_token
        else:
            assert conn.headers["Authorization"] == f"Bearer {row_token}"
        assert conn.auth is None

    def test_issue_request_models_have_no_credential_fields(self):
        """Request bodies carry choices only; legacy credential keys are ignored."""
        from rootcoz.models import CreateIssueRequest, PreviewIssueRequest

        credentials = {"github_token", "jira_token", "jira_email", "jira_sa_token"}
        for model in (CreateIssueRequest, PreviewIssueRequest):
            assert not credentials & set(model.model_fields)
        body = CreateIssueRequest(
            test_name="test_row",
            title="Bug",
            body="Details",
            github_token="ghp_body",
            jira_token="body-tok",
            jira_email="body@example.com",
            jira_sa_token="ATOA-body",
            jira_project_key="PROJ",
        )
        assert not credentials & set(body.model_dump())
        assert body.jira_project_key == "PROJ"

    @pytest.mark.asyncio
    async def test_report_and_chat_agree_for_registered_user_and_bootstrap_admin(
        self, test_client
    ):
        """Report and chat file with the same row token and produce identical refusals."""
        job_id = await self._stored_run(
            "job-agree", tests_repo_url="https://github.com/org/repo"
        )
        # Bootstrap admin gets identical profileless refusal on both paths
        with _with_github_issue_config():
            adm_report = test_client.post(
                f"/results/{job_id}/create-github-issue",
                json={"test_name": "test_row", "title": "Bug", "body": "Details"},
            )
            adm_chat = test_client.post(
                "/api/chat-issue",
                json={"target": "github", "title": "Bug", "body": "Details"},
            )
        assert adm_report.status_code == 400
        assert adm_chat.status_code == 400
        assert adm_report.json()["detail"] == adm_chat.json()["detail"]
        assert "no profile to store one" in adm_report.json()["detail"]

        # Registered account files with same token on both paths, then refuses alike when cleared
        headers = await _tracker_user("agree-user", github_token="ghp_agree")
        filed: list[str] = []
        with (
            patch(
                "rootcoz.main.create_github_issue",
                return_value={
                    "url": "https://github.com/org/repo/issues/5",
                    "number": 5,
                },
            ) as mock_create,
            _with_github_issue_config(),
        ):
            r1 = test_client.post(
                f"/results/{job_id}/create-github-issue",
                json={"test_name": "test_row", "title": "T", "body": "B"},
                headers=headers,
            )
            assert r1.status_code == 201
            filed.append(mock_create.call_args[1]["github_token"])

            prop = test_client.post(
                "/api/chat-issue/propose",
                json={
                    "title": "T",
                    "body": "B",
                    "target": "github",
                    "job_id": job_id,
                    "conversation": job_id,
                },
                headers=headers,
            )
            assert prop.status_code == 201
            draft = prop.json()
            await storage.add_chat_message(
                job_id,
                role="user",
                content=f"Yes, file it: {draft['confirmation_code']}",
                username="agree-user",
            )
            r2 = test_client.post(
                "/api/chat-issue",
                json={
                    "confirmation_id": draft["confirmation_id"],
                    "confirmation_code": draft["confirmation_code"],
                    "title": draft["title"],
                    "body": draft["body"],
                    "target": "github",
                    "job_id": job_id,
                },
                headers=headers,
            )
            assert r2.status_code == 201
            filed.append(mock_create.call_args[1]["github_token"])
        assert filed == ["ghp_agree", "ghp_agree"]

        await storage.save_user_tokens("agree-user", github_token="")
        with _with_github_issue_config():
            ref_r = test_client.post(
                f"/results/{job_id}/create-github-issue",
                json={"test_name": "test_row", "title": "T", "body": "B"},
                headers=headers,
            )
            ref_c = test_client.post(
                "/api/chat-issue",
                json={"title": "T", "body": "B", "target": "github", "job_id": job_id},
                headers=headers,
            )
        assert ref_r.status_code == 400
        assert ref_c.status_code == 400
        assert ref_r.json()["detail"] == ref_c.json()["detail"]


class TestJiraMethodConfiguredUsesEffectiveSettings:
    """The method-configured gate runs against EFFECTIVE (user + server) settings."""

    @staticmethod
    def _pat_settings_without_server_secret() -> Settings:
        return _build_wait_settings(
            jira_auth_mode="pat",
            jira_server_url="https://jira-server.example.com",
            jira_project_key="PROJ",
        )

    @pytest.mark.asyncio
    async def test_create_and_preview_proceed_with_user_pat_without_server_secret(
        self, test_client
    ):
        from rootcoz.main import app, get_settings

        await storage.save_result(
            "job-jira-eff", "http://j", "completed", _single_failure_result("test_eff")
        )
        app.dependency_overrides[get_settings] = (
            self._pat_settings_without_server_secret
        )
        headers = await _tracker_user("eff-user", jira_token="user_jira_pat")
        try:
            with (
                patch(
                    "rootcoz.main.create_jira_bug",
                    return_value={
                        "key": "PROJ-9",
                        "url": "https://jira-server.example.com/browse/PROJ-9",
                    },
                ) as mock_create,
                patch(
                    "rootcoz.main.generate_jira_bug_content",
                    return_value={"title": "Bug", "body": "Body"},
                ),
                patch(
                    "rootcoz.main.search_jira_duplicates",
                    return_value=[
                        {
                            "key": "PROJ-1",
                            "url": "https://jira-server.example.com/browse/PROJ-1",
                            "title": "dup",
                        }
                    ],
                ) as mock_dup,
            ):
                create_resp = test_client.post(
                    "/results/job-jira-eff/create-jira-bug",
                    json={"test_name": "test_eff", "title": "Bug", "body": "Details"},
                    headers=headers,
                )
                prev_resp = test_client.post(
                    "/results/job-jira-eff/preview-jira-bug",
                    json={"test_name": "test_eff"},
                    headers=headers,
                )
        finally:
            app.dependency_overrides.pop(get_settings, None)
        assert create_resp.status_code == 201
        conn = mock_create.call_args[1]["connection"]
        assert conn.mode == "server"
        assert conn.headers["Authorization"] == "Bearer user_jira_pat"
        assert prev_resp.status_code == 200
        mock_dup.assert_called_once()
        assert (
            mock_dup.call_args[1]["settings"].jira_pat.get_secret_value()
            == "user_jira_pat"
        )
        assert prev_resp.json()["similar_issues"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case", "endpoint", "settings_fn", "user_tokens", "expected", "forbidden"),
        [
            (
                "preview_no_cred",
                "preview-jira-bug",
                "pat_only",
                {},
                "Profile Settings",
                ["jira_pat", "auth method"],
            ),
            (
                "create_no_cred",
                "create-jira-bug",
                "pat_only",
                {},
                "Profile Settings",
                [],
            ),
            (
                "preview_unconfigured",
                "preview-jira-bug",
                "unconfigured",
                {},
                unavailable_sentence("jira", "server_unconfigured"),
                ["Profile Settings"],
            ),
            (
                "preview_mismatched_cred",
                "preview-jira-bug",
                "pat_only",
                {"jira_token": "user_token", "jira_email": "me@example.com"},
                unavailable_sentence("jira", "unusable_credential"),
                ["Server Settings", "auth method"],
            ),
        ],
    )
    async def test_unusable_or_missing_jira_settings_return_actionable_400(
        self,
        test_client,
        case: str,
        endpoint: str,
        settings_fn: str,
        user_tokens: dict[str, str],
        expected: str,
        forbidden: list[str],
    ):
        from rootcoz.main import app, get_settings

        job_id = f"job-jira-eff-{case}"
        await storage.save_result(
            job_id, "http://j", "completed", _single_failure_result("test_eff")
        )
        headers = (
            await _tracker_user(f"eff-{case}", **user_tokens) if user_tokens else None
        )
        provider = (
            self._pat_settings_without_server_secret
            if settings_fn == "pat_only"
            else _unconfigured_jira_settings
        )
        payload: dict[str, str] = {"test_name": "test_eff"}
        if endpoint == "create-jira-bug":
            payload.update({"title": "Bug", "body": "Details"})
        app.dependency_overrides[get_settings] = provider
        try:
            with patch("rootcoz.main.create_jira_bug") as mock_create:
                response = test_client.post(
                    f"/results/{job_id}/{endpoint}", json=payload, headers=headers
                )
        finally:
            app.dependency_overrides.pop(get_settings, None)
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert expected in detail
        for bad in forbidden:
            assert bad not in detail
        mock_create.assert_not_called()


class TestOverrideClassification:
    """Tests for PUT /results/{job_id}/override-classification."""

    @pytest.mark.asyncio
    async def test_override_persists_and_infrastructure_clears_fix_fields(
        self, test_client
    ):
        """Override persists on GET; INFRASTRUCTURE clears code_fix and product_bug_report."""
        await storage.save_result(
            "job-override-1",
            "http://jenkins",
            "completed",
            _single_failure_result(
                "test_deploy_check",
                "PRODUCT BUG",
                extra_analysis={
                    "code_fix": {"file": "deploy.py", "line": "42", "change": "fix"},
                    "product_bug_report": {
                        "title": "stale",
                        "severity": "high",
                        "component": "deploy",
                        "description": "leftover",
                        "evidence": "none",
                    },
                },
            ),
        )
        r1 = test_client.put(
            "/results/job-override-1/override-classification",
            json={"test_name": "test_deploy_check", "classification": "CODE ISSUE"},
        )
        assert r1.status_code == 200
        assert r1.json() == {"status": "ok", "classification": "CODE ISSUE"}
        get_resp = test_client.get("/results/job-override-1")
        assert (
            get_resp.json()["result"]["failures"][0]["analysis"]["classification"]
            == "CODE ISSUE"
        )

        r2 = test_client.put(
            "/results/job-override-1/override-classification",
            json={
                "test_name": "test_deploy_check",
                "classification": "INFRASTRUCTURE",
            },
        )
        assert r2.status_code == 200
        stored = await storage.get_result("job-override-1")
        analysis = stored["result"]["failures"][0]["analysis"]
        assert analysis["classification"] == "INFRASTRUCTURE"
        assert "code_fix" not in analysis
        assert "product_bug_report" not in analysis

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("job_id", "test_name", "classification", "expected_status"),
        [
            ("nonexistent-job", "test_foo", "PRODUCT BUG", 404),
            ("job-override-err", "nonexistent_test", "CODE ISSUE", 400),
            ("job-override-err", "test_foo", "UNKNOWN", 422),
        ],
    )
    async def test_override_validation_errors(
        self,
        test_client,
        job_id: str,
        test_name: str,
        classification: str,
        expected_status: int,
    ):
        await storage.save_result(
            "job-override-err",
            "http://jenkins",
            "completed",
            _single_failure_result("test_foo"),
        )
        response = test_client.put(
            f"/results/{job_id}/override-classification",
            json={"test_name": test_name, "classification": classification},
        )
        assert response.status_code == expected_status


class TestBugCreationIntegration:
    """Integration test for the full preview -> create -> comment flow."""

    @pytest.mark.asyncio
    async def test_full_flow_github(self, test_client):
        await storage.save_result(
            "job-integ-gh",
            "http://jenkins",
            "completed",
            _single_failure_result("test_login_success", error_signature="sig789"),
        )
        with (
            patch(
                "rootcoz.main.generate_github_issue_content",
                return_value={"title": "Bug title", "body": "Bug body"},
            ),
            patch("rootcoz.main.search_github_duplicates", return_value=[]),
            patch(
                "rootcoz.main.create_github_issue",
                return_value={
                    "url": "https://github.com/org/repo/issues/1",
                    "number": 1,
                },
            ),
            _enable_feature("github_issues_enabled"),
        ):
            assert (
                test_client.post(
                    "/results/job-integ-gh/preview-github-issue",
                    json={"test_name": "test_login_success"},
                ).status_code
                == 200
            )
            headers = await _tracker_user("integ-gh", github_token="ghp_user_token")
            with _with_github_issue_config():
                create_resp = test_client.post(
                    "/results/job-integ-gh/create-github-issue",
                    json={
                        "test_name": "test_login_success",
                        "title": "Bug title",
                        "body": "Bug body",
                    },
                    headers=headers,
                )
            assert create_resp.status_code == 201
            assert create_resp.json()["comment_id"] > 0
            comments = test_client.get("/results/job-integ-gh/comments").json()[
                "comments"
            ]
            assert any("github.com" in c["comment"] for c in comments)


class TestCreateGithubIssueApiErrors:
    """create-github-issue upstream error mapping, auditing, and log safety."""

    @staticmethod
    def _raise_status(status: int, *, json: dict | None = None):
        request = httpx.Request("POST", "https://api.github.com/repos/o/r/issues")
        return httpx.HTTPStatusError(
            f"GitHub returned {status}",
            request=request,
            response=httpx.Response(status, json=json, request=request),
        )

    async def _post_with_github_failure(self, test_client, job_id: str, exc: Exception):
        await storage.save_result(
            job_id, "http://jenkins", "completed", _single_failure_result("test_foo")
        )
        with (
            patch("rootcoz.main.create_github_issue", side_effect=exc),
            _with_github_issue_config(),
        ):
            headers = await _tracker_user(
                f"gh-api-err-{job_id}", github_token=_REPORT_GITHUB_TOKEN
            )
            return test_client.post(
                f"/results/{job_id}/create-github-issue",
                json={"test_name": "test_foo", "title": "Bug", "body": _REPORT_BODY},
                headers=headers,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("upstream", "body_json", "expected_status", "detail_substrings", "forbidden"),
        [
            (
                503,
                {"message": "Server Error"},
                502,
                [
                    (
                        "GitHub is unavailable right now, so your bug report was not filed. "
                        "Try again in a few minutes."
                    )
                ],
                ["503"],
            ),
            (
                404,
                {"message": "Not Found"},
                403,
                ["TESTS_REPO_URL", "cannot see the repository"],
                ["unavailable", "404"],
            ),
            (
                401,
                None,
                403,
                [
                    (
                        "GitHub token is invalid or expired. "
                        "Generate a new token in Profile Settings."
                    )
                ],
                [],
            ),
            (
                403,
                {"message": "Resource not accessible by personal access token"},
                403,
                ["scope"],
                ["unavailable"],
            ),
            (
                429,
                None,
                429,
                ["GitHub API rate limit reached. Try again later."],
                [],
            ),
            (
                422,
                {"message": "Validation Failed"},
                502,
                ["GitHub API error: 422"],
                [],
            ),
        ],
    )
    async def test_github_http_status_mapping(
        self,
        test_client,
        caplog,
        upstream: int,
        body_json: dict | None,
        expected_status: int,
        detail_substrings: list[str],
        forbidden: list[str],
    ):
        exc = self._raise_status(upstream, json=body_json)
        with capture_main_logs(caplog):
            response = await self._post_with_github_failure(
                test_client, f"job-gh-{upstream}", exc
            )
        assert response.status_code == expected_status
        detail = response.json()["detail"]
        for expected in detail_substrings:
            assert expected.lower() in detail.lower()
        for bad in forbidden:
            assert bad.lower() not in detail.lower()
        assert _REPORT_GITHUB_TOKEN not in caplog.text
        assert _REPORT_BODY not in caplog.text
        if upstream != 422:
            assert f"status={upstream}" in caplog.text
        if upstream == 503:
            events = (await storage.list_audit_events(action="issue.create"))["events"]
            assert len(events) == 1
            assert events[0]["outcome"] == "failure"
            assert events[0]["details"] == {
                "reason": "upstream_failure",
                "tracker": "github",
                "upstream_status": 503,
            }
            assert _REPORT_BODY not in json.dumps(events[0])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_slug",
        [
            # >512 chars (6 * 90 + 5 slashes = 545 chars, each segment <= 100)
            "/".join(["a" * 90] * 6),
            # >21 segments (22 segments exceeds GitLab's 20-level subgroup cap)
            "/".join(["g"] * 22),
            # bare .git segment (including uppercase and double .git)
            "group/.git",
            "group/.GIT",
            "group/.git.git",
            "group/repo.git.git",
            "group/.git/project",
            ".git/project",
        ],
    )
    async def test_gitlab_repo_slug_bounds_and_refused_audit_details(
        self, bad_slug: str
    ):
        """Overlong (>512 chars), >21-segment, and bare `.git` slugs are rejected and never enter audit details."""
        from rootcoz.main import _refused_issue_details
        from rootcoz.models import ChatIssueProposeRequest, _validate_gitlab_repo_slug

        with pytest.raises(ValueError, match="GitLab project path"):
            _validate_gitlab_repo_slug(bad_slug)

        body = ChatIssueProposeRequest(
            target="gitlab", title="t", body="b", repo=bad_slug
        )
        assert _refused_issue_details(body, "gitlab", "propose")["repo"] == ""

        # Boundary checks: exactly 21 segments and exactly 512 chars remain valid.
        max_segments = "/".join(["g"] * 21)
        assert _validate_gitlab_repo_slug(max_segments) == max_segments
        max_len_slug = "/".join(["a" * 80] * 6) + "/" + "b" * 26
        assert len(max_len_slug) == 512
        assert _validate_gitlab_repo_slug(max_len_slug) == max_len_slug

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("job_repo", "override_url", "expected_slug"),
        [
            ("", "https://github.com/custom-org/custom-repo", "custom-org/custom-repo"),
            ("https://github.com/job-org/job-repo", "", "job-org/job-repo"),
        ],
    )
    async def test_github_404_names_explicit_or_job_repo_not_tests_repo_url(
        self, test_client, job_repo: str, override_url: str, expected_slug: str
    ):
        """GitHub 404 for an explicit github_repo_url or job repo names that repo slug, not TESTS_REPO_URL."""
        from uuid import uuid4

        job_id = f"job-gh-404-{uuid4().hex[:8]}"
        result_data = _single_failure_result("test_foo")
        if job_repo:
            result_data["request_params"] = {"tests_repo_url": job_repo}
        await storage.save_result(job_id, "http://jenkins", "completed", result_data)

        exc = self._raise_status(404, json={"message": "Not Found"})
        payload: dict[str, Any] = {
            "test_name": "test_foo",
            "title": "Bug",
            "body": _REPORT_BODY,
        }
        if override_url:
            payload["github_repo_url"] = override_url

        with (
            patch("rootcoz.main.create_github_issue", side_effect=exc),
            _with_github_issue_config(
                TESTS_REPO_URL="https://github.com/server/default"
            ),
        ):
            headers = await _tracker_user(
                f"gh-404-named-{uuid4().hex[:8]}", github_token=_REPORT_GITHUB_TOKEN
            )
            response = test_client.post(
                f"/results/{job_id}/create-github-issue",
                json=payload,
                headers=headers,
            )

        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert expected_slug in detail
        assert "TESTS_REPO_URL" not in detail

    @pytest.mark.asyncio
    async def test_github_message_cannot_forge_a_log_line(self, test_client, caplog):
        """A tracker message is data, never a second log line."""
        exc = self._raise_status(
            503, json={"message": "Server Error\nERROR forged line by GitHub"}
        )
        with capture_main_logs(caplog):
            response = await self._post_with_github_failure(
                test_client, "job-gh-forge", exc
            )
        assert response.status_code == 502
        refused = [
            r.getMessage()
            for r in caplog.records
            if r.name == "rootcoz.main" and "GitHub refused" in r.getMessage()
        ]
        assert len(refused) == 1
        assert "forged line by GitHub" in refused[0]
        assert "\n" not in refused[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exc", "expected_substrings", "expected_log"),
        [
            (
                httpx.ReadTimeout(
                    "GitHub did not respond",
                    request=httpx.Request("POST", "https://api.github.com"),
                ),
                [
                    "the request may have been sent",
                    "may already be filed",
                    "could create a duplicate",
                    "bug report",
                ],
                "GitHub timed out during the issue creation",
            ),
            (
                httpx.ConnectError(
                    "Connection refused",
                    request=httpx.Request("POST", "https://api.github.com"),
                ),
                ["GitHub API unreachable"],
                "",
            ),
        ],
    )
    async def test_github_transport_errors_return_502(
        self,
        test_client,
        caplog,
        exc: Exception,
        expected_substrings: list[str],
        expected_log: str,
    ):
        with capture_main_logs(caplog):
            response = await self._post_with_github_failure(
                test_client, f"job-gh-{type(exc).__name__}", exc
            )
        assert response.status_code == 502
        detail = response.json()["detail"]
        for expected in expected_substrings:
            assert expected in detail
        if expected_log:
            assert expected_log in caplog.text
        assert _REPORT_GITHUB_TOKEN not in caplog.text
        assert _REPORT_BODY not in caplog.text


class TestCreateJiraBugApiErrors:
    """create-jira-bug upstream error mapping and log safety."""

    async def _post_with_jira_failure(self, test_client, job_id: str, exc: Exception):
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            _single_failure_result("test_foo", "PRODUCT BUG"),
        )
        with (
            patch("rootcoz.main.create_jira_bug", side_effect=exc),
            _enable_feature("jira_enabled"),
        ):
            headers = await _tracker_user(
                f"jira-err-{job_id}", jira_token="secret_jira_token"
            )
            return test_client.post(
                f"/results/{job_id}/create-jira-bug",
                json={"test_name": "test_foo", "title": "Bug", "body": _REPORT_BODY},
                headers=headers,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("upstream", "body_json", "expected_status", "expected_detail", "log_snippet"),
        [
            (
                503,
                {"errorMessages": ["Jira is down for maintenance"]},
                502,
                (
                    "Jira is unavailable right now, so the bug was not filed. "
                    "Try again in a few minutes."
                ),
                "Jira is down for maintenance",
            ),
            (400, None, 502, "Jira API error: 400", ""),
            (
                404,
                {"errorMessages": ["Project 'MISSING' does not exist"]},
                403,
                (
                    "Jira token cannot access that Jira project. Check the project "
                    "key and update your token in settings so it can see the project."
                ),
                "Project 'MISSING' does not exist",
            ),
            (
                401,
                None,
                401,
                "Jira token is invalid or expired. Update your token in settings.",
                "",
            ),
            (
                403,
                None,
                401,
                "Jira token is invalid or expired. Update your token in settings.",
                "",
            ),
        ],
    )
    async def test_jira_http_status_mapping(
        self,
        test_client,
        caplog,
        upstream: int,
        body_json: dict | None,
        expected_status: int,
        expected_detail: str,
        log_snippet: str,
    ):
        req = httpx.Request("POST", "https://jira.example.com/rest/api/2/issue")
        exc = httpx.HTTPStatusError(
            f"HTTP {upstream}",
            request=req,
            response=httpx.Response(upstream, json=body_json, request=req),
        )
        with capture_main_logs(caplog):
            response = await self._post_with_jira_failure(
                test_client, f"job-jira-{upstream}", exc
            )
        assert response.status_code == expected_status
        assert response.json()["detail"] == expected_detail
        assert "secret_jira_token" not in response.json()["detail"]
        assert "secret_jira_token" not in caplog.text
        assert _REPORT_BODY not in caplog.text
        if upstream != 400:
            assert f"status={upstream}" in caplog.text
        if log_snippet:
            assert log_snippet in caplog.text

    @pytest.mark.asyncio
    async def test_jira_api_request_error_returns_502(self, test_client):
        exc = httpx.ConnectError(
            "Connection refused",
            request=httpx.Request("POST", "https://jira.example.com"),
        )
        response = await self._post_with_jira_failure(
            test_client, "job-jira-net-err", exc
        )
        assert response.status_code == 502
        assert "Jira API unreachable" in response.json()["detail"]


class TestGitLabChatIssueSlugs:
    """GitLab repo slug normalization (`.git` suffix) in chat-issue propose/create."""

    @pytest.mark.parametrize(
        ("raw_slug", "expected"),
        [
            ("team/sub/repo.git", "team/sub/repo"),
            ("team/sub/repo.GIT", "team/sub/repo"),
            ("  team/repo.git  ", "team/repo"),
            ("group/a.git", "group/a"),
        ],
    )
    def test_gitlab_repo_slug_strips_trailing_dot_git(
        self, raw_slug: str, expected: str
    ):
        """A single trailing `.git` suffix (any case) is stripped to match parse_gitlab_repo_url."""
        from rootcoz.models import _validate_gitlab_repo_slug

        assert _validate_gitlab_repo_slug(raw_slug) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tests_repo_url",
        [
            "https://gitlab.example.com/team/repo.git",
            "https://gitlab.example.com/team/repo",
        ],
    )
    async def test_gitlab_chat_issue_accepts_dot_git_repo_slug(
        self, test_client, tests_repo_url: str
    ):
        """Job chat propose+create with `repo='team/repo.git'` matches a job's GitLab repo with or without `.git`."""
        from uuid import uuid4

        job_id = f"job-gl-dotgit-{uuid4().hex[:8]}"
        await storage.save_result(
            job_id,
            "http://jenkins/job/gl-dotgit/1/",
            "completed",
            {
                "job_name": "gl-dotgit",
                "build_number": 1,
                "request_params": {
                    "analysis_type": "jenkins",
                    "job_name": "gl-dotgit",
                    "build_number": 1,
                    "tests_repo_url": tests_repo_url,
                },
            },
        )
        headers = await _tracker_user(
            f"gl-dotgit-{uuid4().hex[:8]}",
            gitlab_token="glpat-caller-dotgit",  # pragma: allowlist secret  # gitleaks:allow
            gitlab_token_url="https://gitlab.example.com",
        )
        propose_body = {
            "target": "gitlab",
            "title": "Dot-git slug test",
            "body": "Failure details",
            "repo": "team/repo.git",
            "job_id": job_id,
        }
        with (
            _with_gitlab_issue_config(),
            patch(
                "rootcoz.main.create_gitlab_issue",
                new_callable=AsyncMock,
                return_value={
                    "url": "https://gitlab.example.com/team/repo/-/issues/9",
                    "number": 9,
                    "title": "Dot-git slug test",
                },
            ) as mock_create,
        ):
            prop = test_client.post(
                "/api/chat-issue/propose", json=propose_body, headers=headers
            )
            assert prop.status_code == 201, prop.text
            draft = prop.json()
            assert draft["repo"] == "team/repo"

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
        assert created.json()["repo"] == "team/repo"
        mock_create.assert_awaited_once()
        assert (
            mock_create.call_args.kwargs["repo_url"]
            == "https://gitlab.example.com/team/repo"
        )


class TestChatIssueEndpoint:
    """POST /api/chat-issue — a tracker write driven from a chat conversation.

    Every credential here must come from the caller's account row: no
    deployment token on any path, no bootstrap-``admin`` exception.
    """

    _CHAT: ClassVar[dict[str, str]] = {
        "title": "test_login fails with DNS timeout",
        "body": "The login test timed out resolving the auth service.",
    }

    #: The admin chat's conversation id — what its issue tools hardcode.
    _ADMIN_CHAT: ClassVar[str] = "__admin_chat__"

    # -- helpers -------------------------------------------------------------

    @staticmethod
    async def _user(name: str, **tokens: str) -> dict[str, str]:
        """A registered user whose account row holds *tokens*."""
        _, api_key = await storage.create_user(name)
        if tokens:
            await storage.save_user_tokens(name, **tokens)
        return {"Authorization": f"Bearer {api_key}"}

    @staticmethod
    async def _admin(name: str, **tokens: str) -> dict[str, str]:
        """An admin caller: the one GitHub path that needs no run to file in."""
        username, api_key = await storage.create_admin_user(name)
        if tokens:
            await storage.save_user_tokens(username, **tokens)
        return {"Authorization": f"Bearer {api_key}"}

    @staticmethod
    async def _chat_audit() -> dict[str, Any]:
        return await storage.list_audit_events(
            action="issue.create", target_type="chat"
        )

    @staticmethod
    async def _run(job_id: str, **params: str) -> str:
        """A stored run — a non-admin GitHub write must name the run it belongs to.

        Its ``request_params`` are what bound the repositories chat may file in.
        """
        await storage.save_result(
            job_id,
            "",
            "completed",
            {
                "request_params": {
                    "job_name": job_id,
                    "build_number": 1,
                    **params,
                }
            },
        )
        return job_id

    @classmethod
    async def _propose_only(
        cls,
        test_client,
        target: str,
        headers: dict[str, str] | None = None,
        job_id: str = "",
        conversation: str | None = None,
        **text: str,
    ) -> dict[str, str]:
        """Draft as the chat tool does, and return nothing the user confirmed.

        The proposal carries the conversation the chat tool hardcodes (the run
        for a job chat, the admin chat otherwise; ``conversation=""`` is a
        direct, non-chat caller such as the CLI), and this stores NO user reply
        — the caller decides whether to send one with :meth:`_user_reply`.
        """
        if conversation is None:
            conversation = job_id or "__admin_chat__"
        proposal_body = {
            **cls._CHAT,
            "target": target,
            **text,
            **({"job_id": job_id} if job_id else {}),
            **({"conversation": conversation} if conversation else {}),
        }
        # A chat with no run of its own files in the deployment's repo, so the
        # proposal resolves that repo — as a real admin deployment has it.
        github_repo = nullcontext()
        if not job_id and target == "github":
            github_repo = _with_github_issue_config()
        with github_repo:
            proposal = test_client.post(
                "/api/chat-issue/propose",
                json=proposal_body,
                headers=headers or {},
            )
        assert proposal.status_code == 201, proposal.text
        draft = proposal.json()
        return {
            "confirmation_id": draft["confirmation_id"],
            "confirmation_code": draft["confirmation_code"],
            "title": draft["title"],
            "body": draft["body"],
            "target": target,
            # The create call must name the destination the proposal did. A repo
            # given here would otherwise be dropped, and the create would resolve
            # the destination from TESTS_REPO_URL and the process-global settings
            # cache instead of from the draft (#527).
            **({"repo": text["repo"]} if text.get("repo") else {}),
        }

    @staticmethod
    async def _user_reply(
        headers: dict[str, str] | None,
        code: str,
        *,
        conversation: str = "__admin_chat__",
        username: str | None = None,
        role: str = "user",
    ) -> None:
        """Store a chat message carrying *code* — the user's confirmation."""
        if username is None:
            token = (headers or {}).get("Authorization", "")
            user = await storage.get_user_by_key(token.removeprefix("Bearer "))
            username = (user or {}).get("username", "")
        await storage.add_chat_message(
            conversation,
            role=role,
            content=f"Yes, file it: {code}",
            username=username or "",
        )

    @classmethod
    async def _propose(
        cls,
        test_client,
        target: str,
        headers: dict[str, str] | None = None,
        job_id: str = "",
        conversation: str | None = None,
        **text: str,
    ) -> dict[str, str]:
        """Draft the issue and send the user's reply, as a real chat would.

        ``/api/chat-issue`` files only a proposed draft whose code the USER
        replied with, so every create call here starts from these fields. Care
        is taken to keep the reply in the draft's own conversation: a code from
        another conversation is not a confirmation.
        """
        draft = await cls._propose_only(
            test_client,
            target,
            headers,
            job_id=job_id,
            conversation=conversation,
            **text,
        )
        await cls._user_reply(
            headers,
            draft["confirmation_code"],
            conversation=(
                conversation
                if conversation is not None
                else (job_id or "__admin_chat__")
            ),
        )
        return draft

    # -- GitHub & Jira credentials / gating -----------------------------------

    @pytest.mark.asyncio
    async def test_github_uses_the_callers_row_token(self, test_client):
        """The token on the outbound call is the caller's, and the attempt is audited."""
        headers = await self._user("chat-gh", github_token="ghp_row_token")
        job_id = await self._run(
            "chat-gh-run", tests_repo_url="https://github.com/org/repo"
        )
        draft = await self._propose(test_client, "github", headers, job_id=job_id)
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/org/repo/issues/7",
                "number": 7,
            }
            with _with_github_issue_config():
                response = test_client.post(
                    "/api/chat-issue",
                    json={**draft, "job_id": job_id},
                    headers=headers,
                )
        assert response.status_code == 201, response.text
        assert response.json()["number"] == 7
        assert mock_create.call_args[1]["github_token"] == "ghp_row_token"
        audit = await self._chat_audit()
        assert audit["total"] == 1
        event = audit["events"][0]
        assert event["outcome"] == "success"
        assert event["target_id"] is None
        assert event["details"]["result"] == "success"
        assert event["details"]["tracker"] == "github"
        assert event["details"]["repo"] == "org/repo"
        assert event["details"]["number"] == 7
        assert event["details"]["url"] == "https://github.com/org/repo/issues/7"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("target", "use_bootstrap_admin", "expected_substrings"),
        [
            (
                "github",
                False,
                ["GitHub token is required. Set up your token in Profile Settings."],
            ),
            (
                "github",
                True,
                [
                    "GitHub token is required",
                    "no profile to store one",
                    "Sign in with your own account",
                ],
            ),
            (
                "jira",
                False,
                ["Jira token is required. Set up your token in Profile Settings."],
            ),
        ],
    )
    async def test_chat_issue_requires_caller_row_token_never_server_token(
        self,
        test_client,
        target: str,
        use_bootstrap_admin: bool,
        expected_substrings: list[str],
    ):
        """Deployment tokens are configuration, never identity; bootstrap admin gets actionable guidance."""
        headers = (
            None if use_bootstrap_admin else await self._user(f"chat-notok-{target}")
        )
        create_fn = (
            "rootcoz.main.create_github_issue"
            if target == "github"
            else "rootcoz.main.create_jira_bug"
        )
        feature_ctx = (
            _with_github_issue_config()
            if target == "github"
            else _enable_feature("jira_enabled")
        )
        with patch(create_fn) as mock_create, feature_ctx:
            response = test_client.post(
                "/api/chat-issue",
                json={**self._CHAT, "target": target},
                headers=headers,
            )
        assert response.status_code == 400
        detail = response.json()["detail"]
        for expected in expected_substrings:
            assert expected in detail
        mock_create.assert_not_called()
        audit = await self._chat_audit()
        assert audit["total"] == 1
        assert audit["events"][0]["details"]["result"] == "refused"
        assert audit["events"][0]["details"]["reason"] == "invalid_request"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("target", "env", "tokens"),
        [
            (
                "github",
                {
                    "ENABLE_GITHUB_ISSUES": "false",
                    "TESTS_REPO_URL": "https://github.com/test-org/test-repo",
                },
                {"github_token": "ghp_row_token"},
            ),
            (
                "github",
                {
                    "ENABLE_GITHUB_ISSUES": "false",
                    "TESTS_REPO_URL": "https://github.com/test-org/test-repo",
                },
                {},
            ),
            (
                "jira",
                {"ENABLE_JIRA_ISSUES": "false"},
                {"jira_token": "user_jira_token"},
            ),
        ],
    )
    async def test_disabled_tracker_returns_403(
        self, test_client, target: str, env: dict[str, str], tokens: dict[str, str]
    ):
        """A disabled tracker answers 403 even when the caller has no token."""
        headers = await self._user(f"chat-off-{target}-{bool(tokens)}", **tokens)
        with patch.dict(os.environ, env):
            clear_settings_cache()
            try:
                response = test_client.post(
                    "/api/chat-issue",
                    json={**self._CHAT, "target": target},
                    headers=headers,
                )
            finally:
                clear_settings_cache()
        assert response.status_code == 403
        assert "disabled" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_github_without_a_repo_url_returns_400(self, test_client):
        """Nowhere to file is refused at proposal, and non-GitHub TESTS_REPO_URL is rejected."""
        from rootcoz.main import _settings_github_repo_available

        assert (
            _settings_github_repo_available(
                SimpleNamespace(tests_repo_url="https://gitlab.com/org/repo")
            )
            is False
        )
        assert (
            _settings_github_repo_available(
                SimpleNamespace(tests_repo_url="https://github.com/org/repo")
            )
            is True
        )
        assert _settings_github_repo_available(SimpleNamespace()) is False

        headers = await self._user("chat-gh-norepo", github_token="ghp_row_token")
        job_id = await self._run("chat-gh-norepo-run")
        with patch("rootcoz.main.create_github_issue") as mock_create:
            proposal = test_client.post(
                "/api/chat-issue/propose",
                json={
                    **self._CHAT,
                    "target": "github",
                    "job_id": job_id,
                    "conversation": job_id,
                },
                headers=headers,
            )
        assert proposal.status_code == 400, proposal.text
        assert "this run has no GitHub test repository" in proposal.json()["detail"]
        mock_create.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("with_run", "expected_repo_phrase"),
        [
            (True, "org/run-repo"),
            (False, "in TESTS_REPO_URL"),
        ],
    )
    async def test_github_404_names_the_failed_repo(
        self, test_client, with_run: bool, expected_repo_phrase: str
    ):
        """GitHub 404 maps to 403 naming the run repo or TESTS_REPO_URL when no run."""
        if with_run:
            headers = await self._user("chat-gh-404", github_token="ghp_row_token")
            job_id = await self._run(
                "chat-gh-404-run", tests_repo_url="https://github.com/org/run-repo"
            )
            draft = await self._propose(test_client, "github", headers, job_id=job_id)
            payload = {**draft, "job_id": job_id}
        else:
            headers = await self._admin("chat-gh-404-def", github_token="ghp_row_token")
            draft = await self._propose(test_client, "github", headers)
            payload = draft
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.side_effect = httpx.HTTPStatusError(
                "Not Found",
                request=httpx.Request("POST", "https://api.github.com"),
                response=httpx.Response(404),
            )
            with _with_github_issue_config():
                response = test_client.post(
                    "/api/chat-issue", json=payload, headers=headers
                )
        assert response.status_code == 403
        detail = response.json()["detail"]
        assert detail == (
            f"GitHub cannot see the repository {expected_repo_phrase}, so your issue was "
            "not filed. Check that the repository exists and that your token "
            "can access it in Profile Settings."
        )
        if with_run:
            assert "TESTS_REPO_URL" not in detail

    @pytest.mark.asyncio
    async def test_jira_uses_the_callers_row_credentials(self, test_client):
        headers = await self._user(
            "chat-jira", jira_token="user_jira_token", jira_email="user@example.com"
        )
        with patch("rootcoz.main.create_jira_bug") as mock_create:
            mock_create.return_value = {
                "key": "PROJ-7",
                "url": "https://jira.example.com/browse/PROJ-7",
            }
            with _enable_feature("jira_enabled"):
                draft = await self._propose(test_client, "jira", headers)
                response = test_client.post(
                    "/api/chat-issue", json=draft, headers=headers
                )
        assert response.status_code == 201, response.text
        assert response.json()["key"] == "PROJ-7"
        assert (await self._chat_audit())["events"][0]["details"] == {
            "tracker": "jira",
            "result": "success",
            "job_id": "",
            "key": "PROJ-7",
            "url": "https://jira.example.com/browse/PROJ-7",
            "jira_project": "TEST",
            "site": "jira.example.com",
        }
        connection = mock_create.call_args[1]["connection"]
        assert connection.mode == "cloud"
        assert connection.auth == ("user@example.com", "user_jira_token")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved_token", [False, True])
    async def test_jira_unconfigured_deployment_names_administrator(
        self, test_client, saved_token: bool
    ):
        """Issue #536: Jira unset on server answers with administrator regardless of saved token."""
        from rootcoz.main import app, get_settings

        tokens = {"jira_token": "tok"} if saved_token else {}
        headers = await self._user(f"chat-jira-unconf-{saved_token}", **tokens)
        app.dependency_overrides[get_settings] = _unconfigured_jira_settings
        try:
            response = test_client.post(
                "/api/chat-issue",
                json={**self._CHAT, "target": "jira"},
                headers=headers,
            )
        finally:
            app.dependency_overrides.pop(get_settings, None)
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail == unavailable_sentence("jira", "server_unconfigured")
        assert "Profile Settings" not in detail
        assert "User Settings" not in detail

    @pytest.mark.asyncio
    async def test_jira_legacy_sa_secret_refused_and_mint_error_is_400(
        self, test_client
    ):
        """Legacy SA secret is refused at propose; OAuth mint failure returns controlled 400."""
        from rootcoz.jira import JiraOAuthMintError
        from rootcoz.main import app, get_settings

        legacy_headers = await self._user(
            "chat-jira-legacy", jira_sa_token="legacy-secret-token"
        )
        with (
            patch("rootcoz.main.create_jira_bug") as mock_create,
            _enable_feature("jira_enabled"),
        ):
            proposal = test_client.post(
                "/api/chat-issue/propose",
                json={**self._CHAT, "target": "jira"},
                headers=legacy_headers,
            )
        assert proposal.status_code == 400, proposal.text
        assert "not a recognized" in proposal.json()["detail"]
        mock_create.assert_not_called()

        mint_headers = await self._user("chat-jira-mint", jira_sa_token="ATOAsecret")
        app.dependency_overrides[get_settings] = lambda: _build_wait_settings(
            jira_auth_mode="oauth",
            jira_project_key="PROJ",
            atlassian_oauth_client_id="client-id",
            atlassian_oauth_cloud_id="cloud-id",
        )
        try:
            with patch("rootcoz.main.create_jira_bug") as mock_create:
                mock_create.side_effect = JiraOAuthMintError("cannot mint access token")
                draft = await self._propose(test_client, "jira", mint_headers)
                response = test_client.post(
                    "/api/chat-issue", json=draft, headers=mint_headers
                )
        finally:
            app.dependency_overrides.pop(get_settings, None)
        assert response.status_code == 400
        assert response.json()["detail"] == "cannot mint access token"

    @pytest.mark.asyncio
    async def test_viewer_cannot_create_a_chat_issue(self, test_client):
        _, api_key = await storage.create_user("chat-viewer", role="viewer")
        response = test_client.post(
            "/api/chat-issue",
            json={**self._CHAT, "target": "github"},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        assert response.status_code == 403
        assert "Reviewer access required" in response.json()["detail"]
        audit = await self._chat_audit()
        assert audit["total"] == 1
        assert audit["events"][0]["outcome"] == "denied"
        assert audit["events"][0]["actor"] == "chat-viewer"

    @pytest.mark.asyncio
    async def test_chat_text_is_scrubbed_before_it_leaves(self, test_client):
        """A pasted token never reaches the tracker — not even as a 40-hex SHA."""
        sha = "0123456789abcdef0123456789abcdef01234567"  # pragma: allowlist secret
        headers = await self._user("chat-scrub", github_token="ghp_row_token")
        job_id = await self._run(
            "chat-scrub-run", tests_repo_url="https://github.com/org/repo"
        )
        title = "auth broke with ghp_abcdefghijklmnopqrstuvwxyz0123"
        issue_body = f"Commit {sha} broke login."
        draft = await self._propose(
            test_client, "github", headers, job_id=job_id, title=title, body=issue_body
        )
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/org/repo/issues/8",
                "number": 8,
            }
            with _with_github_issue_config():
                response = test_client.post(
                    "/api/chat-issue",
                    json={
                        **draft,
                        "title": title,
                        "body": issue_body,
                        "job_id": job_id,
                    },
                    headers=headers,
                )
        assert response.status_code == 201, response.text
        kwargs = mock_create.call_args[1]
        assert "ghp_" not in kwargs["title"]
        assert "[REDACTED_GITHUB_TOKEN]" in kwargs["title"]
        assert sha not in kwargs["body"]
        assert "[REDACTED_HEX_TOKEN]" in kwargs["body"]

    # -- audit trail & refusal sanitization -----------------------------------

    @pytest.mark.asyncio
    async def test_refusals_and_destination_sanitization_are_audited(self, test_client):
        """Propose/auth/unauthenticated refusals audit safely without leaking tokens or forged cookies."""
        pasted = "ghp_pasted_by_the_user_0123456789"  # pragma: allowlist secret
        headers = await self._user("chat-audit-notoken")
        job_id = await self._run(
            "chat-audit-notoken-run", tests_repo_url="https://github.com/org/repo"
        )
        # 1. Refused proposal keeps shaped repo slug, drops pasted body secret.
        assert (
            test_client.post(
                "/api/chat-issue/propose",
                json={
                    "title": "t",
                    "body": f"the token is {pasted}",
                    "target": "github",
                    "repo": "org/elsewhere",
                    "job_id": job_id,
                    "conversation": job_id,
                },
                headers=headers,
            ).status_code
            == 400
        )
        # 2. Unshaped destination (pasted hex) is dropped for both trackers.
        for target, field in (("github", "repo"), ("jira", "jira_project_key")):
            assert (
                test_client.post(
                    "/api/chat-issue/propose",
                    json={**self._CHAT, "target": target, field: _PASTED_HEX},
                    headers=headers,
                ).status_code
                == 400
            )
        # 3. Disabled account refused at auth layer.
        disabled = await self._user("chat-audit-disabled")
        await storage.set_user_disabled("chat-audit-disabled", True)
        assert (
            test_client.post(
                "/api/chat-issue",
                json={**self._CHAT, "target": "github"},
                headers=disabled,
            ).status_code
            == 401
        )
        # 4. Unauthenticated refusal never launders forged username cookie.
        forged = "chat-audit-victim"
        assert (
            test_client.post(
                "/api/chat-issue",
                json={**self._CHAT, "target": "github"},
                headers={"Authorization": ""},
                cookies={"rootcoz_username": forged},
            ).status_code
            == 401
        )

        audit = await self._chat_audit()
        assert audit["total"] == 5, audit
        raw = json.dumps(audit)
        assert pasted not in raw
        assert _PASTED_HEX not in raw
        assert forged not in raw

        by_key = [(e["actor"], e["outcome"], e["details"]) for e in audit["events"]]
        assert (
            "chat-audit-notoken",
            "failure",
            {
                "reason": "invalid_request",
                "result": "refused",
                "step": "propose",
                "tracker": "github",
                "job_id": job_id,
                "repo": "org/elsewhere",
                "jira_project": "",
            },
        ) in by_key
        assert (
            "chat-audit-disabled",
            "denied",
            {"reason": "account_disabled", "result": "refused", "step": "create"},
        ) in by_key
        assert (
            "anonymous",
            "denied",
            {"reason": "unauthenticated", "result": "refused", "step": "create"},
        ) in by_key

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("path", "step", "payload", "fields"),
        [
            (
                "/api/chat-issue/propose",
                "propose",
                {"target": "github", "title": "t"},
                ["body"],
            ),
            (
                "/api/chat-issue/propose",
                "propose",
                {"target": "slack", "title": "t", "body": "b"},
                ["target"],
            ),
            ("/api/chat-issue", "create", {"target": "github", "title": "t"}, ["body"]),
        ],
    )
    async def test_validation_rejection_audits_failing_fields(
        self,
        test_client,
        path: str,
        step: str,
        payload: dict[str, str],
        fields: list[str],
    ):
        """A 422 audits the failing field names without leaking field values."""
        pasted = "ghp_pasted_by_the_user_0123456789"  # pragma: allowlist secret
        headers = await self._user(f"chat-422-{step}")
        response = test_client.post(
            path, json={**payload, "jira_security_level": pasted}, headers=headers
        )
        assert response.status_code == 422, response.text
        audit = await self._chat_audit()
        assert audit["total"] == 1
        event = audit["events"][0]
        assert event["actor"] == f"chat-422-{step}"
        assert event["outcome"] == "denied"
        assert event["target_id"] == f"chat-422-{step}"
        assert event["details"] == {
            "reason": "invalid_request",
            "result": "refused",
            "step": step,
            "fields": fields,
        }
        assert pasted not in json.dumps(audit)
        assert "missing" not in json.dumps(audit)

    @pytest.mark.asyncio
    async def test_internal_and_upstream_failures_write_audit_rows(self, test_client):
        """500s on create/propose write safe failure rows; upstream 403/429 record status."""
        headers = await self._admin("chat-audit-fail", github_token="ghp_row_token")
        # 1. Create internal failure (500)
        draft = await self._propose(test_client, "github", headers)
        with (
            patch(
                "rootcoz.main._create_issue_from_text",
                new_callable=AsyncMock,
                side_effect=RuntimeError("storage is down"),
            ),
            _with_github_issue_config(),
            pytest.raises(RuntimeError),
        ):
            test_client.post("/api/chat-issue", json=draft, headers=headers)
        # 2. Propose storage failure (500)
        with (
            patch(
                "rootcoz.main._chat_last_message_id",
                side_effect=RuntimeError("storage is down"),
            ),
            _with_github_issue_config(),
            pytest.raises(RuntimeError),
        ):
            test_client.post(
                "/api/chat-issue/propose",
                json={
                    **self._CHAT,
                    "target": "github",
                    "conversation": self._ADMIN_CHAT,
                },
                headers=headers,
            )
        audit = await self._chat_audit()
        assert audit["total"] == 2
        for event in audit["events"]:
            assert event["outcome"] == "failure"
            assert event["details"]["reason"] == "internal_error"
            assert event["details"]["tracker"] == "github"
            dumped = json.dumps(event)
            assert "ghp_row_token" not in dumped
            assert self._CHAT["title"] not in dumped
            assert self._CHAT["body"] not in dumped

        # 3. Upstream 403 and 429 record upstream_status without url/number
        for upstream, response_headers in (
            (403, {}),
            (429, {"x-ratelimit-remaining": "0"}),
        ):
            d = await self._propose(test_client, "github", headers)
            with patch("rootcoz.main.create_github_issue") as mock_create:
                mock_create.side_effect = httpx.HTTPStatusError(
                    "refused",
                    request=httpx.Request("POST", "https://api.github.com"),
                    response=httpx.Response(upstream, headers=response_headers),
                )
                with _with_github_issue_config():
                    resp = test_client.post("/api/chat-issue", json=d, headers=headers)
            assert resp.status_code in (403, 429), resp.text
            latest = (await self._chat_audit())["events"][0]
            assert latest["details"]["upstream_status"] == upstream
            assert "url" not in latest["details"]
            assert "number" not in latest["details"]

    # -- preview, server consent notice, and consent gate ---------------------

    @pytest.mark.asyncio
    async def test_preview_and_server_posted_consent_notice(self, test_client):
        """Server posts the consent notice as system role with watermark; Jira preview names project/type."""
        from rootcoz import main as main_mod

        gh_headers = await self._admin("chat-preview", github_token="ghp_row_token")
        with _with_github_issue_config():
            gh_prop = test_client.post(
                "/api/chat-issue/propose",
                json={
                    **self._CHAT,
                    "target": "github",
                    "conversation": self._ADMIN_CHAT,
                },
                headers=gh_headers,
            )
        assert gh_prop.status_code == 201, gh_prop.text
        draft = gh_prop.json()
        assert len(draft["confirmation_code"]) == 6
        assert draft["destination"]["repo"] == "org/repo"
        for text_blob in (draft["preview"],):
            assert "Tracker: GitHub" in text_blob
            assert "Destination: GitHub repository org/repo" in text_blob
            assert self._CHAT["title"] in text_blob
            assert self._CHAT["body"] in text_blob
            assert f"Confirmation code: {draft['confirmation_code']}" in text_blob

        messages = await storage.get_chat_messages(
            self._ADMIN_CHAT, username="chat-preview"
        )
        notices = [m for m in messages if m["role"] == "system"]
        assert len(notices) == 1
        shown = notices[0]["content"]
        assert "Destination: GitHub repository org/repo" in shown
        assert f"Confirmation code: {draft['confirmation_code']}" in shown
        assert f"Proposal id: {draft['confirmation_id']}" in shown
        assert (
            main_mod._chat_issue_drafts[draft["confirmation_id"]]["watermark"]
            == notices[0]["id"]
        )

        jira_headers = await self._user(
            "chat-preview-jira", jira_token="user_jira_token", jira_email="u@e.com"
        )
        with _enable_feature("jira_enabled"):
            jira_prop = test_client.post(
                "/api/chat-issue/propose",
                json={**self._CHAT, "target": "jira"},
                headers=jira_headers,
            )
        assert jira_prop.status_code == 201, jira_prop.text
        assert "Tracker: Jira" in jira_prop.json()["preview"]
        assert (
            "Destination: Jira project TEST, issue type Bug"
            in jira_prop.json()["preview"]
        )
        assert (
            f"Confirmation code: {jira_prop.json()['confirmation_code']}"
            in jira_prop.json()["preview"]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case", "expected_error"),
        [
            ("missing_id", "confirmation id"),
            ("unknown_id", "confirmation id"),
            ("other_account_draft", "belongs to another account"),
            ("unconfirmed", "the user must confirm by replying with the code"),
            ("assistant_reply", "the user must confirm by replying with the code"),
            ("other_conversation", "nobody confirmed this draft"),
            ("other_user_reply", "nobody confirmed this draft"),
            ("wrong_code", "confirmation code"),
            ("empty_code", "confirmation code"),
            ("stale_reply_before_watermark", "nobody confirmed this draft"),
        ],
    )
    async def test_consent_rejection_cases(
        self, test_client, case: str, expected_error: str
    ):
        """Every missing, forged, cross-account, cross-conversation, or stale consent is refused."""
        from rootcoz import main as main_mod

        headers = await self._admin(f"chat-rej-{case}", github_token="ghp_row_token")
        draft: dict[str, Any] = {**self._CHAT, "target": "github"}

        if case == "missing_id":
            payload = draft
        elif case == "unknown_id":
            payload = {**draft, "confirmation_id": "never-issued"}
        elif case == "other_account_draft":
            other = await self._admin("chat-rej-other", github_token="ghp_row_token")
            payload = await self._propose(test_client, "github", other)
        elif case == "unconfirmed":
            payload = await self._propose_only(test_client, "github", headers)
        elif case == "assistant_reply":
            payload = await self._propose_only(test_client, "github", headers)
            await self._user_reply(
                headers, payload["confirmation_code"], role="assistant"
            )
        elif case == "other_conversation":
            user_h = await self._user("chat-rej-conv", github_token="ghp_row_token")
            headers = user_h
            await self._run("chat-conv-a", tests_repo_url="https://github.com/org/a")
            await self._run("chat-conv-b", tests_repo_url="https://github.com/org/b")
            d = await self._propose_only(
                test_client, "github", user_h, job_id="chat-conv-a"
            )
            await self._user_reply(
                user_h, d["confirmation_code"], conversation="chat-conv-b"
            )
            payload = {**d, "job_id": "chat-conv-a"}
        elif case == "other_user_reply":
            user_h = await self._user("chat-rej-u2", github_token="ghp_row_token")
            headers = user_h
            await self._run("chat-shared", tests_repo_url="https://github.com/org/a")
            d = await self._propose_only(
                test_client, "github", user_h, job_id="chat-shared"
            )
            await self._user_reply(
                None,
                d["confirmation_code"],
                conversation="chat-shared",
                username="someone-else",
            )
            payload = {**d, "job_id": "chat-shared"}
        elif case in ("wrong_code", "empty_code"):
            d = await self._propose(test_client, "github", headers)
            payload = {
                **d,
                "confirmation_code": "ZZZZZZ" if case == "wrong_code" else "",
            }
        else:  # stale_reply_before_watermark
            d = await self._propose_only(test_client, "github", headers)
            await self._user_reply(headers, d["confirmation_code"])
            main_mod._chat_issue_drafts[d["confirmation_id"]]["watermark"] = 10**6
            payload = d

        with (
            patch("rootcoz.main.create_github_issue") as mock_create,
            _with_github_issue_config(),
        ):
            response = test_client.post(
                "/api/chat-issue", json=payload, headers=headers
            )
        assert response.status_code == 400, response.text
        assert expected_error in response.json()["detail"]
        mock_create.assert_not_called()

        # Unconfirmed draft was not spent — confirming afterwards succeeds.
        if case == "unconfirmed":
            await self._user_reply(headers, payload["confirmation_code"])
            with patch("rootcoz.main.create_github_issue") as mock_create:
                mock_create.return_value = {
                    "url": "https://github.com/org/repo/issues/11",
                    "number": 11,
                }
                with _with_github_issue_config():
                    filed = test_client.post(
                        "/api/chat-issue", json=payload, headers=headers
                    )
            assert filed.status_code == 201, filed.text

    @pytest.mark.asyncio
    async def test_draft_single_use_expiry_cli_buried_and_read_error(self, test_client):
        """Drafts are single-use, expire, allow CLI no-conv & buried replies, and survive consent read errors."""
        from rootcoz import main as main_mod

        headers = await self._admin("chat-lifecycle", github_token="ghp_row_token")
        # 1. Single-use replay refused
        draft = await self._propose(test_client, "github", headers)
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/org/repo/issues/9",
                "number": 9,
            }
            with _with_github_issue_config():
                first = test_client.post("/api/chat-issue", json=draft, headers=headers)
                reused = test_client.post(
                    "/api/chat-issue", json=draft, headers=headers
                )
        assert first.status_code == 201
        assert reused.status_code == 400
        assert "already used" in reused.json()["detail"]
        assert mock_create.call_count == 1

        # 2. Expired draft refused
        expired = await self._propose(test_client, "github", headers)
        main_mod._chat_issue_drafts[expired["confirmation_id"]]["expires_at"] = 0
        with _with_github_issue_config():
            stale = test_client.post("/api/chat-issue", json=expired, headers=headers)
        assert stale.status_code == 400
        assert "expired" in stale.json()["detail"]

        # 3. Direct CLI caller (conversation="") confirms with code alone
        cli_draft = await self._propose_only(
            test_client, "github", headers, conversation=""
        )
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/org/repo/issues/13",
                "number": 13,
            }
            with _with_github_issue_config():
                cli_resp = test_client.post(
                    "/api/chat-issue", json=cli_draft, headers=headers
                )
        assert cli_resp.status_code == 201

        # 4. Buried confirmation past _CONFIRM_SCAN_MESSAGES still counts
        buried = await self._propose(test_client, "github", headers, repo="org/repo")
        for _ in range(main_mod._CONFIRM_SCAN_MESSAGES + 5):
            await self._user_reply(headers, "no code in this one")
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/org/repo/issues/23",
                "number": 23,
            }
            assert (
                test_client.post(
                    "/api/chat-issue", json=buried, headers=headers
                ).status_code
                == 201
            )

        # 5. Consent read storage error releases claim so retry succeeds
        err_draft = await self._propose(test_client, "github", headers)
        with (
            patch(
                "rootcoz.storage.get_chat_user_messages_since",
                side_effect=RuntimeError("storage is down"),
            ),
            _with_github_issue_config(),
            pytest.raises(RuntimeError),
        ):
            test_client.post("/api/chat-issue", json=err_draft, headers=headers)
        assert err_draft["confirmation_id"] in main_mod._chat_issue_drafts
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/org/repo/issues/22",
                "number": 22,
            }
            with _with_github_issue_config():
                assert (
                    test_client.post(
                        "/api/chat-issue", json=err_draft, headers=headers
                    ).status_code
                    == 201
                )

    # -- the claim, caps, retries, and destination binding --------------------

    @pytest.fixture(autouse=True)
    def _no_leftover_drafts(self):
        """Drafts are process state: every test here starts and ends empty."""
        from rootcoz import main as main_mod

        main_mod._chat_issue_drafts.clear()
        yield
        main_mod._chat_issue_drafts.clear()

    @pytest.mark.asyncio
    async def test_two_parallel_creates_file_one_issue(self, test_client):
        """One confirmation files once, however many creates arrive together."""
        from concurrent.futures import ThreadPoolExecutor

        headers = await self._admin("chat-race", github_token="ghp_row_token")
        draft = await self._propose(test_client, "github", headers)
        scans: list[int] = []
        start = threading.Barrier(2, timeout=5)

        async def _slow_reply_check(**_kwargs) -> bool:
            scans.append(1)
            await asyncio.sleep(0.2)
            return True

        def _create() -> int:
            start.wait()
            return test_client.post(
                "/api/chat-issue", json=draft, headers=headers
            ).status_code

        with (
            patch("rootcoz.main.create_github_issue") as mock_create,
            patch("rootcoz.main._user_replied_with_code", new=_slow_reply_check),
            _with_github_issue_config(),
        ):
            mock_create.return_value = {
                "url": "https://github.com/org/repo/issues/20",
                "number": 20,
            }
            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses = [
                    f.result(timeout=30)
                    for f in [pool.submit(_create) for _ in range(2)]
                ]

        assert sorted(statuses) == [201, 400], statuses
        assert len(scans) == 1
        assert mock_create.call_count == 1

    @pytest.mark.asyncio
    async def test_draft_caps_eviction_and_rollback(self, test_client, monkeypatch):
        """Per-user cap evicts oldest; failed store/release/evict-during-post/global-cap all stay bounded."""
        from rootcoz import main as main_mod

        headers = await self._admin("chat-cap", github_token="ghp_row_token")
        # 1. Per-user cap evicts oldest
        drafts = [
            await self._propose_only(test_client, "github", headers)
            for _ in range(main_mod._ISSUE_DRAFTS_PER_USER + 1)
        ]
        live = {
            k
            for k, v in main_mod._chat_issue_drafts.items()
            if v["username"] == "chat-cap"
        }
        assert len(live) == main_mod._ISSUE_DRAFTS_PER_USER
        assert drafts[0]["confirmation_id"] not in live
        assert drafts[-1]["confirmation_id"] in live
        with (
            patch("rootcoz.main.create_github_issue") as mock_create,
            _with_github_issue_config(),
        ):
            evicted = test_client.post(
                "/api/chat-issue", json=drafts[0], headers=headers
            )
        assert evicted.status_code == 400
        assert "unknown, expired or already used" in evicted.json()["detail"]
        mock_create.assert_not_called()

        # 2. Failed watermark read evicts nothing
        before_fail = set(live)
        with (
            patch(
                "rootcoz.main._chat_last_message_id",
                side_effect=RuntimeError("storage is down"),
            ),
            _with_github_issue_config(),
            pytest.raises(RuntimeError),
        ):
            test_client.post(
                "/api/chat-issue/propose",
                json={
                    **self._CHAT,
                    "target": "github",
                    "conversation": self._ADMIN_CHAT,
                },
                headers=headers,
            )
        assert {
            k
            for k, v in main_mod._chat_issue_drafts.items()
            if v["username"] == "chat-cap"
        } == before_fail

        # 3. Released draft cannot exceed per-user cap
        target_id = drafts[-1]["confirmation_id"]
        claimed = main_mod._chat_issue_drafts.pop(target_id)
        await self._propose_only(test_client, "github", headers)
        main_mod._release_issue_draft(target_id, claimed)
        assert (
            sum(
                1
                for v in main_mod._chat_issue_drafts.values()
                if v["username"] == "chat-cap"
            )
            == main_mod._ISSUE_DRAFTS_PER_USER
        )
        assert target_id not in main_mod._chat_issue_drafts

        # 4. Draft evicted while its notice is being written returns 503 and retracts notice
        real_post = main_mod._post_issue_consent_request
        posted_codes: list[str] = []

        async def _evict_during_post(**kwargs: str) -> int:
            msg_id = await real_post(**kwargs)
            posted_codes.append(kwargs["code"])
            for did, d in list(main_mod._chat_issue_drafts.items()):
                if d["code"] == kwargs["code"]:
                    main_mod._chat_issue_drafts.pop(did)
            return msg_id

        with (
            patch(
                "rootcoz.main._post_issue_consent_request",
                side_effect=_evict_during_post,
            ),
            _with_github_issue_config(),
        ):
            evict_resp = test_client.post(
                "/api/chat-issue/propose",
                json={
                    **self._CHAT,
                    "target": "github",
                    "conversation": self._ADMIN_CHAT,
                },
                headers=headers,
            )
        assert evict_resp.status_code == 503
        msgs = await storage.get_chat_messages(self._ADMIN_CHAT, username="chat-cap")
        assert not [m for m in msgs if posted_codes[0] in m["content"]]

        # 5. Full global store refuses with 503 and writes an audit row
        main_mod._chat_issue_drafts.clear()
        monkeypatch.setattr(main_mod, "_ISSUE_DRAFTS_MAX", 1)
        await self._propose_only(test_client, "github", headers)
        second = await self._admin("chat-full", github_token="ghp_row_token")
        with _with_github_issue_config():
            full_resp = test_client.post(
                "/api/chat-issue/propose",
                json={
                    **self._CHAT,
                    "target": "github",
                    "conversation": self._ADMIN_CHAT,
                },
                headers=second,
            )
        assert full_resp.status_code == 503
        assert "too many unconfirmed issue previews" in full_resp.json()["detail"]
        assert not [
            d
            for d in main_mod._chat_issue_drafts.values()
            if d["username"] == "chat-full"
        ]
        latest = (await self._chat_audit())["events"][0]
        assert latest["outcome"] == "failure"
        assert latest["details"]["step"] == "propose"
        assert latest["details"]["reason"] == "http_503"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("global_cap", "workers"),
        [
            (None, 8),
            (2, 6),
        ],
    )
    async def test_parallel_proposals_respect_caps(
        self, test_client, monkeypatch, global_cap: int | None, workers: int
    ):
        """Concurrent proposals stay within both per-account and global caps."""
        from concurrent.futures import ThreadPoolExecutor

        from rootcoz import main as main_mod

        if global_cap is not None:
            monkeypatch.setattr(main_mod, "_ISSUE_DRAFTS_MAX", global_cap)
        username = f"chat-par-{global_cap}".lower()
        headers = await self._admin(username, github_token="ghp_row_token")
        start = threading.Barrier(workers, timeout=5)

        async def _slow_watermark(_conversation: str, _username: str) -> int:
            await asyncio.sleep(0.2)
            return 0

        def _propose() -> int:
            start.wait()
            return test_client.post(
                "/api/chat-issue/propose",
                json={
                    **self._CHAT,
                    "target": "github",
                    "conversation": self._ADMIN_CHAT,
                },
                headers=headers,
            ).status_code

        with (
            patch("rootcoz.main._chat_last_message_id", new=_slow_watermark),
            _with_github_issue_config(),
            ThreadPoolExecutor(max_workers=workers) as pool,
        ):
            statuses = [
                f.result(timeout=30)
                for f in [pool.submit(_propose) for _ in range(workers)]
            ]

        if global_cap is not None:
            assert sorted(statuses) == [201] * global_cap + [503] * (
                workers - global_cap
            )
            assert len(main_mod._chat_issue_drafts) == global_cap
        else:
            assert set(statuses) <= {201, 503}
            assert statuses.count(201) >= 1
            live = [
                d
                for d in main_mod._chat_issue_drafts.values()
                if d["username"] == username
            ]
            assert len(live) == main_mod._ISSUE_DRAFTS_PER_USER

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exc", "keeps_draft", "expected_detail"),
        [
            (
                httpx.HTTPStatusError(
                    "outage",
                    request=httpx.Request("POST", "https://api.github.com"),
                    response=httpx.Response(502),
                ),
                True,
                "Try again in a few minutes",
            ),
            (httpx.ConnectError("connection refused"), True, ""),
            (httpx.TimeoutException("timed out"), False, "may already be filed"),
            (httpx.ReadError("connection reset"), False, "may have been filed"),
            (KeyError("html_url"), False, "may have been filed"),
        ],
    )
    async def test_upstream_failure_spend_or_keep_confirmation(
        self, test_client, exc: Exception, keeps_draft: bool, expected_detail: str
    ):
        """5xx/ConnectError keep the confirmation reusable; ambiguous post-send errors spend it."""
        headers = await self._admin(
            f"chat-up-{type(exc).__name__}", github_token="ghp_row_token"
        )
        draft = await self._propose(test_client, "github", headers)
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.side_effect = exc
            with _with_github_issue_config():
                failed = test_client.post(
                    "/api/chat-issue", json=draft, headers=headers
                )
        assert failed.status_code == 502, failed.text
        if expected_detail:
            assert expected_detail in failed.json()["detail"]

        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/org/repo/issues/21",
                "number": 21,
            }
            with _with_github_issue_config():
                retried = test_client.post(
                    "/api/chat-issue", json=draft, headers=headers
                )
        if keeps_draft:
            assert retried.status_code == 201, retried.text
            assert mock_create.call_count == 1
            # Single-use still holds after the successful retry
            with (
                patch("rootcoz.main.create_github_issue") as mock_again,
                _with_github_issue_config(),
            ):
                again = test_client.post("/api/chat-issue", json=draft, headers=headers)
            assert again.status_code == 400
            assert "already used" in again.json()["detail"]
            mock_again.assert_not_called()
        else:
            assert retried.status_code == 400, retried.text
            assert "unknown, expired or already used" in retried.json()["detail"]
            mock_create.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "binding", ["github_repo", "github_run", "jira_fields", "repo_placeholder"]
    )
    async def test_approved_draft_binds_destination(self, test_client, binding: str):
        """Approved draft cannot switch repo, run, or Jira project/security level; {repo} resolves to default."""
        if binding == "github_repo":
            headers = await self._admin("chat-bind-repo", github_token="ghp_row_token")
            draft = await self._propose(test_client, "github", headers, repo="org/one")
            with patch("rootcoz.main.create_github_issue") as mock_create:
                mock_create.return_value = {
                    "url": "https://github.com/org/one/issues/1",
                    "number": 1,
                }
                with _with_github_issue_config():
                    bad = test_client.post(
                        "/api/chat-issue",
                        json={**draft, "repo": "org/two"},
                        headers=headers,
                    )
                    ok = test_client.post(
                        "/api/chat-issue",
                        json={**draft, "repo": "org/one"},
                        headers=headers,
                    )
            assert bad.status_code == 400
            assert "destination" in bad.json()["detail"]
            assert "propose_tracker_issue" in bad.json()["detail"]
            assert ok.status_code == 201
            assert mock_create.call_count == 1
            assert mock_create.call_args[1]["repo_url"] == "https://github.com/org/one"
        elif binding == "github_run":
            headers = await self._user("chat-bind-run", github_token="ghp_row_token")
            await self._run("chat-run-a", tests_repo_url="https://github.com/org/a")
            await self._run("chat-run-b", tests_repo_url="https://github.com/org/b")
            draft = await self._propose(
                test_client, "github", headers, job_id="chat-run-a"
            )
            with (
                patch("rootcoz.main.create_github_issue") as mock_create,
                _with_github_issue_config(),
            ):
                resp = test_client.post(
                    "/api/chat-issue",
                    json={**draft, "job_id": "chat-run-b"},
                    headers=headers,
                )
            assert resp.status_code == 400
            assert "destination" in resp.json()["detail"]
            mock_create.assert_not_called()
        elif binding == "jira_fields":
            headers = await self._user(
                "chat-bind-jira",
                jira_token="user_jira_token",
                jira_email="u@example.com",
            )
            with patch("rootcoz.main.create_jira_bug") as mock_create:
                mock_create.return_value = {
                    "key": "TEST-7",
                    "url": "https://jira.example.com/browse/TEST-7",
                }
                with _enable_feature("jira_enabled"):
                    for override in (
                        {"jira_project_key": "OTHER"},
                        {"jira_security_level": "Secret"},
                    ):
                        d = await self._propose(
                            test_client, "jira", headers, jira_project_key="TEST"
                        )
                        bad = test_client.post(
                            "/api/chat-issue",
                            json={**d, "jira_project_key": "TEST", **override},
                            headers=headers,
                        )
                        assert bad.status_code == 400
                        assert "destination" in bad.json()["detail"]
                    ok_draft = await self._propose(
                        test_client, "jira", headers, jira_project_key="TEST"
                    )
                    filed = test_client.post(
                        "/api/chat-issue",
                        json={**ok_draft, "jira_project_key": "TEST"},
                        headers=headers,
                    )
            assert filed.status_code == 201
            assert mock_create.call_count == 1
            assert mock_create.call_args[1]["project_key"] == "TEST"
        else:  # repo_placeholder
            headers = await self._user("chat-placeholder", github_token="ghp_row_token")
            job_id = await self._run(
                "chat-placeholder-run", tests_repo_url="https://github.com/org/repo"
            )
            draft = await self._propose(
                test_client, "github", headers, job_id=job_id, repo="{repo}"
            )
            with patch("rootcoz.main.create_github_issue") as mock_create:
                mock_create.return_value = {
                    "url": "https://github.com/org/repo/issues/3",
                    "number": 3,
                }
                with _with_github_issue_config():
                    resp = test_client.post(
                        "/api/chat-issue",
                        json={**draft, "job_id": job_id, "repo": "{repo}"},
                        headers=headers,
                    )
            assert resp.status_code == 201
            assert mock_create.call_args[1]["repo_url"] == "https://github.com/org/repo"


class TestHistoryEndpoints:
    """Tests for the /history/* endpoints."""

    @pytest.mark.asyncio
    async def test_get_test_history(self, test_client) -> None:
        """Test that /history/test/{test_name} returns expected structure and values."""
        response = test_client.get("/history/test/some.test.name")
        assert response.status_code == 200
        data = response.json()
        assert data["test_name"] == "some.test.name"
        # Verify all expected keys are present with correct default values
        assert data["total_runs"] == 0
        assert data["failures"] == 0
        assert data["passes"] == 0
        assert data["skipped"] == 0
        assert data["failure_rate"] == 0.0
        assert data["consecutive_failures"] == 0
        assert isinstance(data["recent_runs"], list)
        assert isinstance(data["comments"], list)
        assert isinstance(data["classifications"], dict)

    @pytest.mark.asyncio
    async def test_get_test_history_pass_only_from_test_entries(
        self, test_client
    ) -> None:
        """GET /history/test/{test_name} surfaces test_entries passes/skips even with 0 failures."""
        import aiosqlite

        test_name = "tests.api.TestPassOnly.test_green"
        async with aiosqlite.connect(storage.DB_PATH) as db:
            for i, status in enumerate(["passed", "passed", "skipped"]):
                jid = f"api-hist-{i}"
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                    " VALUES (?, '', 'completed', ?, 'api-job')",
                    (jid, json.dumps({"job_name": "api-job", "failures": []})),
                )
                await db.execute(
                    "INSERT INTO test_entries"
                    " (job_id, child_job_name, child_build_number, test_name, duration, status)"
                    " VALUES (?, '', 0, ?, 1.0, ?)",
                    (jid, test_name, status),
                )
            await db.commit()

        response = test_client.get(f"/history/test/{test_name}")
        assert response.status_code == 200
        data = response.json()
        assert data["total_runs"] == 2
        assert data["passes"] == 2
        assert data["failures"] == 0
        assert data["skipped"] == 1
        assert data["failure_rate"] == 0.0
        assert data["consecutive_failures"] == 0

    def test_history_and_ai_models_require_auth(
        self, mock_settings, temp_db_path: Path
    ) -> None:
        """Handler-level auth gates reject anonymous callers (middleware + explicit)."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            from starlette.testclient import TestClient

            from rootcoz.main import app

            with TestClient(app) as client:
                assert client.get("/history/test/some.test").status_code == 401
                assert client.get("/history/classifications").status_code == 401
                assert client.get("/api/ai-models").status_code == 401

    @pytest.mark.asyncio
    async def test_search_by_signature(self, test_client) -> None:
        """Test that /history/search returns expected structure."""
        response = test_client.get("/history/search?signature=abc123")
        assert response.status_code == 200
        data = response.json()
        assert data["signature"] == "abc123"
        assert isinstance(data.get("matches", []), list)

    @pytest.mark.asyncio
    async def test_search_by_signature_requires_param(self, test_client) -> None:
        """Test that /history/search requires signature parameter."""
        response = test_client.get("/history/search")
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_get_job_stats(self, test_client) -> None:
        """Test that /history/stats/{job_name} returns expected structure and values."""
        response = test_client.get("/history/stats/my-job")
        assert response.status_code == 200
        data = response.json()
        assert data["job_name"] == "my-job"
        # Verify default values for a job with no history
        assert data["total_builds_analyzed"] == 0
        assert data["builds_with_failures"] == 0
        assert data["overall_failure_rate"] == 0.0
        assert isinstance(data["most_common_failures"], list)
        assert data["recent_trend"] in ("stable", "improving", "worsening")

    @pytest.mark.asyncio
    async def test_history_endpoints_match_child_job_name(
        self, test_client, temp_db_path: Path
    ) -> None:
        """API endpoints match child_job_name and guard empty /history/stats/ (#715)."""
        import aiosqlite

        test_name = "tests.suite.TestChild.test_api"
        async with aiosqlite.connect(temp_db_path) as db:
            # 2 completed parent builds with child-api (1 failed, 1 passed)
            for idx, failed in enumerate([True, False]):
                jid = f"api-child-{idx}"
                await db.execute(
                    "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                    " VALUES (?, '', 'completed', ?, 'parent-api')",
                    (jid, json.dumps({"job_name": "parent-api", "failures": []})),
                )
                await db.execute(
                    "INSERT INTO test_entries"
                    " (job_id, child_job_name, child_build_number, test_name, duration, status)"
                    " VALUES (?, 'child-api', ?, ?, 1.0, ?)",
                    (jid, idx + 1, test_name, "failed" if failed else "passed"),
                )
                if failed:
                    await db.execute(
                        "INSERT INTO failure_history"
                        " (job_id, job_name, build_number, test_name, error_message,"
                        "  error_signature, classification, child_job_name, child_build_number)"
                        " VALUES (?, 'parent-api', ?, ?, 'boom', 'sig-api', 'PRODUCT BUG', 'child-api', ?)",
                        (jid, idx + 1, test_name, idx + 1),
                    )
            # Standalone build (child_job_name='') to verify /history/stats/ does not match it
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json, job_name)"
                " VALUES ('api-standalone', '', 'completed', ?, 'standalone-api')",
                (json.dumps({"job_name": "standalone-api", "failures": []}),),
            )
            await db.execute(
                "INSERT INTO failure_history"
                " (job_id, job_name, build_number, test_name, error_message,"
                "  error_signature, classification, child_job_name, child_build_number)"
                " VALUES ('api-standalone', 'standalone-api', 1, 'tests.other', 'err', 'sig-2', 'CODE ISSUE', '', 0)"
            )
            await db.commit()

        # GET /history/test/{test_name}?job_name=<child>
        resp_test = test_client.get(f"/history/test/{test_name}?job_name=child-api")
        assert resp_test.status_code == 200
        test_data = resp_test.json()
        assert test_data["failures"] == 1
        assert test_data["total_runs"] == 2
        assert test_data["passes"] == 1
        assert test_data["failure_rate"] == 0.5

        # GET /history/stats/<child>
        resp_stats = test_client.get("/history/stats/child-api")
        assert resp_stats.status_code == 200
        stats_data = resp_stats.json()
        assert stats_data["total_builds_analyzed"] == 2
        assert stats_data["builds_with_failures"] == 1
        assert stats_data["overall_failure_rate"] == 0.5

        # GET /history/stats/ (empty job_name must return 0, never match standalone rows)
        resp_empty = test_client.get("/history/stats/")
        assert resp_empty.status_code == 200
        empty_data = resp_empty.json()
        assert empty_data["total_builds_analyzed"] == 0
        assert empty_data["builds_with_failures"] == 0

        # GET /history/failures?job_name=<child> and ?search=<child>
        resp_fail_job = test_client.get("/history/failures?job_name=child-api")
        assert resp_fail_job.status_code == 200
        assert resp_fail_job.json()["total"] == 1
        assert resp_fail_job.json()["failures"][0]["child_job_name"] == "child-api"

        resp_fail_search = test_client.get("/history/failures?search=child-api")
        assert resp_fail_search.status_code == 200
        assert resp_fail_search.json()["total"] == 1
        assert resp_fail_search.json()["failures"][0]["child_job_name"] == "child-api"


class TestClassifyEndpoint:
    """Regression tests for POST /history/classify."""

    @pytest.mark.asyncio
    async def test_classify_child_job_with_zero_build_number(self, test_client):
        """Regression: job_name + child_build_number=0 must not raise and must persist."""
        resp = test_client.post(
            "/history/classify",
            json={
                "test_name": "some_test",
                "classification": "FLAKY",
                "job_name": "parent-job",
                "child_build_number": 0,
                "job_id": "job-classify-zero",
            },
        )
        assert resp.status_code == 201
        classification_id = resp.json()["id"]
        assert classification_id is not None
        assert isinstance(classification_id, int)
        assert classification_id > 0
        # Verify the wildcard scope was actually stored by reading the record back.
        import aiosqlite

        async with aiosqlite.connect(storage.DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT child_build_number FROM test_classifications WHERE id = ?",
                (classification_id,),
            )
            row = await cursor.fetchone()
        assert row is not None
        assert row["child_build_number"] == 0

    def test_classify_storage_value_error_returns_400(self, test_client, monkeypatch):
        """ValueError from storage layer surfaces as 400."""

        async def _boom(*args, **kwargs):
            raise ValueError("bad value")

        monkeypatch.setattr("rootcoz.main.storage.set_test_classification", _boom)
        resp = test_client.post(
            "/history/classify",
            json={
                "test_name": "t",
                "classification": "FLAKY",
                "job_id": "job-classify-err",
            },
        )
        assert resp.status_code == 400
        assert "bad value" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_ai_pattern_classification_preserves_human_primary_override(
        self, test_client
    ):
        """AI records its hidden pattern without replacing a human root-cause override."""
        job_id = "job-ai-pattern-with-override"
        test_name = "test_user_override"
        await storage.save_result(
            job_id,
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "",
                "failures": [
                    {
                        "test_name": test_name,
                        "error": "err",
                        "analysis": {"classification": "PRODUCT BUG"},
                    }
                ],
            },
        )
        override = test_client.put(
            f"/results/{job_id}/override-classification",
            json={"test_name": test_name, "classification": "CODE ISSUE"},
        )
        assert override.status_code == 200

        ai_token = await storage.create_session(
            "admin", is_admin=True, is_ai_session=True
        )
        response = test_client.post(
            "/history/classify",
            headers={"Authorization": f"Bearer {ai_token}"},
            json={
                "test_name": test_name,
                "classification": "FLAKY",
                "reason": "Repeated intermittent failure",
                "job_id": job_id,
                "source": "ai",
            },
        )
        assert response.status_code == 201
        assert response.json()["id"] is not None

        assert (
            await storage.get_effective_classification(job_id, test_name)
            == "CODE ISSUE"
        )
        assert await storage.get_history_classification(job_id, test_name) == ""

        async with aiosqlite.connect(storage.DB_PATH) as db:
            cursor = await db.execute(
                "SELECT classification, pattern, created_by, visible "
                "FROM test_classifications WHERE job_id = ? ORDER BY id",
                (job_id,),
            )
            classifications = await cursor.fetchall()
        assert ("CODE ISSUE", "", "admin", 1) in classifications
        assert ("", "FLAKY", "rootcoz-ai", 0) in classifications


class TestWaitForJenkinsCompletion:
    """Tests for the wait_for_jenkins_completion function."""

    @pytest.mark.asyncio
    async def test_already_completed_returns_true(self) -> None:
        """Job that is already finished returns True on first poll."""
        with patch("rootcoz.sources.jenkins_source.JenkinsClient") as mock_cls:
            mock_client = mock_cls.return_value
            mock_client.get_build_info_safe.return_value = {
                "building": False,
                "result": "SUCCESS",
            }

            from rootcoz.sources.jenkins_source import wait_for_jenkins_completion

            result, error = await wait_for_jenkins_completion(
                jenkins_url="https://jenkins.example.com",
                job_name="my-job",
                build_number=1,
                jenkins_user="user",
                jenkins_password=FAKE_JENKINS_PASSWORD,
                jenkins_ssl_verify=True,
                poll_interval_minutes=1,
                max_wait_minutes=5,
            )
            assert result is True
            assert error == ""
            mock_client.get_build_info_safe.assert_called_once_with("my-job", 1)

    @pytest.mark.asyncio
    async def test_running_then_completed(self, fake_clock: tuple) -> None:
        """Job that is running then completes returns True after polls."""
        fake_monotonic, fake_sleep = fake_clock

        with (
            patch("rootcoz.sources.jenkins_source.JenkinsClient") as mock_cls,
            patch(
                "rootcoz.sources.jenkins_source.asyncio.sleep", side_effect=fake_sleep
            ),
            patch(
                "rootcoz.sources.jenkins_source._time.monotonic",
                side_effect=fake_monotonic,
            ),
        ):
            mock_client = mock_cls.return_value
            mock_client.get_build_info_safe.side_effect = [
                {"building": True},
                {"building": True},
                {"building": False, "result": "FAILURE"},
            ]

            from rootcoz.sources.jenkins_source import wait_for_jenkins_completion

            result, error = await wait_for_jenkins_completion(
                jenkins_url="https://jenkins.example.com",
                job_name="my-job",
                build_number=42,
                jenkins_user="user",
                jenkins_password=FAKE_JENKINS_PASSWORD,
                jenkins_ssl_verify=False,
                poll_interval_minutes=2,
                max_wait_minutes=10,
            )
            assert result is True
            assert error == ""
            assert mock_client.get_build_info_safe.call_count == 3
            # Verify JenkinsClient was constructed with the passed-through config
            mock_cls.assert_called_once_with(
                url="https://jenkins.example.com",
                username="user",
                password=FAKE_JENKINS_PASSWORD,
                ssl_verify=False,
                timeout=30,
            )

    @pytest.mark.asyncio
    async def test_timeout_returns_false(self, fake_clock: tuple) -> None:
        """Job that never completes returns False after deadline."""
        fake_monotonic, fake_sleep = fake_clock

        with (
            patch("rootcoz.sources.jenkins_source.JenkinsClient") as mock_cls,
            patch(
                "rootcoz.sources.jenkins_source.asyncio.sleep", side_effect=fake_sleep
            ),
            patch(
                "rootcoz.sources.jenkins_source._time.monotonic",
                side_effect=fake_monotonic,
            ),
        ):
            mock_client = mock_cls.return_value
            mock_client.get_build_info_safe.return_value = {"building": True}

            from rootcoz.sources.jenkins_source import wait_for_jenkins_completion

            result, error = await wait_for_jenkins_completion(
                jenkins_url="https://jenkins.example.com",
                job_name="my-job",
                build_number=1,
                jenkins_user="user",
                jenkins_password=FAKE_JENKINS_PASSWORD,
                jenkins_ssl_verify=True,
                poll_interval_minutes=2,
                max_wait_minutes=6,
            )
            assert result is False
            assert "Timed out" in error
            assert "my-job" in error
            assert "6 minutes" in error
            # 6 min deadline with 2 min intervals: polls at t=0, 120, 240, 360
            # then remaining=0 breaks the loop
            assert mock_client.get_build_info_safe.call_count == 4

    @pytest.mark.asyncio
    async def test_jenkins_error_continues_polling(self, fake_clock: tuple) -> None:
        """Transient Jenkins errors do not stop polling."""
        fake_monotonic, fake_sleep = fake_clock

        with (
            patch("rootcoz.sources.jenkins_source.JenkinsClient") as mock_cls,
            patch(
                "rootcoz.sources.jenkins_source.asyncio.sleep", side_effect=fake_sleep
            ),
            patch(
                "rootcoz.sources.jenkins_source._time.monotonic",
                side_effect=fake_monotonic,
            ),
        ):
            mock_client = mock_cls.return_value
            mock_client.get_build_info_safe.side_effect = [
                OSError("connection refused"),
                {"building": False, "result": "SUCCESS"},
            ]

            from rootcoz.sources.jenkins_source import wait_for_jenkins_completion

            result, error = await wait_for_jenkins_completion(
                jenkins_url="https://jenkins.example.com",
                job_name="my-job",
                build_number=1,
                jenkins_user="user",
                jenkins_password=FAKE_JENKINS_PASSWORD,
                jenkins_ssl_verify=True,
                poll_interval_minutes=1,
                max_wait_minutes=5,
            )
            assert result is True
            assert error == ""

    @pytest.mark.asyncio
    async def test_non_transient_error_stops_polling(self) -> None:
        """Non-transient errors (e.g. bad credentials) stop polling immediately."""
        with patch("rootcoz.sources.jenkins_source.JenkinsClient") as mock_cls:
            mock_client = mock_cls.return_value
            mock_client.get_build_info_safe.side_effect = JenkinsError(
                "bad credentials", status_code=502
            )

            from rootcoz.sources.jenkins_source import wait_for_jenkins_completion

            result, error = await wait_for_jenkins_completion(
                jenkins_url="https://jenkins.example.com",
                job_name="my-job",
                build_number=1,
                jenkins_user="user",
                jenkins_password=FAKE_JENKINS_PASSWORD,
                jenkins_ssl_verify=True,
                poll_interval_minutes=1,
                max_wait_minutes=5,
            )
            assert result is False
            assert error == "Jenkins poll failed; check server logs for details"
            mock_client.get_build_info_safe.assert_called_once()

    @pytest.mark.asyncio
    async def test_job_not_found_returns_false_immediately(self) -> None:
        """NotFoundException (404) is permanent and stops polling immediately."""
        with patch("rootcoz.sources.jenkins_source.JenkinsClient") as mock_cls:
            mock_client = mock_cls.return_value
            mock_client.get_build_info_safe.side_effect = jenkins.NotFoundException(
                "job[my-job] does not exist"
            )

            from rootcoz.sources.jenkins_source import wait_for_jenkins_completion

            result, error = await wait_for_jenkins_completion(
                jenkins_url="https://jenkins.example.com",
                job_name="my-job",
                build_number=999,
                jenkins_user="user",
                jenkins_password=FAKE_JENKINS_PASSWORD,
                jenkins_ssl_verify=True,
                poll_interval_minutes=1,
                max_wait_minutes=5,
            )
            assert result is False
            assert "not found (404)" in error
            assert "my-job" in error
            assert "999" in error
            # Should stop after the first call — no retries for 404
            mock_client.get_build_info_safe.assert_called_once_with("my-job", 999)

    @pytest.mark.asyncio
    async def test_unlimited_wait_polls_until_complete(self) -> None:
        """max_wait_minutes=0 polls indefinitely until job completes."""
        with (
            patch("rootcoz.sources.jenkins_source.JenkinsClient") as mock_cls,
            patch(
                "rootcoz.sources.jenkins_source.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = mock_cls.return_value
            mock_client.get_build_info_safe.side_effect = [
                {"building": True},
                {"building": True},
                {"building": True},
                {"building": False, "result": "SUCCESS"},
            ]

            from rootcoz.sources.jenkins_source import wait_for_jenkins_completion

            result, error = await wait_for_jenkins_completion(
                jenkins_url="https://jenkins.example.com",
                job_name="my-job",
                build_number=1,
                jenkins_user="user",
                jenkins_password=FAKE_JENKINS_PASSWORD,
                jenkins_ssl_verify=True,
                poll_interval_minutes=2,
                max_wait_minutes=0,
            )
            assert result is True
            assert error == ""
            assert mock_client.get_build_info_safe.call_count == 4
            assert mock_sleep.call_count == 3
            mock_sleep.assert_called_with(120)  # 2 * 60


class TestProcessAnalysisWaiting:
    """Tests for Jenkins wait-for-completion via the shared CI source path."""

    @pytest.mark.asyncio
    async def test_wait_for_completion_true_waits(self, temp_db_path: Path) -> None:
        """When wait_for_completion=True, sets status to waiting and polls."""
        from rootcoz.main import _process_ci_source_analysis
        from rootcoz.models import UnifiedAnalyzeRequest
        from rootcoz.sources.base import CISourceResult

        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=1,
            wait_for_completion=True,
            poll_interval_minutes=1,
            max_wait_minutes=5,
            ai_provider="claude",
            ai_model="test-model",
        )
        merged = _build_wait_settings(
            jenkins_url="https://jenkins.example.com",
            jenkins_user="user",
            jenkins_password=FAKE_JENKINS_PASSWORD,
            wait_for_completion=True,
            poll_interval_minutes=1,
            max_wait_minutes=5,
        )

        statuses: list[str] = []

        async def capture_status(job_id, status, result=None):
            statuses.append(status)

        passed = CISourceResult(
            failures=[],
            skip_analysis=True,
            build_url="https://jenkins.example.com/job/my-job/1/",
            identity={"job_name": "my-job", "build_number": 1},
        )

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.sources.jenkins_source.wait_for_jenkins_completion",
                new_callable=AsyncMock,
                return_value=(True, ""),
            ) as mock_wait,
            patch(
                "rootcoz.sources.jenkins_source.JenkinsSource.fetch",
                new_callable=AsyncMock,
                return_value=passed,
            ),
            patch("rootcoz.main.update_status", side_effect=capture_status),
            patch("rootcoz.main.safe_update_progress", new_callable=AsyncMock),
            _patch_preflight(),
        ):
            await storage.init_db()
            await storage.save_result("test-id", "", "pending", {"job_name": "my-job"})
            await _process_ci_source_analysis(
                job_id="test-id",
                body=body,
                merged=merged,
                display_name="my-job",
                ai_provider="claude",
                ai_model="test-model",
                peer_ai_configs=None,
                tests_repo_url="",
                tests_repo_ref="",
                resolved_tests_repo_token="",
                additional_repos_list=[],
                base_url="",
            )
            mock_wait.assert_called_once()
            assert "waiting" in statuses
            assert "completed" in statuses

    @pytest.mark.asyncio
    async def test_wait_failure_marks_job_failed(self, temp_db_path: Path) -> None:
        """When Jenkins wait fails, job is marked failed without fetching."""
        from rootcoz.main import _process_ci_source_analysis
        from rootcoz.models import UnifiedAnalyzeRequest

        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=1,
            wait_for_completion=True,
            ai_provider="claude",
            ai_model="test-model",
        )
        merged = _build_wait_settings(
            jenkins_url="https://jenkins.example.com",
            jenkins_user="user",
            jenkins_password=FAKE_JENKINS_PASSWORD,
            wait_for_completion=True,
        )

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.sources.jenkins_source.wait_for_jenkins_completion",
                new_callable=AsyncMock,
                return_value=(False, "timed out"),
            ),
            patch(
                "rootcoz.sources.jenkins_source.JenkinsSource.fetch",
                new_callable=AsyncMock,
            ) as mock_fetch,
            patch("rootcoz.main.safe_update_progress", new_callable=AsyncMock),
        ):
            await storage.init_db()
            await storage.save_result("test-id", "", "waiting", {"job_name": "my-job"})
            await _process_ci_source_analysis(
                job_id="test-id",
                body=body,
                merged=merged,
                display_name="my-job",
                ai_provider="claude",
                ai_model="test-model",
                peer_ai_configs=None,
                tests_repo_url="",
                tests_repo_ref="",
                resolved_tests_repo_token="",
                additional_repos_list=[],
                base_url="",
            )
            mock_fetch.assert_not_called()
            row = await storage.get_result("test-id")
            assert row is not None
            assert row["status"] == "failed"
            assert "timed out" in (row["result"].get("error") or "")

    @pytest.mark.asyncio
    async def test_wait_skipped_when_disabled(self, temp_db_path: Path) -> None:
        """When wait_for_completion=False, pre_fetch wait is not invoked."""
        from rootcoz.main import _process_ci_source_analysis
        from rootcoz.models import UnifiedAnalyzeRequest
        from rootcoz.sources.base import CISourceResult

        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=1,
            wait_for_completion=False,
            ai_provider="claude",
            ai_model="test-model",
        )
        merged = _build_wait_settings(
            jenkins_url="https://jenkins.example.com",
            wait_for_completion=False,
        )
        passed = CISourceResult(
            failures=[],
            skip_analysis=True,
            build_url="https://jenkins.example.com/job/my-job/1/",
        )

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.sources.jenkins_source.wait_for_jenkins_completion",
                new_callable=AsyncMock,
            ) as mock_wait,
            patch(
                "rootcoz.sources.jenkins_source.JenkinsSource.fetch",
                new_callable=AsyncMock,
                return_value=passed,
            ),
            _patch_preflight(),
        ):
            await storage.init_db()
            await storage.save_result("test-id", "", "pending", {"job_name": "my-job"})
            await _process_ci_source_analysis(
                job_id="test-id",
                body=body,
                merged=merged,
                display_name="my-job",
                ai_provider="claude",
                ai_model="test-model",
                peer_ai_configs=None,
                tests_repo_url="",
                tests_repo_ref="",
                resolved_tests_repo_token="",
                additional_repos_list=[],
                base_url="",
            )
            mock_wait.assert_not_called()


class TestBuildRequestParams:
    """Tests for _build_jenkins_request_params helper."""

    def test_serializes_all_fields(self, mock_settings) -> None:
        """All expected fields are present in the returned dict."""
        from rootcoz.models import AnalyzeRequest

        body = AnalyzeRequest(
            job_name="my-job",
            build_number=1,
            ai_provider="gemini",
            ai_model="gemini-pro",
        )
        settings = Settings()
        params = _build_jenkins_request_params(body, settings, "gemini", "gemini-pro")
        assert params["ai_provider"] == "gemini"
        assert params["ai_model"] == "gemini-pro"
        assert "base_url" not in params
        assert params["jenkins_url"] == settings.jenkins_url
        assert params["wait_for_completion"] == settings.wait_for_completion
        # SecretStr fields should be plain strings
        assert isinstance(params["jira_api_token"], str)
        assert isinstance(params["github_token"], str)

    def test_secrets_are_encrypted(self, mock_settings) -> None:
        """SecretStr values are encrypted, not stored as plaintext."""
        from pydantic import SecretStr

        from rootcoz.encryption import _ENCRYPTED_PREFIX, SENSITIVE_KEYS
        from rootcoz.models import AnalyzeRequest

        body = AnalyzeRequest(
            job_name="j",
            build_number=1,
            github_token=FAKE_GITHUB_TOKEN,
        )
        settings = Settings()
        merged_data = settings.model_dump(mode="python")
        merged_data["github_token"] = SecretStr(FAKE_GITHUB_TOKEN)
        merged = Settings.model_validate(merged_data)
        params = _build_jenkins_request_params(body, merged, "", "")
        # Sensitive fields must carry the encryption prefix
        for key in SENSITIVE_KEYS:
            if params.get(key):
                assert params[key].startswith(_ENCRYPTED_PREFIX)
        # Specifically, the github_token must NOT be plaintext
        assert params["github_token"] != FAKE_GITHUB_TOKEN
        assert params["github_token"].startswith(_ENCRYPTED_PREFIX)

    def test_build_params_persists_labels(self, mock_settings) -> None:
        """labels are persisted in request_params."""
        from rootcoz.config import get_settings
        from rootcoz.main import _merge_settings
        from rootcoz.models import AnalyzeRequest

        settings = get_settings()
        body = AnalyzeRequest(
            job_name="my-job",
            build_number=42,
            ai_provider="claude",
            ai_model="opus",
            labels=["Nightly", "CNV"],
        )
        merged = _merge_settings(body, settings)
        params = _build_jenkins_request_params(body, merged, "claude", "opus")
        assert params.get("labels") == ["Nightly", "CNV"]


class TestMergeSettingsJiraServerMode:
    """Jira credentials are Server Settings only — requests cannot touch them.

    Covers the removal of per-request Jira credentials: the request body has
    no Jira credential fields, and the server-selected ``jira_auth_mode`` and
    credentials always win.
    """

    @staticmethod
    def _server_settings(**overrides: Any) -> Settings:
        base: dict[str, Any] = {
            "jira_server_url": "https://jira.example.com",
            "jira_pat": "server-pat",
            "jira_oauth_client_secret": SecretStr("server-oauth"),
        }
        base.update(overrides)
        return Settings(**base)

    @pytest.mark.parametrize("server_mode", ["", "basic", "pat", "oauth"])
    def test_no_request_creds_keep_server_mode(
        self, mock_settings, server_mode
    ) -> None:
        """Without request credentials the server mode is untouched."""
        from rootcoz.main import _merge_settings
        from rootcoz.models import AnalyzeRequest

        settings = self._server_settings(jira_auth_mode=server_mode)
        merged = _merge_settings(AnalyzeRequest(job_name="j", build_number=1), settings)
        assert merged.jira_auth_mode == (server_mode or None)

    @pytest.mark.parametrize(
        "cred_field",
        ["jira_email", "jira_api_token", "jira_pat", "jira_oauth_client_secret"],
    )
    def test_request_models_have_no_jira_credential_fields(
        self, cred_field: str
    ) -> None:
        """The request models no longer define Jira credential fields."""
        from rootcoz.models import AnalyzeRequest, UnifiedAnalyzeRequest

        for model in (AnalyzeRequest, UnifiedAnalyzeRequest):
            assert cred_field not in model.model_fields

    def test_request_payload_jira_creds_are_ignored(self, mock_settings) -> None:
        """Extra Jira credential keys in a payload cannot influence settings."""
        from rootcoz.models import AnalyzeRequest

        # Pydantic ignores unknown fields, so a legacy client still sending
        # Jira credentials gets them silently dropped — never applied.
        body = AnalyzeRequest.model_validate(
            {
                "job_name": "j",
                "build_number": 1,
                "jira_email": "req@example.com",
                "jira_api_token": "req-tok",
                "jira_pat": "req-pat",
                "jira_oauth_client_secret": "req-oauth",  # pragma: allowlist secret
            }
        )
        settings = self._server_settings(jira_auth_mode="basic")
        from rootcoz.main import _merge_settings

        merged = _merge_settings(body, settings)
        assert merged.jira_auth_mode == "basic"
        assert not merged.jira_email
        assert merged.jira_api_token is None
        assert merged.jira_pat.get_secret_value() == "server-pat"
        assert merged.jira_oauth_client_secret.get_secret_value() == "server-oauth"


class TestMergeSettingsJenkinsOriginCredentials:
    """Server Jenkins credentials must never be paired with a cross-origin jenkins_url."""

    def test_cross_origin_jenkins_url_clears_inherited_credentials(
        self, mock_settings
    ) -> None:
        from rootcoz.config import Settings
        from rootcoz.main import _merge_settings
        from rootcoz.models import UnifiedAnalyzeRequest

        settings = Settings(
            _env_file=None,
            jenkins_url="https://jenkins.corp.example.com",
            jenkins_user="ci-bot",
            jenkins_password="server-jenkins-secret",  # pragma: allowlist secret
        )
        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=42,
            jenkins_url="https://other-jenkins.example.org",
        )
        merged = _merge_settings(body, settings)
        assert merged.jenkins_url == "https://other-jenkins.example.org"
        assert merged.jenkins_user == ""
        assert merged.jenkins_password == ""

    def test_same_origin_jenkins_url_preserves_inherited_credentials(
        self, mock_settings
    ) -> None:
        from rootcoz.config import Settings
        from rootcoz.main import _merge_settings
        from rootcoz.models import UnifiedAnalyzeRequest

        settings = Settings(
            _env_file=None,
            jenkins_url="https://jenkins.corp.example.com",
            jenkins_user="ci-bot",
            jenkins_password="server-jenkins-secret",  # pragma: allowlist secret
        )
        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=42,
            jenkins_url="https://jenkins.corp.example.com/jenkins",
        )
        merged = _merge_settings(body, settings)
        assert merged.jenkins_url == "https://jenkins.corp.example.com/jenkins"
        assert merged.jenkins_user == "ci-bot"
        expected_pw = "server-jenkins-secret"  # pragma: allowlist secret
        assert merged.jenkins_password == expected_pw

    def test_cross_origin_jenkins_url_keeps_explicit_caller_credentials(
        self, mock_settings
    ) -> None:
        from rootcoz.config import Settings
        from rootcoz.main import _merge_settings
        from rootcoz.models import UnifiedAnalyzeRequest

        settings = Settings(
            _env_file=None,
            jenkins_url="https://jenkins.corp.example.com",
            jenkins_user="ci-bot",
            jenkins_password="server-jenkins-secret",  # pragma: allowlist secret
        )
        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=42,
            jenkins_url="https://other-jenkins.example.org",
            jenkins_user="caller-user",
            jenkins_password="caller-token",  # pragma: allowlist secret
        )
        merged = _merge_settings(body, settings)
        assert merged.jenkins_url == "https://other-jenkins.example.org"
        assert merged.jenkins_user == "caller-user"
        assert merged.jenkins_password == "caller-token"  # pragma: allowlist secret

    def test_unset_server_jenkins_url_does_not_leak_stray_credentials(
        self, mock_settings
    ) -> None:
        from rootcoz.config import Settings
        from rootcoz.main import _merge_settings
        from rootcoz.models import UnifiedAnalyzeRequest

        settings = Settings(
            _env_file=None,
            jenkins_url="",
            jenkins_user="stray-bot",
            jenkins_password="stray-secret",  # pragma: allowlist secret
        )
        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=42,
            jenkins_url="https://other-jenkins.example.org",
        )
        merged = _merge_settings(body, settings)
        assert merged.jenkins_url == "https://other-jenkins.example.org"
        assert merged.jenkins_user == ""
        assert merged.jenkins_password == ""


class TestReconstructFromParams:
    """Tests for _reconstruct_from_params helper."""

    def test_reconstructs_body_and_settings(self, mock_settings) -> None:
        """AnalyzeRequest and Settings are reconstructed from stored params.

        Uses _build_jenkins_request_params to produce the persisted payload, validating
        the round-trip serializer/encryption contract.
        """
        from rootcoz.config import get_settings
        from rootcoz.main import (
            _merge_settings,
            _reconstruct_from_params,
        )
        from rootcoz.models import AnalyzeRequest

        settings = get_settings()
        body_in = AnalyzeRequest(
            job_name="my-job",
            build_number=42,
            tests_repo_url="https://github.com/org/repo",
            ai_provider="claude",
            ai_model="opus",
            wait_for_completion=True,
            poll_interval_minutes=5,
            max_wait_minutes=60,
            enable_jira=False,
        )
        merged_in = _merge_settings(body_in, settings)
        request_params = _build_jenkins_request_params(
            body_in, merged_in, "claude", "opus"
        )
        result_data = {
            "job_name": "my-job",
            "build_number": 42,
            "request_params": request_params,
        }
        body, merged = _reconstruct_from_params(result_data)
        assert body.job_name == "my-job"
        assert body.build_number == 42
        assert str(body.tests_repo_url) == "https://github.com/org/repo"
        assert body.ai_provider == "claude"
        assert body.ai_model == "opus"
        assert merged.wait_for_completion is True
        assert merged.poll_interval_minutes == 5
        assert merged.max_wait_minutes == 60
        assert merged.jenkins_ssl_verify is True  # from settings default

    def test_missing_optional_fields_use_defaults(self, mock_settings) -> None:
        """Minimal request_params still produce valid objects."""
        from rootcoz.main import _reconstruct_from_params

        result_data = {
            "job_name": "j",
            "build_number": 1,
            "request_params": {
                "ai_provider": "gemini",
                "ai_model": "m",
            },
        }
        body, merged = _reconstruct_from_params(result_data)
        assert body.job_name == "j"
        assert merged.jenkins_url  # Falls back to env default

    def test_reconstruct_rehydrates_tests_repo_ref(self, mock_settings) -> None:
        """tests_repo_ref is recomposed with tests_repo_url during reconstruction."""
        from rootcoz.main import _reconstruct_from_params

        result_data = {
            "job_name": "j",
            "build_number": 1,
            "request_params": {
                "ai_provider": "claude",
                "ai_model": "m",
                "tests_repo_url": "https://github.com/org/repo",
                "tests_repo_ref": "feature/bar",
            },
        }
        body, merged = _reconstruct_from_params(result_data)
        # Body should have the recomposed url:ref format
        assert body.tests_repo_url == "https://github.com/org/repo:feature/bar"
        # Settings should also have the recomposed format
        assert merged.tests_repo_url == "https://github.com/org/repo:feature/bar"

    def test_reconstruct_preserves_labels(self, mock_settings) -> None:
        """labels survive persist → reconstruct round-trip."""
        from rootcoz.main import _reconstruct_from_params

        result_data = {
            "job_name": "j",
            "build_number": 1,
            "request_params": {
                "ai_provider": "claude",
                "ai_model": "m",
                "labels": ["Nightly", "CNV"],
            },
        }
        body, _ = _reconstruct_from_params(result_data)
        assert body.labels == ["Nightly", "CNV"]

    def test_reconstruct_defaults_empty_labels(self, mock_settings) -> None:
        """Missing labels in params defaults to empty list."""
        from rootcoz.main import _reconstruct_from_params

        result_data = {
            "job_name": "j",
            "build_number": 1,
            "request_params": {
                "ai_provider": "claude",
                "ai_model": "m",
            },
        }
        body, _ = _reconstruct_from_params(result_data)
        assert body.labels == []

    def test_reconstruct_reads_legacy_metadata_labels(self, mock_settings) -> None:
        """Legacy request_params with metadata_labels key are read correctly."""
        from rootcoz.main import _reconstruct_from_params

        result_data = {
            "job_name": "j",
            "build_number": 1,
            "request_params": {
                "ai_provider": "claude",
                "ai_model": "m",
                "metadata_labels": ["Nightly", "CNV"],
            },
        }
        body, _ = _reconstruct_from_params(result_data)
        assert body.labels == ["Nightly", "CNV"]

    def test_copy_analysis_settings_legacy_metadata_labels(self, mock_settings) -> None:
        """Old params with metadata_labels are copied as labels for re-analyze."""
        from rootcoz.main import _copy_analysis_settings

        unified_fields: dict = {}
        _copy_analysis_settings(
            {"metadata_labels": ["Nightly", "CNV"]},
            unified_fields,
        )
        assert unified_fields["labels"] == ["Nightly", "CNV"]


class TestResumeWaitingJobs:
    """Tests for _resume_waiting_jobs helper."""

    @pytest.mark.parametrize("failure", ["missing_submitter", "invalid_peer"])
    async def test_validation_failure_does_not_block_next_job(
        self, failure, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """Fail only the invalid waiting job; retain grants for the next one."""
        from fastapi import HTTPException

        from rootcoz.config import get_settings
        from rootcoz.main import _resume_waiting_jobs
        from rootcoz.models import AnalyzeRequest

        grant = AsyncMock(return_value=True)
        monkeypatch.setattr(storage, "can_user_use_server_providers", grant)
        monkeypatch.setattr(
            storage, "get_user_ai_credentials", AsyncMock(return_value={})
        )
        body = AnalyzeRequest(
            job_name="my-job", build_number=1, ai_provider="gemini", ai_model="m"
        )
        params = _build_jenkins_request_params(body, get_settings(), "gemini", "m")
        params["submitted_by"] = "admin"
        first_params = dict(params)
        if failure == "missing_submitter":
            first_params.pop("submitted_by")
        jobs = [
            {
                "job_id": job_id,
                "result_data": {
                    "job_name": "my-job",
                    "build_number": 1,
                    "request_params": request_params,
                },
            }
            for job_id, request_params in (("bad", first_params), ("good", params))
        ]
        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
            ) as process,
        ):
            await storage.init_db()
            for job in jobs:
                await storage.save_result(
                    job["job_id"], "http://j/1", "waiting", job["result_data"]
                )
            if failure == "invalid_peer":
                monkeypatch.setattr(
                    "rootcoz.main._validate_peer_configs",
                    AsyncMock(
                        side_effect=[HTTPException(422, "Invalid peer model"), None]
                    ),
                )
            await _resume_waiting_jobs(jobs)
            await asyncio.sleep(0)
            bad = await storage.get_result("bad")
            assert bad["status"] == "failed"
            assert "request_params" in bad["result"]
            assert (
                "grant" if failure == "missing_submitter" else "Invalid peer model"
            ) in bad["result"]["error"]
            process.assert_called_once()
            assert process.call_args.kwargs["job_id"] == "good"
            assert (await storage.get_result("good"))["status"] == "waiting"
            assert grant.await_count >= 1
            assert all(call.args == ("admin",) for call in grant.await_args_list)

    async def test_resume_validation_error_does_not_leak_exception(
        self, mock_settings, monkeypatch, caplog
    ) -> None:
        from rootcoz.config import get_settings
        from rootcoz.main import _resume_waiting_jobs
        from rootcoz.models import AnalyzeRequest

        body = AnalyzeRequest(
            job_name="my-job", build_number=1, ai_provider="gemini", ai_model="m"
        )
        params = _build_jenkins_request_params(body, get_settings(), "gemini", "m")
        params["submitted_by"] = "admin"
        result_data = {"job_name": "my-job", "request_params": params}
        monkeypatch.setattr(
            "rootcoz.main._validate_peer_configs",
            AsyncMock(side_effect=RuntimeError("secret-api-key")),
        )
        with (
            capture_main_logs(caplog, logging.WARNING),
            patch.object(storage, "get_result", AsyncMock(return_value=None)),
            patch.object(storage, "update_status", new_callable=AsyncMock) as update,
            patch(
                "rootcoz.main._resolve_ai_config_allow_defer", new_callable=AsyncMock
            ),
        ):
            await _resume_waiting_jobs([{"job_id": "bad", "result_data": result_data}])
        assert update.await_args.args[1] == "failed"
        assert "secret-api-key" not in update.await_args.args[2]["error"]
        # Positive control: the failure was logged, so the absence below is real.
        assert "Cannot resume waiting job bad" in caplog.text
        assert "secret-api-key" not in caplog.text

    async def test_resumes_valid_waiting_job(self, mock_settings, monkeypatch) -> None:
        """A waiting job with valid request_params spawns a background task."""
        monkeypatch.setattr(
            storage, "can_user_use_server_providers", AsyncMock(return_value=True)
        )
        from rootcoz.config import get_settings
        from rootcoz.main import _resume_waiting_jobs
        from rootcoz.models import AnalyzeRequest

        settings = get_settings()
        body_in = AnalyzeRequest(
            job_name="my-job",
            build_number=10,
            tests_repo_url="https://github.com/org/repo",
            ai_provider="gemini",
            ai_model="m",
            wait_for_completion=True,
            poll_interval_minutes=2,
            max_wait_minutes=0,
        )
        request_params = _build_jenkins_request_params(body_in, settings, "gemini", "m")
        request_params["submitted_by"] = "admin"
        monkeypatch.setattr(
            storage, "get_user_ai_credentials", AsyncMock(return_value={})
        )
        waiting_jobs = [
            {
                "job_id": "w-1",
                "result_data": {
                    "job_name": "my-job",
                    "build_number": 10,
                    "request_params": request_params,
                },
            }
        ]
        with (
            patch(
                "rootcoz.main._process_ci_source_analysis",
                new_callable=AsyncMock,
            ) as mock_process,
            patch(
                "rootcoz.main.storage.get_result",
                new_callable=AsyncMock,
                return_value={"status": "waiting"},
            ),
            patch(
                "rootcoz.main.storage.get_result_metadata",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await _resume_waiting_jobs(waiting_jobs)
            # asyncio.create_task wraps the coroutine; give it a tick to start
            import asyncio

            await asyncio.sleep(0)
            mock_process.assert_called_once()
            call_kwargs = mock_process.call_args.kwargs
            assert call_kwargs["job_id"] == "w-1"
            resumed_body = call_kwargs["body"]
            assert str(resumed_body.tests_repo_url) == "https://github.com/org/repo"

    async def test_marks_failed_when_no_request_params(
        self, mock_settings, temp_db_path: Path
    ) -> None:
        """Waiting job without request_params is marked as failed."""
        from rootcoz.main import _resume_waiting_jobs

        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                "w-old", "http://j/1", "waiting", {"job_name": "j", "build_number": 1}
            )

            waiting_jobs = [
                {
                    "job_id": "w-old",
                    "result_data": {"job_name": "j", "build_number": 1},
                }
            ]
            await _resume_waiting_jobs(waiting_jobs)

            result = await storage.get_result("w-old")
            assert result["status"] == "failed"
            assert "no request_params" in result["result"]["error"]

    async def test_a_legacy_duplicate_setting_fails_only_that_job(
        self, mock_settings, monkeypatch, temp_db_path: Path
    ) -> None:
        """#402: a resume inherits the stored setting, so the duplicate refuses.

        There is no client to answer on startup, so the refusal the analysis
        path turns into a 422 is the job's failure — and the next waiting job
        still resumes, instead of the raise ending the whole resume loop.
        """
        monkeypatch.setattr(
            storage, "can_user_use_server_providers", AsyncMock(return_value=True)
        )
        from rootcoz.config import get_settings, update_db_settings_cache
        from rootcoz.main import _resume_waiting_jobs
        from rootcoz.models import AnalyzeRequest

        body = AnalyzeRequest(
            job_name="my-job", build_number=1, ai_provider="gemini", ai_model="m"
        )
        params = _build_jenkins_request_params(body, get_settings(), "gemini", "m")
        params["submitted_by"] = "admin"
        inherited = dict(params, additional_repos=None)
        explicit = dict(params, additional_repos=[])
        jobs = [
            {
                "job_id": job_id,
                "result_data": {
                    "job_name": "my-job",
                    "build_number": 1,
                    "request_params": request_params,
                },
            }
            for job_id, request_params in (
                ("dup", inherited),
                ("next", explicit),
            )
        ]
        update_db_settings_cache(
            {
                "additional_repos": (
                    "shared-infra:https://example.com/a/shared-infra,"
                    "shared-infra:https://example.com/b/shared-infra"
                )
            }
        )
        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
            ) as process,
        ):
            await storage.init_db()
            for job in jobs:
                await storage.save_result(
                    job["job_id"], "http://j/1", "waiting", job["result_data"]
                )
            await _resume_waiting_jobs(jobs)
            await asyncio.sleep(0)
            failed = await storage.get_result("dup")
            assert failed["status"] == "failed"
            assert (
                "Duplicate additional repo names: shared-infra"
                in failed["result"]["error"]
            )
            assert process.call_args.kwargs["job_id"] == "next"


class TestResumableQueueAfterRestart:
    """``pending`` resumed at startup: as a queue wait, as ingest, or as an analyse."""

    @staticmethod
    def _jenkins_params(monkeypatch, *, wait_started_at: float | None = None) -> dict:
        monkeypatch.setattr(
            storage, "can_user_use_server_providers", AsyncMock(return_value=True)
        )
        monkeypatch.setattr(
            storage, "get_user_ai_credentials", AsyncMock(return_value={})
        )
        from rootcoz.config import get_settings
        from rootcoz.models import AnalyzeRequest

        body = AnalyzeRequest(
            job_name="my-job",
            build_number=1,
            ai_provider="gemini",
            ai_model="m",
            wait_for_completion=True,
            max_wait_minutes=1,
        )
        params = _build_jenkins_request_params(body, get_settings(), "gemini", "m")
        params["submitted_by"] = "admin"
        params["max_wait_minutes"] = 1
        if wait_started_at is not None:
            params["wait_started_at"] = wait_started_at
        return params

    @pytest.mark.parametrize("status", ["pending", "waiting"])
    async def test_only_a_waiting_job_is_timed_out_by_a_passed_deadline(
        self, status, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """T14c: a queued job's Jenkins deadline already served its purpose."""
        import time as _time

        from rootcoz.main import _resume_waiting_jobs

        params = self._jenkins_params(
            monkeypatch, wait_started_at=_time.time() - 3 * 60 * 60
        )
        job = {
            "job_id": "resumed",
            "result_data": {
                "job_name": "my-job",
                "build_number": 1,
                "request_params": params,
            },
            "status": status,
            "analysis_state": "analyzed",
            "analysis_started_at": "2026-01-01 10:00:00",
        }
        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
            ) as process,
        ):
            await storage.init_db()
            await storage.save_result(
                "resumed", "http://j/1", status, job["result_data"]
            )
            await _resume_waiting_jobs([job])
            await asyncio.sleep(0)
            if status == "pending":
                process.assert_called_once()
                assert (await storage.get_result("resumed"))["status"] == status
            else:
                process.assert_not_called()
                failed = await storage.get_result("resumed")
                assert failed["status"] == "failed"
                assert "Timed out" in failed["result"]["error"]

    async def test_an_interrupted_ingest_resumes_as_ingest_without_ai(
        self, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """T14d: ``/submit`` may run with no AI configured, so resume must not need it."""
        from rootcoz.main import _resume_waiting_jobs

        params = self._jenkins_params(monkeypatch)
        result_data = {
            "job_name": "my-job",
            "build_number": 1,
            "analysis_state": "submitted",
            "request_params": params,
        }
        job = {
            "job_id": "ingest",
            "result_data": result_data,
            "status": "pending",
            "analysis_state": "submitted",
            "analysis_started_at": None,
        }
        resolve = AsyncMock(side_effect=AssertionError("AI must not be resolved"))
        peers = AsyncMock(side_effect=AssertionError("peers must not be resolved"))
        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
            ) as process,
            patch("rootcoz.main._resolve_ai_config_allow_defer", resolve),
            patch("rootcoz.main._validate_peer_configs", peers),
        ):
            await storage.init_db()
            await storage.save_result("ingest", "http://j/1", "pending", result_data)
            await _resume_waiting_jobs([job])
            await asyncio.sleep(0)

        kwargs = process.call_args.kwargs
        assert kwargs["ingest_only"] is True
        assert (kwargs["ai_provider"], kwargs["ai_model"]) == ("", "")
        assert kwargs["peer_ai_configs"] is None
        assert resolve.await_count == 0
        assert peers.await_count == 0

    async def test_a_claimed_in_place_analyse_resumes_as_an_analysis(
        self, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """T14e: ``analysis_started_at`` is what tells the claim from an ingest."""
        from rootcoz.main import _resume_waiting_jobs

        params = self._jenkins_params(monkeypatch)
        result_data = {
            "job_name": "my-job",
            "build_number": 1,
            "analysis_state": "submitted",
            "request_params": params,
        }
        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
            ) as process,
            patch(
                "rootcoz.main._resolve_ai_config_allow_defer",
                AsyncMock(return_value=("gemini", "m")),
            ),
            patch("rootcoz.main._validate_peer_configs", AsyncMock(return_value=None)),
        ):
            await storage.init_db()
            await storage.save_result("claimed", "http://j/1", "completed", result_data)
            claim = await storage.claim_submitted_job_for_analyze("claimed")
            assert claim is not None
            row = await storage.get_result("claimed")
            # The stored row is what the boot reads, so build the entry from it.
            cursor = await storage.mark_stale_results_failed()
            resumable, _recovered = cursor
            assert [job["job_id"] for job in resumable] == ["claimed"]
            assert resumable[0]["analysis_started_at"] is not None
            await _resume_waiting_jobs(resumable)
            await asyncio.sleep(0)

        assert process.call_args.kwargs["ingest_only"] is False
        assert row["status"] == "pending"


class TestLifespanResumesWaitingJobs:
    """Tests for waiting job resumption during lifespan startup."""

    @staticmethod
    def _prepopulate_db(
        db_path: Path, rows: list[tuple[str, str, str, str | None]]
    ) -> None:
        """Pre-populate the DB synchronously before lifespan runs.

        Uses the production ``storage.init_db()`` to create the schema so
        tests stay in sync with real startup behaviour, then inserts seed
        rows via plain sqlite3.

        Args:
            db_path: Path to the SQLite database file.
            rows: List of (job_id, jenkins_url, status, result_json) tuples.
        """
        import asyncio
        import sqlite3

        with patch.object(storage, "DB_PATH", db_path):
            asyncio.run(storage.init_db())

        conn = sqlite3.connect(str(db_path))
        for job_id, jenkins_url, status, result_json in rows:
            conn.execute(
                "INSERT INTO results (job_id, build_url, status, result_json) VALUES (?, ?, ?, ?)",
                (job_id, jenkins_url, status, result_json),
            )
        conn.commit()
        conn.close()

    def test_lifespan_resumes_waiting_jobs(
        self, mock_settings, temp_db_path: Path, monkeypatch
    ) -> None:
        """Waiting jobs are resumed (not failed) when the app starts."""
        monkeypatch.setattr(
            storage, "can_user_use_server_providers", AsyncMock(return_value=True)
        )
        import json

        from rootcoz.config import get_settings
        from rootcoz.models import AnalyzeRequest

        settings = get_settings()
        body_in = AnalyzeRequest(
            job_name="my-job",
            build_number=5,
            ai_provider="gemini",
            ai_model="m",
            wait_for_completion=True,
            poll_interval_minutes=2,
            max_wait_minutes=0,
        )
        request_params = _build_jenkins_request_params(body_in, settings, "gemini", "m")
        request_params["submitted_by"] = "admin"
        result_data = json.dumps(
            {
                "job_name": "my-job",
                "build_number": 5,
                "request_params": request_params,
            }
        )
        self._prepopulate_db(
            temp_db_path,
            [
                ("resume-1", "http://j/1", "waiting", result_data),
            ],
        )

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.main._process_ci_source_analysis",
                new_callable=AsyncMock,
            ) as mock_process,
        ):
            import threading

            called_event = threading.Event()
            original_side_effect = mock_process.side_effect

            async def _signal_and_call(*args, **kwargs):
                called_event.set()
                if original_side_effect:
                    return await original_side_effect(*args, **kwargs)

            mock_process.side_effect = _signal_and_call
            # Patch away the startup delay so the deferred task runs immediately
            with patch("rootcoz.main.asyncio.sleep", new_callable=AsyncMock):
                from starlette.testclient import TestClient

                from rootcoz.main import app

                with TestClient(app):
                    called_event.wait(timeout=5)
                # The process_analysis_with_id should have been called via create_task
                assert mock_process.called
            # Verify the waiting row was NOT flipped to failed during startup
            import sqlite3

            conn = sqlite3.connect(str(temp_db_path))
            status = conn.execute(
                "SELECT status FROM results WHERE job_id = 'resume-1'"
            ).fetchone()[0]
            conn.close()
            assert status == "waiting"

    def test_lifespan_marks_pending_running_as_failed(
        self, mock_settings, temp_db_path: Path
    ) -> None:
        """Pending and running jobs are marked failed; waiting jobs are not."""
        import sqlite3

        self._prepopulate_db(
            temp_db_path,
            [
                ("p1", "http://j/1", "pending", None),
                ("r1", "http://j/2", "running", None),
            ],
        )

        with patch.object(storage, "DB_PATH", temp_db_path):
            from starlette.testclient import TestClient

            from rootcoz.main import app

            with TestClient(app):
                pass

            # Pending and running should be failed
            conn = sqlite3.connect(str(temp_db_path))
            conn.row_factory = sqlite3.Row
            p1 = conn.execute(
                "SELECT status FROM results WHERE job_id = 'p1'"
            ).fetchone()
            r1 = conn.execute(
                "SELECT status FROM results WHERE job_id = 'r1'"
            ).fetchone()
            conn.close()
            assert p1["status"] == "failed"
            assert r1["status"] == "failed"


async def _seed_job_row(job_id: str) -> None:
    """A stored job row: the reachability evidence the chat sweep trusts."""
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO results (job_id, status) VALUES (?, 'completed')", (job_id,)
        )
        await db.commit()


def _seed_tree(path: Path, *, entry: str = "x.txt") -> Path:
    """A tree this process did not create, holding a file.

    Backdated because ``_is_leftover`` compares against the import-time
    ``_PROCESS_STARTED_AT``, and holding a file because a tree made only of empty
    directories logs its reaper step at DEBUG with no bytes to report.
    """
    path.mkdir(parents=True)
    (path / entry).write_text("x", encoding="utf-8")
    os.utime(path, (1, 1))
    return path


class TestStartupWorkspaceReclaim:
    """Startup is the one moment no builder can still own a workspace (#424)."""

    async def test_workspace_reclaim_handles_abandoned_fresh_marked_symlinks_missing_and_stuck(
        self, _no_host_temp_root, initialized_db, monkeypatch, caplog
    ) -> None:
        from rootcoz import main as main_mod
        from rootcoz.temp_paths import DeleteResult, delete_marker

        base = _no_host_temp_root
        # 1. Missing base directory is silent (no warning)
        with capture_main_logs(caplog, level=logging.DEBUG):
            assert await main_mod._reclaim_abandoned_workspaces() == 0
            main_mod.logger.debug("capture control reached caplog")
        assert "capture control reached caplog" in caplog.text
        assert "abandoned workspaces stay on disk" not in caplog.text

        # 2. Abandoned workspace + graph + marked base child reclaimed; fresh & symlink kept
        abandoned = base / "workspace-abandoned"
        (abandoned / "tests-repo" / ".git").mkdir(parents=True)
        (abandoned / "tests-repo" / "file.py").write_text("x")
        graph = base / ".workspace-abandoned.rootcoz-graft"
        (graph / "tests-repo" / "graph").mkdir(parents=True)

        marked = base / "leftover-marked"
        (marked / "alice" / "repo" / ".git").mkdir(parents=True)
        marker = delete_marker(marked)
        marker.write_text("", encoding="utf-8")

        live_ws = base / "workspace-live"
        (live_ws / "tests-repo").mkdir(parents=True)

        chat = base.parent / "rootcoz-chat-job-1" / "alice"
        chat.mkdir(parents=True)
        chat_graph = base.parent / "rootcoz-chat-job-1" / ".alice.rootcoz-graft"
        (chat_graph / "alice" / "graph").mkdir(parents=True)
        link = base / "workspace-fake"
        link.symlink_to(chat)

        for stale in (abandoned, graph, marked, marker, chat_graph):
            os.utime(stale, (1, 1))
        os.utime(link, (1, 1), follow_symlinks=False)
        await _seed_job_row("job-1")

        assert await main_mod._reclaim_abandoned_workspaces({"job-1"}) == 2
        assert not abandoned.exists() and not graph.exists() and not marked.exists()
        assert (
            live_ws.exists()
            and chat.exists()
            and chat_graph.exists()
            and link.is_symlink()
        )

        # 3. Incomplete delete (failed=1) reports 0 reclaimed
        stuck = base / "workspace-stuck"
        stuck.mkdir(parents=True)
        os.utime(stuck, (1, 1))
        monkeypatch.setattr(
            main_mod, "delete_tree", lambda _p: DeleteResult(0, 0, failed=1)
        )
        assert await main_mod._reclaim_abandoned_workspaces() == 0 and stuck.exists()

    async def test_extract_dirs_reclaim_bystanders_links_and_unresolvable_root(
        self, _no_host_temp_root, tmp_path, initialized_db, monkeypatch, caplog
    ) -> None:
        from rootcoz import main as main_mod
        from rootcoz.engine import chat as chat_mod

        base = _no_host_temp_root
        await _seed_job_row("live")

        # 1. All 3 extract prefixes go from their mapped roots; bystanders & fresh stay
        _seed_tree(base / "jenkins-artifacts-abc12345")
        _seed_tree(base / "artifacts-def67890")
        (base / "bystander").mkdir()
        _seed_tree(tmp_path / "prow-artifacts-abc12345")
        (tmp_path / "bystander").mkdir()
        _seed_tree(tmp_path / "jenkins-artifacts-not-mine")
        _seed_tree(tmp_path / "artifacts-not-mine")
        _seed_tree(tmp_path / "rootcoz-locks-1000", entry="x.lock")
        fresh = base / "artifacts-fresh"
        fresh.mkdir(parents=True)
        (fresh / "x.txt").write_text("x")

        # Live chat linked extract stays; dead chat & its linked extract both go
        live_chat = tmp_path / "rootcoz-chat-live" / "alice"
        live_chat.mkdir(parents=True)
        live_extract = _seed_tree(base / "artifacts-live")
        (live_chat / "build-artifacts").symlink_to(live_extract)

        dead_chat = tmp_path / "rootcoz-chat-dead" / "alice"
        dead_chat.mkdir(parents=True)
        dead_extract = _seed_tree(base / "artifacts-dead")
        (dead_chat / "build-artifacts").symlink_to(dead_extract)
        os.utime(tmp_path / "rootcoz-chat-dead", (1, 1))

        with capture_main_logs(caplog, level=logging.DEBUG):
            assert await main_mod._reclaim_abandoned_workspaces({"live"}) == 5

        assert not (base / "jenkins-artifacts-abc12345").exists()
        assert not (base / "artifacts-def67890").exists()
        assert not (tmp_path / "prow-artifacts-abc12345").exists()
        assert not (tmp_path / "rootcoz-chat-dead").exists()
        assert not dead_extract.exists()
        for kept in (
            base / "bystander",
            tmp_path / "bystander",
            tmp_path / "jenkins-artifacts-not-mine",
            tmp_path / "artifacts-not-mine",
            tmp_path / "rootcoz-locks-1000",
            fresh,
            live_extract,
        ):
            assert kept.exists(), kept

        # 2. Unresolvable chat root deletes no extract
        orphan = _seed_tree(base / "artifacts-orphan")
        monkeypatch.setattr(
            chat_mod,
            "chat_workspace_root",
            lambda: (_ for _ in ()).throw(OSError("no root")),
        )
        with capture_main_logs(caplog, level=logging.DEBUG):
            assert await main_mod._reclaim_abandoned_workspaces({"live"}) == 0
        assert (
            orphan.exists() and "cannot resolve the chat workspace root" in caplog.text
        )

    async def test_chat_workspaces_deleted_live_admin_fresh_and_marked(
        self, _no_host_temp_root, tmp_path, initialized_db
    ) -> None:
        from rootcoz import main as main_mod
        from rootcoz.temp_paths import delete_marker

        await _seed_job_row("live-1")
        dead = _seed_tree(tmp_path / "rootcoz-chat-dead", entry="sessions.txt")
        dead_graph = _seed_tree(tmp_path / ".rootcoz-chat-dead.rootcoz-graft")
        live = _seed_tree(tmp_path / "rootcoz-chat-live-1", entry="sessions.txt")
        admin = _seed_tree(tmp_path / "rootcoz-chat-__admin_chat__", entry="s.txt")
        fresh = tmp_path / "rootcoz-chat-running"
        fresh.mkdir()
        (fresh / "sessions.txt").write_text("x")
        fresh_marked = _seed_tree(tmp_path / "rootcoz-chat-marked", entry="s.txt")
        delete_marker(fresh_marked).write_text("", encoding="utf-8")

        assert await main_mod._reclaim_abandoned_workspaces({"live-1"}) == 1
        assert not dead.exists() and not dead_graph.exists()
        for kept in (live, admin, fresh, fresh_marked):
            assert kept.exists(), kept

    async def test_unavailable_or_empty_job_table_deletes_nothing(
        self, _no_host_temp_root, tmp_path, initialized_db, caplog
    ) -> None:
        from rootcoz import main as main_mod

        base = _no_host_temp_root
        chat = tmp_path / "rootcoz-chat-ghost" / "alice"
        chat.mkdir(parents=True)
        extract = _seed_tree(base / "artifacts-live")
        (chat / "build-artifacts").symlink_to(extract)
        os.utime(tmp_path / "rootcoz-chat-ghost", (1, 1))

        # 1. Empty job table
        with capture_main_logs(caplog, level=logging.DEBUG):
            snap_empty = await main_mod._startup_job_ids()
            assert snap_empty == set()
            assert await main_mod._reclaim_abandoned_workspaces(snap_empty) == 0
        assert (
            "Startup reclaim: the job table has no jobs, chat workspaces stay on disk"
            in caplog.messages
        )
        assert (tmp_path / "rootcoz-chat-ghost").exists() and extract.exists()

        # 2. Unreadable job table
        with (
            patch.object(
                storage, "list_job_ids", AsyncMock(side_effect=RuntimeError("db gone"))
            ),
            capture_main_logs(caplog, level=logging.DEBUG),
        ):
            snap_err = await main_mod._startup_job_ids()
            assert snap_err is None
            assert await main_mod._reclaim_abandoned_workspaces(snap_err) == 0
        assert "cannot read the job table (RuntimeError)" in caplog.text
        assert (tmp_path / "rootcoz-chat-ghost").exists() and extract.exists()

    async def test_hostile_top_level_symlink_and_unsafe_names_are_skipped(
        self, _no_host_temp_root, tmp_path, initialized_db, caplog
    ) -> None:
        from rootcoz import main as main_mod
        from rootcoz.temp_paths import delete_marker

        base = _no_host_temp_root
        await _seed_job_row("live")
        live = _seed_tree(tmp_path / "rootcoz-chat-live", entry="sessions.txt")
        dead_link = _seed_tree(tmp_path / "rootcoz-chat-dead", entry="sessions.txt")
        (dead_link / "x").symlink_to(live)
        os.utime(dead_link, (1, 1))

        crafted_chat = _seed_tree(
            tmp_path / "rootcoz-chat-dead\n[AUDIT] forged", entry="s.txt"
        )
        crafted_marked = _seed_tree(base / "x\n[AUDIT] forged")
        marker = delete_marker(crafted_marked)
        marker.write_text("", encoding="utf-8")
        os.utime(marker, (1, 1))

        with capture_main_logs(caplog, level=logging.DEBUG):
            assert await main_mod._reclaim_abandoned_workspaces({"live"}) == 0

        assert (
            live.exists()
            and dead_link.exists()
            and crafted_chat.exists()
            and crafted_marked.exists()
        )
        assert (
            "'rootcoz-chat-dead' contains a top-level symlink, leaving it on disk"
            in caplog.text
        )
        assert caplog.text.count("reason=unsafe-name") >= 2
        for rec in caplog.records:
            msg = rec.getMessage()
            assert not msg.startswith("[AUDIT]") and "\n" not in msg

    async def test_sweep_logs_reasons_and_writes_audit_only_on_activity(
        self, _no_host_temp_root, tmp_path, initialized_db, monkeypatch, caplog
    ) -> None:
        from rootcoz import main as main_mod
        from rootcoz.temp_paths import DeleteResult

        base = _no_host_temp_root
        await _seed_job_row("live")
        # 1. Idle boot writes no audit row
        assert await main_mod._reclaim_abandoned_workspaces({"live"}) == 0
        assert (await storage.list_audit_events(action="startup.workspace_reclaim"))[
            "events"
        ] == []

        # 2. Active boot logs reasons/steps and writes 1 success audit row
        _seed_tree(tmp_path / "rootcoz-chat-dead", entry="repo.txt")
        _seed_tree(base / "jenkins-artifacts-aaa")
        with capture_main_logs(caplog, level=logging.DEBUG):
            assert await main_mod._reclaim_abandoned_workspaces({"live"}) == 2
        msgs = [r.getMessage() for r in caplog.records]
        assert any("reason=job-gone" in m for m in msgs)
        assert any("reason=extract-leftover" in m for m in msgs)
        assert any("what=dead step=cleanup_chat_workspace" in m for m in msgs)
        assert any("what=jenkins-artifacts-aaa step=delete_tree" in m for m in msgs)

        events = (await storage.list_audit_events(action="startup.workspace_reclaim"))[
            "events"
        ]
        assert (
            len(events) == 1
            and events[0]["actor"] == "system"
            and events[0]["outcome"] == "success"
        )
        assert events[0]["details"] == {
            "workspace_trees": 0,
            "chat_workspaces": 1,
            "artifact_extracts": 1,
            "issue_attachments": 0,
            "survived": 0,
        }

        # 3. Survived tree writes a failure audit row
        _seed_tree(base / "jenkins-artifacts-stuck")
        monkeypatch.setattr(
            main_mod, "delete_tree", lambda _p: DeleteResult(0, 0, failed=1)
        )
        assert await main_mod._reclaim_abandoned_workspaces({"live"}) == 0
        events2 = (await storage.list_audit_events(action="startup.workspace_reclaim"))[
            "events"
        ]
        assert (
            events2[0]["outcome"] == "failure"
            and events2[0]["details"]["survived"] == 1
        )

    async def test_startup_reclaim_purges_legacy_http_tools_dumps(
        self, _no_host_temp_root, tmp_path, initialized_db
    ) -> None:
        """Upgraded hosts purge stale pre-#622 HTTP tools dumps across temp roots."""
        from rootcoz import main as main_mod

        base = _no_host_temp_root
        base.mkdir(parents=True, exist_ok=True)
        await _seed_job_row("live")

        base_dump = base / ".workspace-old.rootcoz-http-tools.json"
        base_dump.write_text('{"token": "old"}', encoding="utf-8")
        live_chat = _seed_tree(tmp_path / "rootcoz-chat-live", entry="sessions.txt")
        chat_root_dump = tmp_path / ".rootcoz-chat-live.rootcoz-http-tools.json"
        chat_root_dump.write_text('{"token": "old"}', encoding="utf-8")
        nested_user_dump = live_chat / ".alice.rootcoz-http-tools.json"
        nested_user_dump.write_text('{"token": "old"}', encoding="utf-8")
        outside = tmp_path / "do-not-delete.json"
        outside.write_text("keep", encoding="utf-8")
        symlink_dump = base / ".symlink.rootcoz-http-tools.json"
        symlink_dump.symlink_to(outside)

        await main_mod._reclaim_abandoned_workspaces({"live"})

        assert (
            not base_dump.exists()
            and not chat_root_dump.exists()
            and not nested_user_dump.exists()
        )
        assert live_chat.exists() and (live_chat / "sessions.txt").exists()
        assert (
            symlink_dump.is_symlink() and outside.read_text(encoding="utf-8") == "keep"
        )


class TestAnalysisWorkspaceReap:
    """The one reap sequence both analysis ``finally`` blocks run (#424)."""

    async def test_the_ai_session_token_outlives_the_cleanup_steps(
        self, monkeypatch
    ) -> None:
        """Revoke last: a cancelled run's sidecar prompt may still call tools.

        Analyses never abort their sidecar session (only chat does), so revoking
        the few-minute-old token before the workspace delete only makes that
        prompt's history tools fail while it is still executing.
        """
        from rootcoz import main as main_mod
        from rootcoz.temp_paths import CleanupOutcome

        order: list[str] = []

        async def fake_cleanup_off_loop(what, *steps, always=()):
            # The queued delete is still running when the revoke used to be
            # scheduled, which is the window this pins.
            await asyncio.sleep(0.05)
            for step in steps:
                step()
            return CleanupOutcome.CLEAN

        async def fake_cleanup_ai_session(auth_header: str) -> None:
            order.append("revoke")

        monkeypatch.setattr(main_mod, "cleanup_off_loop", fake_cleanup_off_loop)
        monkeypatch.setattr(main_mod, "_cleanup_ai_session", fake_cleanup_ai_session)

        await main_mod._reap_analysis_workspace(
            job_id="job-1",
            auth_header="Bearer token",
            source=None,
            repo_manager=SimpleNamespace(cleanup=lambda: order.append("delete")),
            repo_path=None,
        )

        assert order == ["delete", "revoke"], (
            "the token was revoked before the workspace delete finished"
        )


class TestPeerAnalysisParams:
    """Tests for peer analysis parameter pass-through, merge, resolution, and round-trip."""

    @pytest.mark.parametrize("case", ["jenkins_peers", "jenkins_no_peers", "raw_peers"])
    def test_analyze_peer_params_passthrough(self, test_client, case: str) -> None:
        payload: dict[str, Any] = {
            "ai_provider": "claude",
            "ai_model": "test-model",
        }
        if case.startswith("jenkins"):
            payload.update({"type": "jenkins", "job_name": "test", "build_number": 123})
        else:
            payload.update(
                {
                    "type": "raw",
                    "failures": [
                        {
                            "test_name": "test_foo",
                            "error_message": "assert False",
                            "stack_trace": "File test.py, line 10",
                        }
                    ],
                }
            )
        if case != "jenkins_no_peers":
            payload["peer_ai_configs"] = [{"ai_provider": "gemini", "ai_model": "pro"}]
            payload["peer_analysis_max_rounds"] = 5 if case == "jenkins_peers" else 7

        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mock_process:
            resp = test_client.post("/analyze", json=payload)
        assert resp.status_code == 202
        kwargs = mock_process.call_args.kwargs
        if case == "jenkins_no_peers":
            assert kwargs["body"].peer_ai_configs is None
            assert kwargs["body"].peer_analysis_max_rounds == 3
        elif case == "jenkins_peers":
            assert kwargs["body"].peer_ai_configs == [
                AiConfigEntry(ai_provider="gemini", ai_model="pro")
            ]
            assert kwargs["body"].peer_analysis_max_rounds == 5
        else:
            assert len(kwargs["peer_ai_configs"]) == 1
            assert kwargs["peer_ai_configs"][0].ai_provider == "gemini"
            assert kwargs["merged"].peer_analysis_max_rounds == 7

    def test_merge_settings_overrides_preserves_server_values_and_copies(self) -> None:
        from rootcoz.main import _merge_settings
        from rootcoz.models import AnalyzeRequest
        from rootcoz.rootcoz_repo_settings import propagate_repo_settings_overlay

        base_body = AnalyzeRequest(
            job_name="test", build_number=1, ai_provider="claude", ai_model="test-model"
        )
        # Explicit request overrides
        ov_body = AnalyzeRequest(
            job_name="test",
            build_number=1,
            ai_provider="claude",
            ai_model="test-model",
            peer_analysis_max_rounds=7,
            max_concurrent_ai_calls=7,
        )
        ov_merged = _merge_settings(ov_body, Settings())
        assert (
            ov_merged.peer_analysis_max_rounds,
            ov_merged.max_concurrent_ai_calls,
        ) == (
            7,
            7,
        )

        # Omitted fields preserve non-default server values & SA secret, and always copy
        server = Settings(
            ai_call_timeout=10,
            max_concurrent_ai_calls=9,
            peer_analysis_max_rounds=9,
            jira_oauth_client_secret=SecretStr("ATOA-server-secret"),
        )
        merged = _merge_settings(base_body, server)
        assert merged is not server
        assert (merged.peer_analysis_max_rounds, merged.max_concurrent_ai_calls) == (
            9,
            9,
        )
        assert (
            merged.jira_oauth_client_secret.get_secret_value() == "ATOA-server-secret"
        )
        propagate_repo_settings_overlay(
            merged,
            Settings(
                ai_call_timeout=99,
                max_concurrent_ai_calls=11,
                peer_analysis_max_rounds=7,
            ),
        )
        assert (
            server.ai_call_timeout,
            server.max_concurrent_ai_calls,
            server.peer_analysis_max_rounds,
        ) == (
            10,
            9,
            9,
        )
        assert merged.ai_call_timeout == 99

    @pytest.mark.asyncio
    async def test_resolve_ai_config_allow_defer_and_catalog_errors(
        self, monkeypatch
    ) -> None:
        from rootcoz import ai_client
        from rootcoz.main import (
            _ai_not_configured_message,
            _resolve_ai_config_allow_defer,
            _validate_catalog_pair,
        )
        from rootcoz.models import BaseAnalysisRequest

        # Admin vs non-admin guidance wording
        assert "Server Settings" in _ai_not_configured_message(
            None, "AI", is_admin=True
        )
        assert "contact a server administrator" in _ai_not_configured_message(
            None, "AI", is_admin=False
        )

        # Uncached refresh failure returns 503
        ai_client.update_model_catalog([{"provider": "openai", "id": "gpt-5"}])
        try:
            with (
                patch(
                    "rootcoz.ai_client._list_models_raw",
                    new_callable=AsyncMock,
                    side_effect=RuntimeError("sidecar unavailable"),
                ),
                pytest.raises(HTTPException) as exc_503,
            ):
                await _validate_catalog_pair("openai", "gpt-5.4")
            assert exc_503.value.status_code == 503
        finally:
            ai_client.update_model_catalog(None)

        # allow_defer uses passed Settings, not global get_settings()
        monkeypatch.setattr(
            storage, "can_user_use_server_providers", AsyncMock(return_value=True)
        )
        monkeypatch.setattr(
            storage, "get_user_ai_credentials", AsyncMock(return_value={})
        )
        tok = ai_client.ai_username.set("admin")
        try:
            with (
                patch(
                    "rootcoz.main.get_settings",
                    return_value=Settings(ai_provider="claude", ai_model="opus"),
                ),
                pytest.raises(HTTPException) as exc_400,
            ):
                await _resolve_ai_config_allow_defer(
                    BaseAnalysisRequest(), Settings(ai_provider="", ai_model="")
                )
            assert exc_400.value.status_code == 400 and "AI" in exc_400.value.detail

            with patch(
                "rootcoz.main.get_settings",
                return_value=Settings(ai_provider="", ai_model=""),
            ):
                assert await _resolve_ai_config_allow_defer(
                    BaseAnalysisRequest(),
                    Settings(ai_provider="gemini", ai_model="flash"),
                ) == ("gemini", "flash")

            # Defers unvalidated server defaults when tests_repo_url is set
            assert await _resolve_ai_config_allow_defer(
                BaseAnalysisRequest(tests_repo_url="https://github.com/org/tests"),
                Settings(ai_provider="missing", ai_model="missing"),
            ) == ("", "")

            # Explicit pair validates immediately (422) even with tests_repo_url
            with pytest.raises(HTTPException) as exc_422:
                await _resolve_ai_config_allow_defer(
                    BaseAnalysisRequest(
                        tests_repo_url="https://github.com/org/tests",
                        ai_provider="missing",
                        ai_model="missing",
                    ),
                    Settings(),
                )
            assert exc_422.value.status_code == 422

            # Explicit tests_repo_url="" never defers to server tests_repo_url
            with pytest.raises(HTTPException) as exc_no_defer:
                await _resolve_ai_config_allow_defer(
                    BaseAnalysisRequest(tests_repo_url=""),
                    Settings(
                        ai_provider="",
                        ai_model="",
                        tests_repo_url="https://github.com/org/tests",
                    ),
                )
            assert exc_no_defer.value.status_code == 400
        finally:
            ai_client.ai_username.reset(tok)

    @pytest.mark.asyncio
    async def test_resolve_and_validate_peer_ai_configs(self) -> None:
        from rootcoz.main import _resolve_peer_ai_configs, _validate_peer_configs
        from rootcoz.models import AnalyzeRequest

        base = AnalyzeRequest(
            job_name="test", build_number=1, ai_provider="claude", ai_model="test-model"
        )
        assert _resolve_peer_ai_configs(base, Settings()) is None
        with_env = Settings(peer_ai_configs="gemini:pro")
        assert _resolve_peer_ai_configs(base, with_env) == [
            {"ai_provider": "gemini", "ai_model": "pro"}
        ]
        # Explicit [] disables peers even when env is set
        disabled = AnalyzeRequest(
            job_name="test",
            build_number=1,
            ai_provider="claude",
            ai_model="test-model",
            peer_ai_configs=[],
        )
        assert _resolve_peer_ai_configs(disabled, with_env) is None

        # Repo overlay defers malformed server peer defaults
        with_repo = AnalyzeRequest(
            job_name="test",
            build_number=1,
            ai_provider="claude",
            ai_model="test-model",
            tests_repo_url="https://github.com/org/tests",
        )
        assert (
            await _validate_peer_configs(
                with_repo, Settings(peer_ai_configs="malformed")
            )
            is None
        )
        with patch(
            "rootcoz.main._validate_catalog_pair", new_callable=AsyncMock
        ) as validate:
            peers = await _validate_peer_configs(base, with_env)
        assert peers == [{"ai_provider": "gemini", "ai_model": "pro"}]
        validate.assert_awaited_once_with("gemini", "pro")

    def test_peer_params_build_and_reconstruct_roundtrip(self, mock_settings) -> None:
        """Explicit peers, resolved env peers, explicit [], and legacy missing key all reconstruct accurately."""
        from rootcoz.main import _merge_settings, _reconstruct_from_params
        from rootcoz.models import AnalyzeRequest

        settings = get_settings()
        peer = [AiConfigEntry(ai_provider="gemini", ai_model="pro")]

        # 1. Explicit peers & max rounds round-trip
        b1 = AnalyzeRequest(
            job_name="my-job",
            build_number=42,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=peer,
            peer_analysis_max_rounds=5,
        )
        p1 = _build_jenkins_request_params(
            b1,
            _merge_settings(b1, settings),
            "claude",
            "opus",
            peer_ai_configs_resolved=peer,
        )
        out1, m1 = _reconstruct_from_params(
            {"job_name": "my-job", "build_number": 42, "request_params": p1}
        )
        assert out1.peer_ai_configs == peer
        assert (out1.peer_analysis_max_rounds, m1.peer_analysis_max_rounds) == (5, 5)

        # 2. Body peer_ai_configs=None stores & reconstructs resolved peer configs directly
        b2 = AnalyzeRequest(
            job_name="my-job", build_number=42, ai_provider="claude", ai_model="opus"
        )
        p2 = _build_jenkins_request_params(
            b2,
            _merge_settings(b2, settings),
            "claude",
            "opus",
            peer_ai_configs_resolved=peer,
        )
        out2, _ = _reconstruct_from_params(
            {"job_name": "my-job", "build_number": 42, "request_params": p2}
        )
        assert out2.peer_ai_configs == peer

        # 3. Explicitly disabled [] preserved on resume
        b3 = AnalyzeRequest(
            job_name="my-job",
            build_number=42,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=[],
        )
        p3 = _build_jenkins_request_params(
            b3,
            _merge_settings(b3, settings),
            "claude",
            "opus",
            peer_ai_configs_resolved=None,
        )
        out3, _ = _reconstruct_from_params(
            {"job_name": "my-job", "build_number": 42, "request_params": p3}
        )
        assert out3.peer_ai_configs == []

        # 4. Legacy job missing peer_ai_configs key defaults to [] (disabled)
        out4, _ = _reconstruct_from_params(
            {
                "job_name": "legacy-job",
                "build_number": 99,
                "request_params": {
                    "ai_provider": "claude",
                    "ai_model": "opus",
                    "wait_for_completion": True,
                    "poll_interval_minutes": 2,
                    "max_wait_minutes": 0,
                },
            }
        )
        assert out4.peer_ai_configs == []


class TestProgressPhaseTracking:
    """Tests for progress_phase updates during shared CI source analysis."""

    @pytest.mark.asyncio
    async def test_active_fetch_running_before_fetch_and_preserves_waiting(
        self, temp_db_path: Path
    ) -> None:
        """Pending work becomes running on fetch; waiting remains waiting until fetch."""
        from rootcoz.main import _process_ci_source_analysis
        from rootcoz.models import UnifiedAnalyzeRequest
        from rootcoz.sources.base import CISourceResult

        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="test",
            build_number=1,
            ai_provider="claude",
            ai_model="test-model",
            wait_for_completion=True,
        )
        merged = _build_wait_settings(
            jenkins_url="https://jenkins.example.com",
            jenkins_user="user",
            jenkins_password=FAKE_JENKINS_PASSWORD,
            wait_for_completion=True,
        )
        statuses: list[str] = []

        async def wait(_source, _job_id):
            statuses.append((await storage.get_result("fetch-job"))["status"])

        async def fetch(_source):
            row = await storage.get_result("fetch-job")
            statuses.append(row["status"])
            assert row["result"]["progress_phase"] == "fetching"
            return CISourceResult(failures=[], skip_analysis=True)

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch("rootcoz.sources.jenkins_source.JenkinsSource.pre_fetch", wait),
            patch("rootcoz.sources.jenkins_source.JenkinsSource.fetch", fetch),
            _patch_preflight(),
        ):
            await storage.init_db()
            await storage.save_result("fetch-job", "", "pending", {"job_name": "test"})
            await _process_ci_source_analysis(
                job_id="fetch-job",
                body=body,
                merged=merged,
                display_name="test",
                ai_provider="claude",
                ai_model="test-model",
                peer_ai_configs=None,
                tests_repo_url="",
                tests_repo_ref="",
                resolved_tests_repo_token="",
                additional_repos_list=[],
                base_url="",
            )
        assert statuses == ["waiting", "running"]

    async def test_progress_phases_with_jenkins_wait(self, temp_db_path: Path) -> None:
        """Waiting path emits waiting_for_jenkins progress phase."""
        from rootcoz.main import _process_ci_source_analysis
        from rootcoz.models import UnifiedAnalyzeRequest
        from rootcoz.sources.base import CISourceResult

        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=1,
            wait_for_completion=True,
            ai_provider="claude",
            ai_model="test-model",
        )
        merged = _build_wait_settings(
            jenkins_url="https://jenkins.example.com",
            jenkins_user="user",
            jenkins_password=FAKE_JENKINS_PASSWORD,
            wait_for_completion=True,
        )
        phases: list[str] = []

        async def capture_progress(job_id, phase):
            phases.append(phase)

        passed = CISourceResult(
            failures=[],
            skip_analysis=True,
            build_url="https://jenkins.example.com/job/my-job/1/",
        )

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch(
                "rootcoz.sources.jenkins_source.wait_for_jenkins_completion",
                new_callable=AsyncMock,
                return_value=(True, ""),
            ),
            patch(
                "rootcoz.sources.jenkins_source.JenkinsSource.fetch",
                new_callable=AsyncMock,
                return_value=passed,
            ),
            patch(
                "rootcoz.main.safe_update_progress",
                side_effect=capture_progress,
            ),
            _patch_preflight(),
        ):
            await storage.init_db()
            await storage.save_result("test-id", "", "pending", {"job_name": "my-job"})
            await _process_ci_source_analysis(
                job_id="test-id",
                body=body,
                merged=merged,
                display_name="my-job",
                ai_provider="claude",
                ai_model="test-model",
                peer_ai_configs=None,
                tests_repo_url="",
                tests_repo_ref="",
                resolved_tests_repo_token="",
                additional_repos_list=[],
                base_url="",
            )
            assert "waiting_for_jenkins" in phases


class TestRequestParamsPreservation:
    """Tests for request_params preservation across update_status calls."""

    @pytest.mark.asyncio
    async def test_process_analysis_preserves_request_params_on_success(
        self, temp_db_path: Path
    ) -> None:
        """request_params saved initially must survive when analysis completes."""
        from rootcoz.main import _process_ci_source_analysis
        from rootcoz.models import UnifiedAnalyzeRequest
        from rootcoz.sources.base import CISourceResult

        body = UnifiedAnalyzeRequest(
            type="jenkins",
            job_name="my-job",
            build_number=42,
            ai_provider="claude",
            ai_model="opus",
            wait_for_completion=False,
        )
        merged = _build_wait_settings(
            jenkins_url="https://jenkins.example.com",
            wait_for_completion=False,
        )

        job_id = "preserve-params-success"
        initial_request_params = {
            "ai_provider": "claude",
            "ai_model": "opus",
            "peer_ai_configs": [{"ai_provider": "gemini", "ai_model": "flash"}],
            "tests_repo_url": "https://github.com/org/tests",
            "additional_repos": [
                {"name": "infra", "url": "https://github.com/org/infra"}
            ],
            "analysis_type": "jenkins",
        }

        passed = CISourceResult(
            failures=[],
            skip_analysis=True,
            build_url="https://jenkins.example.com/job/my-job/42/",
            identity={"job_name": "my-job", "build_number": 42},
        )

        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id,
                "https://jenkins.example.com/job/my-job/42/",
                "pending",
                {
                    "job_name": "my-job",
                    "build_number": 42,
                    "request_params": initial_request_params,
                },
            )

            with (
                patch(
                    "rootcoz.sources.jenkins_source.JenkinsSource.fetch",
                    new_callable=AsyncMock,
                    return_value=passed,
                ),
                patch("rootcoz.main._resolve_enable_jira", return_value=False),
                patch(
                    "rootcoz.main.populate_failure_history",
                    new_callable=AsyncMock,
                ),
                patch(
                    "rootcoz.main.storage.make_classifications_visible",
                    new_callable=AsyncMock,
                ),
                _patch_preflight(),
            ):
                await _process_ci_source_analysis(
                    job_id=job_id,
                    body=body,
                    merged=merged,
                    display_name="my-job",
                    ai_provider="claude",
                    ai_model="opus",
                    peer_ai_configs=None,
                    tests_repo_url="",
                    tests_repo_ref="",
                    resolved_tests_repo_token="",
                    additional_repos_list=[],
                    base_url="",
                )

            stored = await storage.get_result(job_id, strip_sensitive=False)
            assert stored is not None
            result = stored["result"]
            assert "request_params" in result
            assert result["request_params"]["ai_provider"] == "claude"
            assert result["request_params"]["ai_model"] == "opus"
            assert result["request_params"]["peer_ai_configs"] == [
                {"ai_provider": "gemini", "ai_model": "flash"}
            ]


class TestReAnalyzeEndpoint:
    """Tests for POST /re-analyze/{job_id}, forward links, and cleanup on delete."""

    @staticmethod
    async def _create_reanalysis_chain(
        reanalysis_ids: list[str], origin_id: str = "origin-delete"
    ) -> None:
        await storage.save_result(
            origin_id,
            "",
            "completed",
            {
                "summary": "orig",
                "job_name": "orig",
                "request_params": {"reanalyzed_to_job_ids": list(reanalysis_ids)},
            },
        )
        for rid in reanalysis_ids:
            await storage.save_result(
                rid,
                "",
                "completed",
                {
                    "summary": "re",
                    "request_params": {"reanalyzed_from_job_id": origin_id},
                },
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case", "result_payload", "expected_status", "expected_substrings"),
        [
            ("missing_job", None, 404, ["not found"]),
            ("no_params", {"summary": "done", "failures": []}, 400, ["request_params"]),
            (
                "missing_jenkins_coords",
                {
                    "summary": "done",
                    "failures": [],
                    "request_params": encrypt_sensitive_fields(
                        {"analysis_type": "jenkins", "ai_provider": "claude"}
                    ),
                },
                400,
                [
                    "no stored Jenkins job name and build number",
                    "Submit the job again from Jenkins",
                ],
            ),
        ],
    )
    async def test_re_analyze_error_responses(
        self,
        test_client,
        case: str,
        result_payload: dict[str, Any] | None,
        expected_status: int,
        expected_substrings: list[str],
    ) -> None:
        job_id = f"job-reerr-{case}"
        if result_payload is not None:
            await storage.save_result(
                job_id, "http://jenkins/job/test/1/", "completed", result_payload
            )
        resp = test_client.post(f"/re-analyze/{job_id}", json={})
        assert resp.status_code == expected_status
        detail = resp.json()["detail"]
        for expected in expected_substrings:
            assert expected.lower() in detail.lower()

    @pytest.mark.asyncio
    async def test_re_analyze_jenkins_file_prow_links_and_origin_lookup(
        self, test_client
    ) -> None:
        """Re-analyze queues new jobs for Jenkins/file/Prow, tracks origin & forward links, notifies origin."""
        # 1. Jenkins origin: repeated re-analyses accumulate forward links, notify origin, expose via ?fields=
        await storage.save_result(
            "job-origin",
            "http://jenkins/job/my-job/42/",
            "completed",
            {
                "summary": "1 failure",
                "job_name": "my-job",
                "display_name": "My Job",
                "build_number": 42,
                "failures": [],
                "request_params": encrypt_sensitive_fields(
                    {
                        "job_name": "my-job",
                        "build_number": 42,
                        "ai_provider": "claude",
                        "ai_model": "opus",
                        "jenkins_url": "https://jenkins.example.com",
                        "jenkins_user": "testuser",
                        "jenkins_password": "testpw",  # pragma: allowlist secret
                    }
                ),
            },
        )
        with (
            patch("rootcoz.main._process_ci_source_analysis") as mock_proc,
            patch("rootcoz.main.notify_job_status_changed") as mock_notify,
        ):
            r1 = test_client.post("/re-analyze/job-origin", json={})
            r2 = test_client.post("/re-analyze/job-origin", json={})
        assert r1.status_code == 202 and r2.status_code == 202
        id1, id2 = r1.json()["job_id"], r2.json()["job_id"]
        assert id1 != id2 and id1 != "job-origin"
        assert r1.json()["result_url"].endswith(f"/results/{id1}")
        assert mock_proc.call_count == 2
        assert "job-origin" in [c.args[0] for c in mock_notify.call_args_list]

        stored1 = await storage.get_result(id1)
        assert (
            stored1["result"]["request_params"]["reanalyzed_from_job_id"]
            == "job-origin"
        )
        assert (
            stored1["result"]["request_params"]["reanalyzed_from_job_name"] == "My Job"
        )
        assert test_client.get("/results/job-origin").json()[
            "reanalyzed_to_job_ids"
        ] == [id1, id2]
        assert test_client.get(
            "/results/job-origin?fields=reanalyzed_to_job_ids"
        ).json()["reanalyzed_to_job_ids"] == [id1, id2]

        # 2. File origin preserves metadata; Prow applies get_job_artifacts override
        await storage.save_result(
            "file-origin",
            "",
            "completed",
            {
                "summary": "file",
                "job_name": "file-job",
                "display_name": "File Job",
                "request_params": encrypt_sensitive_fields(
                    {
                        "analysis_type": "file",
                        "raw_xml": "<testsuite><testcase name='t1'><failure>err</failure></testcase></testsuite>",
                        "ai_provider": "claude",
                        "ai_model": "opus",
                    }
                ),
            },
        )
        await storage.save_result(
            "prow-origin",
            "https://prow.example.com/view/gs/test-bucket/logs/pull-test/1234567890",
            "completed",
            {
                "summary": "prow",
                "job_name": "pull-test",
                "display_name": "pull-test",
                "build_id": "1234567890",
                "request_params": encrypt_sensitive_fields(
                    {
                        "analysis_type": "prow",
                        "prow_job_name": "pull-test",
                        "build_id": "1234567890",
                        "prow_url": "https://prow.example.com",
                        "gcs_bucket": "test-bucket",
                        "get_job_artifacts": False,
                        "ai_provider": "claude",
                        "ai_model": "opus",
                    }
                ),
            },
        )
        with patch("rootcoz.main._process_ci_source_analysis") as mock_proc:
            f_id = test_client.post("/re-analyze/file-origin", json={}).json()["job_id"]
            p_resp = test_client.post(
                "/re-analyze/prow-origin", json={"get_job_artifacts": True}
            )
        assert p_resp.status_code == 202
        assert (await storage.get_result(f_id))["result"]["request_params"][
            "reanalyzed_from_job_name"
        ] == "File Job"
        prow_body = mock_proc.call_args.kwargs["body"]
        assert (
            prow_body.get_job_artifacts,
            prow_body.prow_job_name,
            prow_body.build_id,
        ) == (True, "pull-test", "1234567890")

        # 3. GET /results/{id} origin info: DB lookup, denormalized fallback, normal job absent
        await storage.save_result(
            "re-db-lookup",
            "",
            "completed",
            {
                "summary": "re",
                "request_params": {"reanalyzed_from_job_id": "job-origin"},
            },
        )
        await storage.save_result(
            "re-denorm",
            "",
            "completed",
            {
                "summary": "re",
                "request_params": {
                    "reanalyzed_from_job_id": "missing-origin",
                    "reanalyzed_from_job_name": "Denormalized Name",
                },
            },
        )
        await storage.save_result("normal-job", "", "completed", {"summary": "normal"})
        assert (
            test_client.get("/results/re-db-lookup").json()["origin_job_name"]
            == "My Job"
        )
        assert (
            test_client.get("/results/re-denorm").json()["origin_job_name"]
            == "Denormalized Name"
        )
        normal = test_client.get("/results/normal-job").json()
        assert (
            "reanalyzed_from_job_id" not in normal and "origin_job_name" not in normal
        )

    @pytest.mark.asyncio
    async def test_re_analyze_resilience_on_patch_failure_and_deleted_row(
        self, test_client
    ) -> None:
        """Failed origin patch still registers new job; row deleted before patch leaves no dead link."""
        for job_id in ("job-origin-patchfail", "job-origin-gone"):
            await storage.save_result(
                job_id,
                "",
                "completed",
                {
                    "summary": "1 failure",
                    "job_name": "my-job",
                    "request_params": encrypt_sensitive_fields(
                        {
                            "analysis_type": "raw",
                            "failures": [{"test_name": "t", "error_message": "e"}],
                            "ai_provider": "claude",
                            "ai_model": "opus",
                        }
                    ),
                },
            )

        with (
            patch("rootcoz.main._process_ci_source_analysis"),
            patch(
                "rootcoz.main.patch_result_json",
                side_effect=RuntimeError("database is locked"),
            ),
            patch("rootcoz.main._register_job_task") as mock_reg,
        ):
            r_pf = test_client.post("/re-analyze/job-origin-patchfail", json={})
        assert r_pf.status_code == 202
        new_id = r_pf.json()["job_id"]
        assert test_client.get(f"/results/{new_id}").json()["status"] == "pending"
        assert mock_reg.call_args.args[0] == new_id

        async def _save_then_delete(jid: str, *a: object, **k: object) -> None:
            if jid == "job-origin-gone":
                return
            await storage.save_result(jid, *a, **k)
            await storage.delete_job(jid)

        with (
            patch("rootcoz.main._process_ci_source_analysis"),
            patch("rootcoz.main.save_result", _save_then_delete),
        ):
            assert (
                test_client.post("/re-analyze/job-origin-gone", json={}).status_code
                == 202
            )
        origin = await storage.get_result("job-origin-gone")
        assert "reanalyzed_to_job_ids" not in origin["result"]["request_params"]

    @pytest.mark.asyncio
    async def test_in_place_analyze_preserves_existing_and_concurrent_forward_links(
        self, test_client
    ) -> None:
        """Analyzing a submitted job in place preserves recorded & concurrently appended forward links."""
        await storage.save_result(
            "race-origin",
            "",
            "completed",
            {
                "summary": "1 failure",
                "job_name": "my-job",
                "analysis_state": "submitted",
                "request_params": encrypt_sensitive_fields(
                    {
                        "analysis_type": "raw",
                        "failures": [{"test_name": "t", "error_message": "e"}],
                        "ai_provider": "claude",
                        "ai_model": "opus",
                        "reanalyzed_to_job_ids": ["re-1"],
                    }
                ),
            },
        )
        real_save = storage.save_result

        async def _save_with_concurrent_link(jid: str, *a: object, **k: object) -> None:
            await storage.patch_result_json(
                jid,
                lambda d: d["request_params"]["reanalyzed_to_job_ids"].append("re-2"),
            )
            await real_save(jid, *a, **k)

        with (
            patch("rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock),
            patch("rootcoz.main.save_result", _save_with_concurrent_link),
        ):
            resp = test_client.post(
                "/results/race-origin/analyze",
                json={"ai_provider": "claude", "ai_model": "test-model"},
            )
        assert resp.status_code == 202
        origin = await storage.get_result("race-origin")
        assert origin["result"]["request_params"]["reanalyzed_to_job_ids"] == [
            "re-1",
            "re-2",
        ]

    @pytest.mark.asyncio
    async def test_delete_and_bulk_delete_unlink_forward_links_and_reap_workspaces(
        self, test_client
    ) -> None:
        """Single and bulk delete unlink forward links (including racy/faulty edge cases) and delete chat workspaces."""
        from rootcoz.engine.chat import ensure_chat_workspace

        # 1. Single delete removes forward link + chat workspace; survives concurrent link append
        await self._create_reanalysis_chain(["re-1", "re-2"])
        ws2 = ensure_chat_workspace("re-2")
        assert ws2.is_dir()
        real_delete = storage.delete_job

        async def _delete_with_racy_link(jid: str) -> bool:
            await storage.patch_result_json(
                "origin-delete",
                lambda d: (
                    d["request_params"]
                    .setdefault("reanalyzed_to_job_ids", [])
                    .append(jid)
                ),
                require_job_id=jid,
            )
            return await real_delete(jid)

        with patch("rootcoz.storage.delete_job", _delete_with_racy_link):
            assert test_client.delete("/results/re-2").status_code == 200
        assert not ws2.exists() and test_client.get("/results/re-2").status_code == 404
        assert test_client.get("/results/origin-delete").json()[
            "reanalyzed_to_job_ids"
        ] == ["re-1"]

        # 2. Failed unlink does not block single deletion
        with patch(
            "rootcoz.main.patch_result_json",
            side_effect=RuntimeError("database is locked"),
        ):
            assert test_client.delete("/results/re-1").status_code == 200
        assert test_client.get("/results/re-1").status_code == 404

        # 3. Bulk delete removes forward links & workspaces
        await self._create_reanalysis_chain(
            ["re-b1", "re-b2"], origin_id="origin-bulk-3"
        )
        workspaces = [ensure_chat_workspace("re-b1"), ensure_chat_workspace("re-b2")]
        resp = test_client.request(
            "DELETE", "/api/results/bulk", json={"job_ids": ["re-b1", "re-b2"]}
        )
        assert resp.status_code == 200
        assert not any(w.exists() for w in workspaces)
        assert (await storage.get_result("origin-bulk-3"))["result"]["request_params"][
            "reanalyzed_to_job_ids"
        ] == []

        # 4. Bulk delete survives origin lookup failure
        await self._create_reanalysis_chain(
            ["re-l1", "re-l2"], origin_id="origin-bulk-4"
        )
        real_get = storage.get_result

        async def _flaky_get(jid: str, *a: object, **k: object):
            if jid == "re-l1":
                raise RuntimeError("locked")
            return await real_get(jid, *a, **k)

        with patch("rootcoz.storage.get_result", _flaky_get):
            r_lookup = test_client.request(
                "DELETE", "/api/results/bulk", json={"job_ids": ["re-l1", "re-l2"]}
            )
        assert r_lookup.status_code == 200
        assert r_lookup.json()["deleted"] == ["re-l1", "re-l2"]

        # 5. Bulk delete keeps forward link for any row whose deletion failed
        await self._create_reanalysis_chain(
            ["re-f1", "re-f2"], origin_id="origin-bulk-5"
        )
        real_del_rows = storage._delete_job_rows

        async def _flaky_del(db: aiosqlite.Connection, jid: str) -> bool:
            if jid == "re-f2":
                raise RuntimeError("locked")
            return await real_del_rows(db, jid)

        with patch("rootcoz.storage._delete_job_rows", _flaky_del):
            r_part = test_client.request(
                "DELETE", "/api/results/bulk", json={"job_ids": ["re-f1", "re-f2"]}
            )
        assert r_part.json()["deleted"] == ["re-f1"]
        assert test_client.get("/results/re-f2").status_code == 200
        assert (await storage.get_result("origin-bulk-5"))["result"]["request_params"][
            "reanalyzed_to_job_ids"
        ] == ["re-f2"]


class TestLiveResultTokenUsage:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("sources", "expected_source"),
        [
            (["user"], "user"),
            (["user", "server"], "mixed"),
            (["user", "unknown"], "unknown"),
        ],
    )
    async def test_active_sql_totals_and_credential_source_skip_call_rows(
        self, test_client, sources: list[str], expected_source: str
    ) -> None:
        """Active runs replace persisted usage with SQL aggregates without loading call rows."""
        await storage.save_result(
            "active-live", "", "running", {"token_usage": {"total_tokens": 999}}
        )
        for src in sources:
            await storage.record_token_usage(
                "active-live",
                "gemini",
                "test",
                "analysis",
                input_tokens=3,
                output_tokens=1,
                cost_usd=None,
                credential_source=src,
            )
        with patch(
            "rootcoz.storage.get_token_usage_for_job", new_callable=AsyncMock
        ) as mock_calls:
            resp = test_client.get("/results/active-live")
        assert resp.status_code == 202
        usage = resp.json()["result"]["token_usage"]
        assert usage["total_tokens"] == 4 * len(sources)
        assert usage["credential_source"] == expected_source
        assert usage["calls"] == []
        assert usage["total_cost_usd"] == pytest.approx(0.0)
        assert usage["cost_partial"] is True
        mock_calls.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["failed", "aborted"])
    async def test_terminal_persisted_vs_unpersisted_and_missing_usage(
        self, test_client, status: str
    ) -> None:
        from pi_sidecar_client import AIResult

        from rootcoz.token_tracking import record_ai_usage

        # Persisted usage is returned directly without reloading
        persisted = {
            "total_calls": 1,
            "total_tokens": 4,
            "calls": [{"input_tokens": 4}],
        }
        await storage.save_result("persisted-u", "", status, {"token_usage": persisted})
        with patch(
            "rootcoz.storage.get_token_usage_for_job", new_callable=AsyncMock
        ) as mock_calls:
            r1 = test_client.get("/results/persisted-u")
        mock_calls.assert_not_awaited()
        assert r1.status_code == 200 and r1.json()["result"]["token_usage"] == persisted

        # Absent or null usage loads recorded SQL details
        await storage.save_result("null-u", "", status, {"token_usage": None})
        await storage.record_token_usage(
            "null-u",
            "gemini",
            "test",
            "analysis",
            input_tokens=3,
            output_tokens=1,
            cost_usd=0.0,
        )
        r2 = test_client.get("/results/null-u")
        assert r2.status_code == 200
        u2 = r2.json()["result"]["token_usage"]
        assert (
            u2["total_tokens"] == 4
            and len(u2["calls"]) == 1
            and u2["total_cost_usd"] == 0.0
        )

        # Missing usage metadata never creates a badge
        await storage.save_result("no-meta", "", status, {"summary": "err"})
        await record_ai_usage(
            "no-meta", AIResult(success=False, text="err"), "analysis"
        )
        assert await storage.get_token_usage_for_job("no-meta") == []
        assert "token_usage" not in test_client.get("/results/no-meta").json()["result"]

    @pytest.mark.asyncio
    async def test_active_aggregate_transitions_to_terminal_details(
        self, test_client
    ) -> None:
        await storage.save_result("usage-live", "", "running", {"summary": "analysis"})
        assert (
            "token_usage" not in test_client.get("/results/usage-live").json()["result"]
        )
        for idx, cost in enumerate((0.05, 0.0, None), start=1):
            await storage.record_token_usage(
                "usage-live",
                "gemini",
                "test",
                "analysis",
                input_tokens=100,
                output_tokens=20,
                cost_usd=cost,
            )
            cur = test_client.get("/results/usage-live").json()["result"]["token_usage"]
            assert cur["total_calls"] == idx and cur["calls"] == []
            assert cur["total_cost_usd"] == pytest.approx(0.05)
        with patch(
            "rootcoz.storage.get_token_usage_for_job",
            side_effect=AssertionError("loaded calls"),
        ):
            live = test_client.get("/results/usage-live")
        assert live.status_code == 202
        u = live.json()["result"]["token_usage"]
        assert (
            u["total_tokens"],
            u["total_input_tokens"],
            u["total_output_tokens"],
            u["cost_partial"],
        ) == (
            360,
            300,
            60,
            True,
        )
        await storage.save_result("usage-live", "", "failed", {"summary": "analysis"})
        term = test_client.get("/results/usage-live").json()["result"]["token_usage"]
        assert len(term["calls"]) == 3 and term["cost_partial"] is True

    @pytest.mark.asyncio
    async def test_usage_write_notifies_only_its_job_without_progress(
        self, test_client
    ) -> None:
        from pi_sidecar_client import AIResult, AITokenUsage

        from rootcoz.main import _job_status_listeners, _make_sse_stream
        from rootcoz.token_tracking import record_ai_usage

        await storage.save_result("usage-event", "", "running", {"summary": "analysis"})
        other = asyncio.Event()
        _job_status_listeners["another-job"] = {other}
        request = AsyncMock()
        request.is_disconnected.return_value = False
        stream = _make_sse_stream(
            request,
            set(),
            "status-changed",
            per_key_listeners=_job_status_listeners,
            listener_key="usage-event",
        ).body_iterator
        event = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        try:
            await record_ai_usage(
                "usage-event",
                AIResult(
                    success=True,
                    text="ok",
                    usage=AITokenUsage(input_tokens=10, output_tokens=5, cost_usd=0.25),
                ),
                "analysis",
            )
            assert await asyncio.wait_for(event, timeout=1) == (
                "event: status-changed\ndata: refresh\n\n"
            )
            assert not other.is_set()
            usage = test_client.get("/results/usage-event").json()["result"][
                "token_usage"
            ]
            assert usage["total_cost_usd"] == 0.25 and usage["calls"] == []
        finally:
            await stream.aclose()
            _job_status_listeners.pop("another-job", None)


class TestGetFailureByUUID:
    """Tests for GET /api/failures/{failure_uuid}."""

    @pytest.mark.asyncio
    async def test_get_failure_by_uuid_top_child_and_not_found(
        self, test_client
    ) -> None:
        from rootcoz.models import ChildJobAnalysis

        top = FailureAnalysis(
            test_name="tests.TestFoo.test_bar",
            error="AssertionError",
            analysis=AnalysisDetail(classification="CODE ISSUE"),
        )
        child = FailureAnalysis(
            test_name="tests.TestChild.test_nested",
            error="RuntimeError",
            analysis=AnalysisDetail(classification="PRODUCT BUG"),
        )
        await storage.save_result(
            "job-uuid-1",
            "",
            "completed",
            {
                "summary": "2 failures",
                "failures": [top.model_dump(mode="json")],
                "child_job_analyses": [
                    ChildJobAnalysis(
                        job_name="child-runner", build_number=5, failures=[child]
                    ).model_dump(mode="json")
                ],
            },
        )
        r_top = test_client.get(f"/api/failures/{top.id}")
        assert r_top.status_code == 200
        assert r_top.json()["job_id"] == "job-uuid-1"
        assert r_top.json()["failure"]["test_name"] == "tests.TestFoo.test_bar"

        r_child = test_client.get(f"/api/failures/{child.id}")
        assert r_child.status_code == 200
        assert (
            r_child.json()["child_job_name"],
            r_child.json()["child_build_number"],
        ) == (
            "child-runner",
            5,
        )
        assert test_client.get("/api/failures/nonexistent-uuid").status_code == 404


class TestReAnalyzeFailure:
    """Tests for POST /api/failures/{failure_uuid}/re-analyze."""

    @staticmethod
    async def _seed_job(
        job_id: str,
        failures: list[dict[str, Any]],
        *,
        status: str = "completed",
        request_params: dict[str, Any] | None = None,
        extra_result: dict[str, Any] | None = None,
    ) -> None:
        params = encrypt_sensitive_fields(
            request_params
            if request_params is not None
            else {"ai_provider": "claude", "ai_model": "opus", "submitted_by": "admin"}
        )
        result_data: dict[str, Any] = {
            "summary": f"{len(failures)} failure",
            "failures": failures,
            "request_params": params,
            **(extra_result or {}),
        }
        await storage.save_result(job_id, "", status, result_data)

    @staticmethod
    async def _wait_for_result(job_id: str, predicate) -> dict[str, Any]:
        for _ in range(50):
            await asyncio.sleep(0.1)
            stored = await storage.get_result(job_id)
            if stored and predicate(stored):
                return stored
        pytest.fail(f"re-analysis for {job_id} did not satisfy predicate in time")

    def test_re_analyze_failure_not_found(self, test_client) -> None:
        """Returns 404 for unknown failure UUID."""
        assert (
            test_client.post("/api/failures/nonexistent-uuid/re-analyze").status_code
            == 404
        )

    @pytest.mark.asyncio
    async def test_re_analyze_failure_success(self, test_client) -> None:
        """Patches the failure in-place, records history, and preserves metadata fields."""
        fa = FailureAnalysis(
            test_name="tests.TestReAnalyze.test_one",
            error="ValueError",
            analysis=AnalysisDetail(classification="CODE ISSUE"),
        )
        fa_dict = {
            **fa.model_dump(mode="json"),
            "stack_trace": "Traceback (most recent call last):\n  ValueError",
            "duration": 12.5,
            "status": "FAILED",
        }
        await self._seed_job("job-reanalyze-f", [fa_dict])
        new_analysis = FailureAnalysis(
            test_name=fa.test_name,
            error="ValueError",
            analysis=AnalysisDetail(classification="PRODUCT ISSUE"),
        )
        with (
            patch(
                "rootcoz.main.analyze_failure_group",
                new_callable=AsyncMock,
                return_value=[new_analysis],
            ),
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("rootcoz.main.RepositoryManager"),
        ):
            response = test_client.post(f"/api/failures/{fa.id}/re-analyze")
            stored = await self._wait_for_result(
                "job-reanalyze-f",
                lambda s: (
                    "reanalysis_status" not in s["result"]["failures"][0]
                    and s["result"]["failures"][0]["analysis"]["classification"]
                    == "PRODUCT ISSUE"
                ),
            )
        assert response.status_code == 202
        assert response.json()["job_id"] == "job-reanalyze-f"
        assert response.json()["failure_uuid"] == fa.id
        failure = stored["result"]["failures"][0]
        assert (
            failure["previous_analyses"][0]["analysis"]["classification"]
            == "CODE ISSUE"
        )
        assert failure["reanalyzed_with"] == {
            "ai_provider": "claude",
            "ai_model": "opus",
        }
        assert (
            failure["stack_trace"] == "Traceback (most recent call last):\n  ValueError"
        )
        assert failure["duration"] == 12.5
        assert failure["status"] == "FAILED"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("new_classification", "new_error", "expect_error"),
        [
            ("CODE ISSUE", "", None),
            (
                "",
                "peers could not classify: new reason",
                "peers could not classify: new reason",
            ),
        ],
    )
    async def test_reanalysis_updates_or_clears_analysis_error(
        self,
        test_client,
        new_classification: str,
        new_error: str,
        expect_error: str | None,
    ) -> None:
        """Classified re-analysis clears stale analysis_error; unclassified keeps its new reason."""
        job_id = f"job-reanalyze-err-{bool(new_classification)}"
        old = FailureAnalysis(
            test_name="tests.TestReAnalyze.test_err",
            error="ValueError",
            analysis=AnalysisDetail(),
            analysis_error="old reason",
        ).model_dump(mode="json")
        await self._seed_job(job_id, [old])
        new_analysis = FailureAnalysis(
            test_name=old["test_name"],
            error="ValueError",
            analysis=AnalysisDetail(classification=new_classification),
            analysis_error=new_error,
        )
        with (
            patch(
                "rootcoz.main.analyze_failure_group",
                new_callable=AsyncMock,
                return_value=[new_analysis],
            ),
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("rootcoz.main.RepositoryManager"),
        ):
            assert (
                test_client.post(f"/api/failures/{old['id']}/re-analyze").status_code
                == 202
            )
            stored = await self._wait_for_result(
                job_id,
                lambda s: (
                    "reanalysis_status" not in s["result"]["failures"][0]
                    and (
                        s["result"]["failures"][0]["analysis"].get("classification")
                        == new_classification
                        if new_classification
                        else s["result"]["failures"][0].get("analysis_error")
                        == new_error
                    )
                ),
            )
        failure = stored["result"]["failures"][0]
        if expect_error is None:
            assert failure["analysis"]["classification"] == new_classification
            assert "analysis_error" not in failure
        else:
            assert failure["analysis_error"] == expect_error
            assert "reanalysis_status" not in failure

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "expected_reanalysis_error", "expected_analysis_error"),
        [
            (
                RuntimeError("simulated analysis crash"),
                "Re-analysis failed unexpectedly. Check server logs for details.",
                "",
            ),
            (
                AnalysisIncompleteError(
                    "AI analysis incomplete: response has no usable classification"
                ),
                "AI analysis incomplete: response has no usable classification",
                "AI analysis incomplete: response has no usable classification",
            ),
        ],
    )
    async def test_reanalysis_failure_kind_comes_from_the_error_type(
        self,
        test_client,
        error: Exception,
        expected_reanalysis_error: str,
        expected_analysis_error: str,
    ) -> None:
        """Only a model-narration failure may write `analysis_error` (#399)."""
        job_id = "job-reanalyze-failure-kind"
        row = FailureAnalysis(
            test_name="tests.TestReAnalyze.test_failure_kind",
            error="ValueError",
            analysis=AnalysisDetail(),
        ).model_dump(mode="json")
        await self._seed_job(job_id, [row])
        with (
            patch(
                "rootcoz.main.analyze_failure_group",
                new_callable=AsyncMock,
                side_effect=error,
            ),
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("rootcoz.main.RepositoryManager"),
        ):
            assert (
                test_client.post(f"/api/failures/{row['id']}/re-analyze").status_code
                == 202
            )
            stored = await self._wait_for_result(
                job_id,
                lambda s: (
                    s["result"]["failures"][0].get("reanalysis_status") == "failed"
                ),
            )
        failure = stored["result"]["failures"][0]
        assert failure["reanalysis_error"] == expected_reanalysis_error
        assert failure.get("analysis_error") == expected_analysis_error

    @pytest.mark.asyncio
    async def test_re_analyze_of_a_failure_removed_before_the_patch_is_refused(
        self, test_client
    ) -> None:
        """A failure removed before the patch lands returns 404 and starts no background work."""
        fa = FailureAnalysis(
            test_name="tests.TestReAnalyze.test_removed",
            error="ValueError",
            analysis=AnalysisDetail(classification="CODE ISSUE"),
        )
        await self._seed_job("job-reanalyze-removed", [fa.model_dump(mode="json")])
        with (
            patch("rootcoz.main._find_failure_by_uuid_in_result", return_value=None),
            patch(
                "rootcoz.main._reanalyze_failure_background", new_callable=AsyncMock
            ) as background,
        ):
            response = test_client.post(f"/api/failures/{fa.id}/re-analyze")
        assert response.status_code == 404
        background.assert_not_called()
        stored = await storage.get_result("job-reanalyze-removed")
        assert "reanalysis_status" not in stored["result"]["failures"][0]

    @pytest.mark.asyncio
    async def test_reanalyze_usage_isolated_by_attempt_and_child(
        self, test_client
    ) -> None:
        """Re-analysis changes only its card; job totals retain all attempts; no network egress."""
        from pi_sidecar_client import AIResult, AITokenUsage

        from rootcoz.sources.base import CISourceResult
        from rootcoz.token_tracking import failure_group_usage, record_ai_usage

        job_id = "job-attempt-scopes"
        top = [
            FailureAnalysis(
                test_name=f"top-{index}",
                error="same error",
                error_signature="same-signature",
                analysis=AnalysisDetail(details="old"),
            ).model_dump(mode="json")
            for index in range(2)
        ]
        child_failure = FailureAnalysis(
            test_name="child",
            error="same error",
            error_signature="same-signature",
            analysis=AnalysisDetail(details="old"),
        ).model_dump(mode="json")
        await self._seed_job(
            job_id,
            top,
            extra_result={
                "child_job_analyses": [
                    {
                        "job_name": "runner",
                        "build_number": 7,
                        "failures": [child_failure],
                    }
                ]
            },
        )
        for child_name, child_build, tokens in (("", 0, 10), ("runner", 7, 20)):
            await storage.record_token_usage(
                job_id=job_id,
                ai_provider="claude",
                ai_model="opus",
                call_type="primary",
                input_tokens=tokens,
                error_signature="same-signature",
                child_job_name=child_name,
                child_build_number=child_build,
            )

        async def analyze_replacement(**kwargs):
            with failure_group_usage(kwargs["job_id"], "same-signature"):
                await record_ai_usage(
                    kwargs["job_id"],
                    AIResult(
                        success=True,
                        text="new",
                        usage=AITokenUsage(
                            input_tokens=5, provider="claude", model="opus"
                        ),
                    ),
                    "primary",
                )
            return [
                FailureAnalysis(
                    test_name=kwargs["failures"][0].test_name,
                    error="same error",
                    error_signature="same-signature",
                    analysis=AnalysisDetail(details="new"),
                )
            ]

        egress: list[Any] = []

        class _EgressBlocked(OSError):
            pass

        def _record(target: Any) -> None:
            egress.append(target)
            raise _EgressBlocked(f"blocked {target!r}")

        with (
            patch(
                "rootcoz.main.analyze_failure_group", side_effect=analyze_replacement
            ),
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("rootcoz.main.RepositoryManager"),
            patch(
                "rootcoz.sources.jenkins_source.JenkinsSource.refetch_context",
                new_callable=AsyncMock,
                return_value=CISourceResult(failures=[]),
            ) as refetch_context,
            patch.object(socket, "getaddrinfo", lambda h, p, *a, **k: _record((h, p))),
            patch.object(
                socket.socket, "connect", lambda s, addr, *a, **k: _record(addr)
            ),
            patch.object(
                socket.socket, "connect_ex", lambda s, addr, *a, **k: _record(addr)
            ),
        ):
            with socket.socket() as probe, pytest.raises(_EgressBlocked):
                probe.connect(("127.0.0.1", 9))
            egress.clear()

            for failure_id in (child_failure["id"], top[0]["id"]):
                assert (
                    test_client.post(
                        f"/api/failures/{failure_id}/re-analyze"
                    ).status_code
                    == 202
                )
                is_child = failure_id == child_failure["id"]
                stored = await self._wait_for_result(
                    job_id,
                    lambda s, _c=is_child: (
                        (
                            s["result"]["child_job_analyses"][0]["failures"][0]
                            if _c
                            else s["result"]["failures"][0]
                        )["analysis"]["details"]
                        == "new"
                    ),
                )
                current = stored["result"]
                target = (
                    current["child_job_analyses"][0]["failures"][0]
                    if is_child
                    else current["failures"][0]
                )
                assert target["usage_attempt"]
                assert target["token_usage"]["total_input_tokens"] == 5
                assert target["previous_analyses"][0]["token_usage"][
                    "total_input_tokens"
                ] == (20 if is_child else 10)
                assert "reanalysis_status" not in target["previous_analyses"][0]
                if is_child:
                    assert (
                        current["failures"][0]["token_usage"]["total_input_tokens"]
                        == 10
                    )
                    assert (
                        current["failures"][1]["token_usage"]["total_input_tokens"]
                        == 10
                    )

            first_attempt = current["failures"][0]["usage_attempt"]
            assert (
                test_client.post(f"/api/failures/{top[0]['id']}/re-analyze").status_code
                == 202
            )
            current = (
                await self._wait_for_result(
                    job_id,
                    lambda s: (
                        s["result"]["failures"][0].get("usage_attempt") != first_attempt
                    ),
                )
            )["result"]
            archived = current["failures"][0]["previous_analyses"][0]
            assert archived["usage_attempt"] == first_attempt
            assert archived["token_usage"]["total_input_tokens"] == 5
            assert "reanalysis_status" not in archived
            result = test_client.get(f"/results/{job_id}").json()["result"]
            assert result["token_usage"]["total_input_tokens"] == 45
            assert result["token_usage"]["total_calls"] == 5
            assert result["failures"][0]["token_usage"]["total_input_tokens"] == 5
            assert result["failures"][1]["token_usage"]["total_input_tokens"] == 10
            assert (
                result["child_job_analyses"][0]["failures"][0]["token_usage"][
                    "total_input_tokens"
                ]
                == 5
            )
            rows = await storage.get_token_usage_for_job(job_id)
            reanalyses = [r for r in rows if r["call_type"] == "reanalysis"]
            assert {r["failure_id"] for r in reanalyses} == {
                top[0]["id"],
                child_failure["id"],
            }
            child_call = next(
                r for r in reanalyses if r["failure_id"] == child_failure["id"]
            )
            assert (child_call["child_job_name"], child_call["child_build_number"]) == (
                "runner",
                7,
            )

            async def failing_replacement(**kwargs):
                with failure_group_usage(kwargs["job_id"], "same-signature"):
                    await record_ai_usage(
                        kwargs["job_id"],
                        AIResult(
                            success=True,
                            text="partial",
                            usage=AITokenUsage(input_tokens=5),
                        ),
                        "primary",
                    )
                raise RuntimeError("simulated analysis error")

            with patch(
                "rootcoz.main.analyze_failure_group", side_effect=failing_replacement
            ):
                assert (
                    test_client.post(
                        f"/api/failures/{top[0]['id']}/re-analyze"
                    ).status_code
                    == 202
                )
                result = (
                    await self._wait_for_result(
                        job_id,
                        lambda s: (
                            s["result"]["failures"][0].get("reanalysis_status")
                            == "failed"
                        ),
                    )
                )["result"]
            assert (
                result["failures"][0]["usage_attempt"]
                == current["failures"][0]["usage_attempt"]
            )
            assert result["failures"][0]["token_usage"]["total_input_tokens"] == 5
            assert result["token_usage"]["total_calls"] == 6
            assert result["token_usage"]["total_input_tokens"] == 50

        assert refetch_context.await_count == 1
        assert egress == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_history", [False, True])
    async def test_legacy_reanalysis_does_not_archive_mixed_primary_usage(
        self, test_client, has_history: bool
    ) -> None:
        from pi_sidecar_client import AIResult, AITokenUsage

        from rootcoz.token_tracking import failure_group_usage, record_ai_usage

        job_id = f"legacy-reanalysis-archive-{has_history}"
        failure = FailureAnalysis(
            test_name="old",
            error="same",
            error_signature="same",
            analysis=AnalysisDetail(details="prior"),
        ).model_dump(mode="json")
        if has_history:
            failure["previous_analyses"] = [{"analysis": {"details": "older"}}]
        for tokens in (10, 20):
            await storage.record_token_usage(
                job_id,
                "claude",
                "test",
                "primary",
                input_tokens=tokens,
                error_signature="same",
            )
        await self._seed_job(
            job_id, [failure, {"id": "sibling", "error_signature": "same"}]
        )
        await storage.patch_result_json(
            job_id,
            lambda r: r["failures"][0].update(token_usage={"total_input_tokens": 30}),
        )

        async def analyze_replacement(**kwargs):
            with failure_group_usage(kwargs["job_id"], "same"):
                await record_ai_usage(
                    kwargs["job_id"],
                    AIResult(
                        success=True, text="ok", usage=AITokenUsage(input_tokens=5)
                    ),
                    "primary",
                )
            return [
                FailureAnalysis(
                    test_name="old",
                    error="same",
                    error_signature="same",
                    analysis=AnalysisDetail(details="new"),
                )
            ]

        with (
            patch(
                "rootcoz.main.analyze_failure_group", side_effect=analyze_replacement
            ),
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("rootcoz.main.RepositoryManager"),
        ):
            assert (
                test_client.post(
                    f"/api/failures/{failure['id']}/re-analyze"
                ).status_code
                == 202
            )
            current = (
                await self._wait_for_result(
                    job_id,
                    lambda s: bool(s["result"]["failures"][0].get("usage_attempt")),
                )
            )["result"]
        target = current["failures"][0]
        assert target["token_usage"]["total_input_tokens"] == 5
        assert target["previous_analyses"][0].get("token_usage") is None
        assert current["failures"][1]["token_usage"] is None
        assert current["token_usage"]["total_input_tokens"] == 35
        assert current["token_usage"]["total_calls"] == 3

    @pytest.mark.asyncio
    async def test_reanalyze_additional_repo_persists_and_notifies_clone_progress(
        self, test_client, tmp_path, monkeypatch
    ) -> None:
        from rootcoz.engine.core import set_progress_callback

        fa = FailureAnalysis(
            test_name="test_clone",
            error="failure",
            analysis=AnalysisDetail(details="old"),
        )
        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "reanalyze.db")
        await storage.init_db()
        await self._seed_job(
            "job-clone",
            [fa.model_dump(mode="json")],
            request_params={
                "ai_provider": "claude",
                "ai_model": "opus",
                "submitted_by": "admin",
                "additional_repos": [
                    {"name": "extra", "url": "https://example.com/extra"}
                ],
            },
        )
        events: list[str] = []
        set_progress_callback(events.append)
        new = FailureAnalysis(
            test_name="test_clone",
            error="failure",
            analysis=AnalysisDetail(details="new"),
        )
        try:
            with (
                patch("rootcoz.main.RepositoryManager") as manager,
                patch("rootcoz.main.copy_rootcoz_pi_resources"),
                patch(
                    "rootcoz.engine.core.asyncio.to_thread",
                    side_effect=_scoped_to_thread(
                        lambda func: func is manager.return_value.clone_into,
                        AsyncMock(return_value=tmp_path / "extra"),
                    ),
                ),
                patch(
                    "rootcoz.main.analyze_failure_group",
                    new_callable=AsyncMock,
                    return_value=[new],
                ),
                patch(
                    "rootcoz.main._create_ai_auth_header",
                    new_callable=AsyncMock,
                    return_value="",
                ),
            ):
                assert (
                    test_client.post(f"/api/failures/{fa.id}/re-analyze").status_code
                    == 202
                )
                stored = await self._wait_for_result(
                    "job-clone",
                    lambda s: (
                        s["result"]["failures"][0]["analysis"].get("details") == "new"
                    ),
                )
            assert stored["result"]["cloning_repos"] == []
            assert any(
                e["repos"] == ["extra"] for e in stored["result"]["progress_log"]
            )
            assert events.count("job-clone") >= 2
            assert stored["result"].get("progress_phase") != "cloning"
        finally:
            set_progress_callback(lambda _job: None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["completed", "failed"])
    @pytest.mark.parametrize("clone_fails", [False, True])
    async def test_reanalyze_test_repo_records_clone_outcome(
        self, test_client, tmp_path, monkeypatch, clone_fails: bool, status: str
    ) -> None:
        from rootcoz.engine.core import set_progress_callback

        fa = FailureAnalysis(
            test_name="test_clone",
            error="failure",
            analysis=AnalysisDetail(details="old"),
        )
        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "reanalyze-tests.db")
        await storage.init_db()
        await self._seed_job(
            "job-tests-clone",
            [fa.model_dump(mode="json")],
            status=status,
            request_params={
                "ai_provider": "claude",
                "ai_model": "opus",
                "submitted_by": "admin",
                "tests_repo_url": "https://user:secret@example.com/tests",  # pragma: allowlist secret
                "tests_repo_ref": "main",
            },
        )
        new = FailureAnalysis(
            test_name="test_clone",
            error="failure",
            analysis=AnalysisDetail(details="new"),
        )
        events: list[str] = []
        set_progress_callback(events.append)
        try:
            with (
                patch("rootcoz.main.RepositoryManager") as manager,
                patch("rootcoz.main.copy_rootcoz_pi_resources"),
                patch(
                    "rootcoz.main.analyze_failure_group",
                    new_callable=AsyncMock,
                    return_value=[new],
                ),
                patch(
                    "rootcoz.main._create_ai_auth_header",
                    new_callable=AsyncMock,
                    return_value="",
                ),
            ):
                manager.return_value.create_workspace.return_value = (
                    tmp_path / "workspace"
                )
                if clone_fails:
                    manager.return_value.clone_into.side_effect = RuntimeError(
                        "clone failed"
                    )
                assert (
                    test_client.post(f"/api/failures/{fa.id}/re-analyze").status_code
                    == 202
                )
                stored = await self._wait_for_result(
                    "job-tests-clone",
                    lambda s: (
                        s["result"]["failures"][0]["analysis"].get("details") == "new"
                    ),
                )
            result = stored["result"]
            assert result["cloning_repos"] == []
            assert stored["status"] == status
            assert [
                (e["repo"], e["state"], e["url"], e["ref"])
                for e in result["progress_log"]
            ] == [
                ("tests", "cloning", "https://example.com/tests", "main"),
                (
                    "tests",
                    "failed" if clone_fails else "cloned",
                    "https://example.com/tests",
                    "main",
                ),
            ]
            assert events.count("job-tests-clone") >= 2
            assert "secret" not in str(result["progress_log"])
        finally:
            set_progress_callback(lambda _job: None)

    @pytest.mark.asyncio
    async def test_two_failures_reanalyze_same_repo_concurrently(
        self, test_client, tmp_path, monkeypatch
    ) -> None:
        from threading import Event

        failures = [
            FailureAnalysis(
                test_name=name, error="failure", analysis=AnalysisDetail(details="old")
            )
            for name in ("one", "two")
        ]
        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "concurrent-reanalysis.db")
        await storage.init_db()
        await self._seed_job(
            "job-concurrent",
            [fa.model_dump(mode="json") for fa in failures],
            status="failed",
            request_params={
                "ai_provider": "claude",
                "ai_model": "opus",
                "submitted_by": "admin",
                "tests_repo_url": "https://example.com/tests",
                "tests_repo_ref": "main",
            },
            extra_result={"progress_phase": "failed"},
        )
        entered, release = Event(), Event()
        cloned = 0

        async def clone(*_args, **_kwargs):
            nonlocal cloned
            cloned += 1
            if cloned == 2:
                entered.set()
            while not release.is_set():
                await asyncio.sleep(0.01)

        new = [
            FailureAnalysis(
                test_name=fa.test_name,
                error="failure",
                analysis=AnalysisDetail(details="new"),
            )
            for fa in failures
        ]
        with (
            patch("rootcoz.main.RepositoryManager") as manager,
            patch("rootcoz.main.copy_rootcoz_pi_resources"),
            patch(
                "rootcoz.main.asyncio.to_thread",
                side_effect=_scoped_to_thread(
                    lambda func: func is manager.return_value.clone_into, clone
                ),
            ),
            patch(
                "rootcoz.main.analyze_failure_group",
                new_callable=AsyncMock,
                side_effect=lambda *_a, **_k: new,
            ),
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
        ):
            manager.return_value.create_workspace.return_value = tmp_path / "workspace"
            try:
                for fa in failures:
                    assert (
                        test_client.post(
                            f"/api/failures/{fa.id}/re-analyze"
                        ).status_code
                        == 202
                    )
                for _ in range(50):
                    if entered.is_set():
                        break
                    await asyncio.sleep(0.1)
                assert entered.is_set()
                running = (await storage.get_result("job-concurrent"))["result"]
                assert running["cloning_repos"] == ["tests"]
                assert (
                    len([e for e in running["progress_log"] if e["state"] == "cloning"])
                    == 2
                )
                # Regression guard (#813): unrelated background to_thread calls
                # must forward immediately rather than blocking on ``release``.
                from rootcoz.main import _purge_legacy_http_tools_dumps

                bg_dir = tmp_path / "bg-reclaim"
                bg_dir.mkdir()
                bg_dump = bg_dir / ".stale.rootcoz-http-tools.json"
                bg_dump.write_text("{}", encoding="utf-8")
                await asyncio.wait_for(
                    asyncio.to_thread(_purge_legacy_http_tools_dumps, bg_dir),
                    timeout=2.0,
                )
                assert not bg_dump.exists()
            finally:
                release.set()
            stored = await self._wait_for_result(
                "job-concurrent",
                lambda s: (
                    len(
                        [
                            e
                            for e in s["result"]["progress_log"]
                            if e["state"] == "cloned"
                        ]
                    )
                    == 2
                ),
            )
            assert stored["status"] == "failed"
            assert stored["result"]["cloning_repos"] == []

    @pytest.mark.asyncio
    async def test_reanalyze_cancelled_test_repo_records_terminal_clone(
        self, tmp_path, monkeypatch
    ) -> None:
        from threading import Event

        from rootcoz.main import _reanalyze_failure_background

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "cancel-tests.db")
        await storage.init_db()
        await storage.save_result(
            "job-cancel-tests",
            "",
            "completed",
            {"failures": [{"id": "failure-id", "reanalysis_status": "running"}]},
        )
        started, release, finished = Event(), Event(), Event()

        def clone(*_args, **_kwargs):
            started.set()
            release.wait()
            finished.set()

        task = None
        try:
            with (
                patch("rootcoz.main.RepositoryManager") as manager,
                patch(
                    "rootcoz.main._create_ai_auth_header",
                    new_callable=AsyncMock,
                    return_value="",
                ),
            ):
                manager.return_value.create_workspace.return_value = (
                    tmp_path / "workspace"
                )
                manager.return_value.clone_into.side_effect = clone
                task = asyncio.create_task(
                    _reanalyze_failure_background(
                        "job-cancel-tests",
                        "failure-id",
                        {},
                        "claude",
                        "opus",
                        None,
                        "",
                        None,
                        0,
                        "https://example.com/tests",
                        "main",
                        "",
                        None,
                        "admin",
                        1,
                    )
                )
                assert await asyncio.to_thread(started.wait, 2)
                task.cancel()
                await asyncio.sleep(0.05)
                assert not finished.is_set() and not task.done()
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done() and not manager.return_value.cleanup.called
                running = (await storage.get_result("job-cancel-tests"))["result"]
                assert running["cloning_repos"] == ["tests"]
                assert [e["state"] for e in running["progress_log"]] == ["cloning"]
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
                assert finished.is_set()
                for _ in range(200):
                    if manager.return_value.cleanup.called:
                        break
                    await asyncio.sleep(0.01)
                manager.return_value.cleanup.assert_called_once()
            result = (await storage.get_result("job-cancel-tests"))["result"]
            assert result["cloning_repos"] == []
            assert [(e["repo"], e["state"]) for e in result["progress_log"]] == [
                ("tests", "cloning"),
                ("tests", "cancelled"),
            ]
        finally:
            release.set()
            if task is not None and not task.done():
                with pytest.raises(asyncio.CancelledError):
                    await task

    @pytest.mark.parametrize(
        ("failure", "stderr_message", "expected_cause"),
        [
            ("git", "Authentication failed", "Authentication failed"),
            ("basic", "Authentication failed", "Authentication failed"),
            (
                "git",
                "Remote branch missing not found in upstream origin",
                "Branch or ref not found",
            ),
            (
                "git",
                "pathspec 'missing' did not match any file(s) known to git",
                "Branch or ref not found",
            ),
            (
                "git",
                "SSL certificate problem: certificate verify failed",
                "SSL verification failed",
            ),
            ("git", "Permission denied (publickey)", "Permission denied"),
            (
                "git",
                "Could not resolve host: example.com",
                "Network DNS resolution failed",
            ),
            ("git", "repository not found", "Repository not found"),
            ("git", "unexpected failure", "Git command failed"),
            ("invalid_url", "", "Invalid repository URL scheme"),
            ("unknown", "", "Clone worker failed"),
        ],
    )
    @pytest.mark.asyncio
    async def test_reanalyze_cancelled_clone_logs_safe_cause_and_frames(
        self, tmp_path, monkeypatch, failure, stderr_message, expected_cause
    ) -> None:
        from threading import Event

        from git.exc import GitCommandError

        from rootcoz.main import _reanalyze_failure_background
        from rootcoz.repository import _validate_repo_url

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "cancel-failed.db")
        await storage.init_db()
        await storage.save_result(
            "job-cancel-failed",
            "",
            "completed",
            {"failures": [{"id": "failure-id", "reanalysis_status": "running"}]},
        )
        started, release = Event(), Event()
        secret = "clone-secret-12345"  # pragma: allowlist secret
        userinfo = "alice:password"  # pragma: allowlist secret
        url = (
            f"{'ftp' if failure == 'invalid_url' else 'https'}://{userinfo}"
            "@example.com/tests?access_token={secret}"
        )

        def clone(*_args, **_kwargs):
            started.set()
            release.wait(2)
            if failure == "invalid_url":
                _validate_repo_url(url)
            if failure == "unknown":
                raise RuntimeError(f"unexpected credential opaque-secret-789 in {url}")
            raise GitCommandError(
                "git clone https://x-token-auth:{secret}@example.com/tests",
                128,
                stderr=(
                    f"fatal: {stderr_message} for '{url}'; "
                    + (
                        "Authorization: Basic dXNlcjpwYXNz; opaque-secret-789"
                        if failure == "basic"
                        else "Authorization: Bearer other-secret-456; api_key=extra-secret-789"
                    )
                ),
            )

        with (
            patch("rootcoz.main.RepositoryManager") as manager,
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("rootcoz.engine.core.logger.warning") as warning,
        ):
            manager.return_value.create_workspace.return_value = tmp_path / "workspace"
            manager.return_value.clone_into.side_effect = clone
            task = asyncio.create_task(
                _reanalyze_failure_background(
                    "job-cancel-failed",
                    "failure-id",
                    {},
                    "claude",
                    "opus",
                    None,
                    "",
                    None,
                    0,
                    url,
                    "main",
                    secret,
                    None,
                    "admin",
                    1,
                )
            )
            try:
                assert await asyncio.to_thread(started.wait, 2)
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        log = "\n".join(str(a) for c in warning.call_args_list for a in c.args)
        assert " in clone" in log and "[path]:" in log and expected_cause in log
        assert (
            "GitCommandError"
            if failure in ("git", "basic")
            else "ValueError"
            if failure == "invalid_url"
            else "RuntimeError"
        ) in log
        for leaked in (
            secret,
            "example.com",
            "ftp://",
            "opaque-secret-789",
            "dXNlcjpwYXNz",
            "alice",
            "password",
            "access_token=",
            "x-token-auth",
            "other-secret-456",
            "extra-secret-789",
        ):
            assert leaked not in log
        assert all(not c.kwargs.get("exc_info") for c in warning.call_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tests_repo_url", "expected_status"),
        [("https://github.com/org/tests", 202), ("", 400)],
    )
    async def test_re_analyze_failure_empty_ai_defers_only_with_tests_repo(
        self, test_client, tests_repo_url: str, expected_status: int
    ) -> None:
        """Empty stored AI is accepted only when a tests repo can supply settings.json."""
        fa = FailureAnalysis(
            test_name="tests.TestDeferAi.test_one",
            error="ValueError",
            analysis=AnalysisDetail(classification="CODE ISSUE"),
        )
        req_params: dict[str, Any] = {
            "ai_provider": "",
            "ai_model": "",
            "submitted_by": "admin",
        }
        if tests_repo_url:
            req_params["tests_repo_url"] = tests_repo_url
        await self._seed_job(
            f"job-reanalyze-defer-{bool(tests_repo_url)}",
            [fa.model_dump(mode="json")],
            request_params=req_params,
        )
        with (
            patch(
                "rootcoz.main.analyze_failure_group",
                new_callable=AsyncMock,
                return_value=[fa],
            ),
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("rootcoz.main.RepositoryManager"),
        ):
            response = test_client.post(f"/api/failures/{fa.id}/re-analyze")
        assert response.status_code == expected_status
        if expected_status == 202:
            assert response.json()["status"] == "accepted"
        else:
            assert "AI" in response.json()["detail"]

    @pytest.mark.parametrize(
        ("token", "email", "sa_token", "expected_mode", "active_field", "expected_val"),
        [
            ("", "", "", None, None, None),
            ("user-token", "", "", "pat", "jira_pat", "user-token"),
            (
                "user-token",
                "user@example.com",
                "",
                None,
                "jira_api_token",
                "user-token",
            ),
            ("", "", "ATST-user-token", "atst", "jira_atst_token", "ATST-user-token"),
            (
                "ATST-user-token",
                "user@example.com",
                "",
                "atst",
                "jira_atst_token",
                "ATST-user-token",
            ),
            ("ATST-user-token", "", "", "atst", "jira_atst_token", "ATST-user-token"),
            (
                "ATST-user-token",
                "",
                "ATOA-user-secret",
                "oauth",
                "jira_oauth_client_secret",
                "ATOA-user-secret",
            ),
            (
                "user-token",
                "user@example.com",
                "ATOA-user",
                "oauth",
                "jira_oauth_client_secret",
                "ATOA-user",
            ),
            (
                "user-token",
                "user@example.com",
                "not-atoa",
                None,
                "jira_api_token",
                "user-token",
            ),
            (
                "ATOA-user-secret",
                "user@example.com",
                "",
                "oauth",
                "jira_oauth_client_secret",
                "ATOA-user-secret",
            ),
        ],
    )
    def test_build_effective_jira_settings_precedence_and_immutability(
        self,
        token: str,
        email: str,
        sa_token: str,
        expected_mode: str | None,
        active_field: str | None,
        expected_val: str | None,
    ) -> None:
        """_build_effective_jira_settings routes PAT/Basic/ATST/OAuth cleanly without mutating base."""
        from rootcoz.jira import resolve_jira_connection
        from rootcoz.main import _build_effective_jira_settings

        base = Settings(
            jira_cloud_url="https://jira.example.com",
            jira_server_url="https://jira.example.com",
            jira_email="server@example.com",
            jira_api_token=SecretStr("server-api-token"),
            jira_pat=SecretStr("server-pat"),
            jira_oauth_client_secret=SecretStr("ATOA-server-secret"),
            atlassian_oauth_client_id="client-id",
            atlassian_oauth_cloud_id="cloud-id",
            jira_project_key="TEST",
        )
        result = _build_effective_jira_settings(
            base, token, email, user_jira_sa_token=sa_token
        )
        # Base instance is never mutated
        assert base.jira_pat.get_secret_value() == "server-pat"
        assert base.jira_email == "server@example.com"

        if active_field is None:
            assert result is base
            return

        if expected_mode is not None:
            assert result.jira_auth_mode == expected_mode
        assert getattr(result, active_field).get_secret_value() == expected_val
        for other in (
            "jira_pat",
            "jira_api_token",
            "jira_atst_token",
            "jira_oauth_client_secret",
        ):
            if other != active_field:
                assert getattr(result, other) is None
        if active_field == "jira_api_token":
            assert result.jira_email == email
        else:
            assert result.jira_email is None
        if expected_mode == "atst":
            conn = resolve_jira_connection(result)
            assert conn.mode == "atst"
            assert conn.api_base == "https://api.atlassian.com/ex/jira/cloud-id"
            assert conn.headers["Authorization"] == f"Bearer {expected_val}"


class TestValidateToken:
    """Tests for POST /api/validate-token."""

    @staticmethod
    def _mock_http(get_resp=None, *, get_side_effect=None, post_resp=None):
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get = AsyncMock(return_value=get_resp, side_effect=get_side_effect)
        mock_client.post = AsyncMock(return_value=post_resp)
        return mock_client

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("token_type", "token", "http_status", "expected_http", "expected_valid"),
        [
            ("github", "ghp_valid", 200, 200, True),
            ("github", "ghp_invalid", 401, 200, False),
            ("bitbucket", "some-token", None, 422, None),
        ],
    )
    async def test_github_and_unknown_token_validation(
        self,
        test_client,
        token_type: str,
        token: str,
        http_status: int | None,
        expected_http: int,
        expected_valid: bool | None,
    ):
        mock_resp = MagicMock(status_code=http_status)
        if http_status == 200:
            mock_resp.raise_for_status = MagicMock()
            mock_resp.json.return_value = {"login": "testuser"}
        elif http_status == 401:
            mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
                "Unauthorized", request=MagicMock(), response=mock_resp
            )
        with patch(
            "rootcoz.main.httpx.AsyncClient", return_value=self._mock_http(mock_resp)
        ):
            resp = test_client.post(
                "/api/validate-token",
                json={"token_type": token_type, "token": token},
                headers=_ADMIN_AUTH_HEADERS,
            )
        assert resp.status_code == expected_http
        if expected_valid is True:
            assert (
                resp.json()["valid"] is True and resp.json()["username"] == "testuser"
            )
        elif expected_valid is False:
            assert (
                resp.json()["valid"] is False
                and "Invalid token" in resp.json()["message"]
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case", "settings_kwargs", "payload", "forbidden"),
        [
            (
                "no_url",
                None,
                {"token_type": "jira", "token": "jira-token"},
                ["auth method"],
            ),
            (
                "pat_deployment_basic_token",
                {
                    "jira_auth_mode": "pat",
                    "jira_server_url": "https://jira.example.com",
                    "jira_pat": SecretStr("server-pat"),
                    "jira_project_key": "PROJ",
                },
                {
                    "token_type": "jira",
                    "token": "basic-shaped-token",
                    "email": "me@example.com",
                },
                ["saved", "jira_server_url"],
            ),
            (
                "atoa_no_client_id",
                {"atlassian_oauth_cloud_id": "cloud-id-123"},
                {"token_type": "jira", "token": "ATOA-user-secret"},
                ["atlassian_oauth_client_id"],
            ),
            (
                "atoa_unresolvable_cloud_id",
                {
                    "jira_site_url": "https://myorg.atlassian.net",
                    "atlassian_oauth_client_id": "test-client-id",
                },
                {"token_type": "jira", "token": "ATOA-user-secret"},
                ["cloud ID"],
            ),
        ],
    )
    async def test_jira_unresolved_api_base_answers_single_sentence(
        self,
        test_client,
        case: str,
        settings_kwargs: dict[str, Any] | None,
        payload: dict[str, str],
        forbidden: list[str],
    ):
        """Every unresolved Jira target returns jira_api_base_unresolved_message() without internal fields."""
        import rootcoz.jira as jira_module
        from rootcoz.main import app, get_settings

        jira_module._cloud_id_cache.clear()
        if settings_kwargs is not None:
            app.dependency_overrides[get_settings] = lambda: _build_wait_settings(
                **settings_kwargs
            )
        http_patch = (
            patch(
                "rootcoz.jira.httpx.AsyncClient",
                return_value=self._mock_http(
                    get_side_effect=httpx.ConnectError("refused")
                ),
            )
            if case == "atoa_unresolvable_cloud_id"
            else nullcontext()
        )
        try:
            with http_patch:
                resp = test_client.post(
                    "/api/validate-token", json=payload, headers=_ADMIN_AUTH_HEADERS
                )
        finally:
            app.dependency_overrides.pop(get_settings, None)
            jira_module._cloud_id_cache.clear()
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is False
        assert data["message"] == jira_api_base_unresolved_message()
        for bad in forbidden:
            assert bad not in data["message"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["atoa_ok", "atoa_mint_401", "atst_ok"])
    async def test_jira_sa_and_atst_gateway_validation(self, test_client, case: str):
        """ATOA mints via client_credentials; mint 401 fails clearly; ATST sends Bearer directly."""
        import rootcoz.jira as jira_module
        from rootcoz.main import app, get_settings

        jira_module._sa_token_cache.clear()
        jira_module._cloud_id_cache.clear()
        scoped = _build_wait_settings(
            atlassian_oauth_cloud_id="cloud-id-123",
            jira_site_url="https://myorg.atlassian.net",
            atlassian_oauth_client_id="test-client-id",
        )
        app.dependency_overrides[get_settings] = lambda: scoped
        try:
            mint_resp = httpx.Response(
                401 if case == "atoa_mint_401" else 200,
                json=(
                    {"error": "invalid_client"}
                    if case == "atoa_mint_401"
                    else {"access_token": "minted-user-token", "expires_in": 3600}
                ),
                request=httpx.Request("POST", "https://auth.atlassian.com/oauth/token"),
            )
            proj_resp = MagicMock(status_code=200)
            proj_resp.raise_for_status = MagicMock()
            proj_resp.json.return_value = [{"key": "PROJ"}]
            mock_client = self._mock_http(proj_resp, post_resp=mint_resp)
            token = "ATST-user-token" if case == "atst_ok" else "ATOA-user-secret"
            with patch("rootcoz.main.httpx.AsyncClient", return_value=mock_client):
                resp = test_client.post(
                    "/api/validate-token",
                    json={"token_type": "jira", "token": token},
                    headers=_ADMIN_AUTH_HEADERS,
                )
            assert resp.status_code == 200
            data = resp.json()
            if case == "atoa_mint_401":
                assert data["valid"] is False
                assert "HTTP 401" in data["message"]
                assert "check client ID and secret" in data["message"]
            else:
                assert data["valid"] is True and data["username"] == "service account"
                assert (
                    mock_client.get.call_args.args[0]
                    == "https://api.atlassian.com/ex/jira/cloud-id-123/rest/api/3/project"
                )
                auth_header = mock_client.get.call_args.kwargs["headers"][
                    "Authorization"
                ]
                if case == "atoa_ok":
                    assert (
                        mock_client.post.call_args.kwargs["json"]["grant_type"]
                        == "client_credentials"
                    )
                    assert mock_client.get.call_args.kwargs["params"] == {
                        "maxResults": 1
                    }
                    assert auth_header == "Bearer minted-user-token"
                else:
                    assert "ATST" in data["message"]
                    assert auth_header == "Bearer ATST-user-token"
                    assert mock_client.post.await_count == 0
        finally:
            app.dependency_overrides.pop(get_settings, None)
            jira_module._sa_token_cache.clear()
            jira_module._cloud_id_cache.clear()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "case",
            "gitlab_url",
            "submitted_token",
            "http_result",
            "expected_valid",
        ),
        [
            (
                "valid_200",
                "https://gitlab.example.com",
                "gitlab-val-token-01",  # pragma: allowlist secret
                httpx.Response(200, json={"username": "gl-alice"}),
                True,
            ),
            (
                "invalid_401",
                "https://gitlab.example.com",
                "gitlab-val-token-02",  # pragma: allowlist secret
                httpx.Response(401, json={"message": "401 Unauthorized"}),
                False,
            ),
            (
                "invalid_403",
                "https://gitlab.example.com",
                "gitlab-val-token-03",  # pragma: allowlist secret
                httpx.Response(403, json={"message": "403 Forbidden"}),
                False,
            ),
            (
                "missing_url",
                "",
                "gitlab-val-token-04",  # pragma: allowlist secret
                None,
                False,
            ),
            (
                "empty_token_no_server_fallback",
                "https://gitlab.example.com",
                "   ",
                None,
                False,
            ),
            (
                "connect_error_no_leak",
                "https://gitlab.example.com",
                "gitlab-val-token-05",  # pragma: allowlist secret
                httpx.ConnectError("refused gitlab-val-token-05"),
                False,
            ),
            (
                "non_ascii_token",
                "https://gitlab.example.com",
                "glpat-café",  # pragma: allowlist secret
                None,
                False,
            ),
            (
                "invalid_url_exc",
                "https://gitlab.example.com",
                "gitlab-val-token-06",  # pragma: allowlist secret
                httpx.InvalidURL(
                    "Invalid port: https://user:secret-url-leak@gitlab.bad:99999"  # pragma: allowlist secret
                ),
                False,
            ),
        ],
    )
    async def test_gitlab_token_validation(
        self,
        test_client,
        caplog,
        case: str,
        gitlab_url: str,
        submitted_token: str,
        http_result: httpx.Response | BaseException | None,
        expected_valid: bool,
    ):
        """GitLab token validation probes <gitlab_url>/api/v4/user, never falls back to server token, and never leaks secrets."""
        from rootcoz.main import app, get_settings

        server_token = "gitlab-server-token-99"  # pragma: allowlist secret
        scoped = _build_wait_settings(
            gitlab_url=gitlab_url,
            gitlab_token=SecretStr(server_token),
            gitlab_ssl_verify=False,
        )
        app.dependency_overrides[get_settings] = lambda: scoped
        patcher, mock_cls = TestIntegrationConnectionEndpoints._mock_async_client(
            http_result, target="rootcoz.gitlab.httpx.AsyncClient"
        )
        try:
            with capture_main_logs(caplog, logging.DEBUG), patcher:
                resp = test_client.post(
                    "/api/validate-token",
                    json={"token_type": "gitlab", "token": submitted_token},
                    headers=_ADMIN_AUTH_HEADERS,
                )
        finally:
            app.dependency_overrides.pop(get_settings, None)

        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is expected_valid
        assert data["message"]
        if expected_valid:
            assert data["username"] == "gl-alice"
        else:
            assert not data.get("username")

        logged = "\n".join(r.getMessage() for r in caplog.records)
        for secret in (
            server_token,
            submitted_token.strip(),
            "secret-url-leak",
            "gitlab.bad",
        ):
            if secret:
                assert secret not in resp.text and secret not in logged
        if case == "invalid_url_exc":
            assert gitlab_url not in resp.text

        inst = mock_cls.return_value.__aenter__.return_value
        if http_result is None:
            mock_cls.assert_not_called()
            inst.get.assert_not_called()
        else:
            assert mock_cls.call_args.kwargs["verify"] is False
            assert mock_cls.call_args.kwargs["follow_redirects"] is False
            assert (
                inst.get.call_args.args[0] == "https://gitlab.example.com/api/v4/user"
            )
            assert inst.get.call_args.kwargs["headers"] == {
                "PRIVATE-TOKEN": submitted_token
            }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "case",
            "server_gitlab_url",
            "expected_gitlab_url",
            "expect_http",
            "expected_valid",
        ),
        [
            pytest.param(
                "mismatched-host",
                "https://gitlab-b.example.com",
                "https://gitlab-a.example.com",
                False,
                False,
                id="mismatched-host-refuses-without-http",
            ),
            pytest.param(
                "server-cleared",
                "",
                "https://gitlab-a.example.com",
                False,
                False,
                id="server-url-cleared-refuses-without-http",
            ),
            pytest.param(
                "server-added-after-load",
                "https://gitlab-b.example.com",
                "",
                False,
                False,
                id="server-url-set-after-empty-load-refuses-without-http",
            ),
            pytest.param(
                "canonical-match",
                "https://gitlab.example.com",
                "https://GITLAB.EXAMPLE.COM:443/",
                True,
                True,
                id="canonical-match-probes-server-url",
            ),
        ],
    )
    async def test_gitlab_token_validation_expected_gitlab_url(
        self,
        test_client,
        case: str,
        server_gitlab_url: str,
        expected_gitlab_url: str,
        expect_http: bool,
        expected_valid: bool,
    ):
        """POST /api/validate-token refuses mismatched expected_gitlab_url with zero HTTP calls."""
        from rootcoz.main import app, get_settings

        scoped = _build_wait_settings(
            gitlab_url=server_gitlab_url,
            gitlab_ssl_verify=False,
        )
        app.dependency_overrides[get_settings] = lambda: scoped
        http_resp = (
            httpx.Response(
                200,
                json={"username": "gl-alice"},
                request=httpx.Request("GET", f"{server_gitlab_url}/api/v4/user"),
            )
            if expect_http
            else None
        )
        patcher, mock_cls = TestIntegrationConnectionEndpoints._mock_async_client(
            http_resp, target="rootcoz.gitlab.httpx.AsyncClient"
        )
        try:
            with patcher:
                resp = test_client.post(
                    "/api/validate-token",
                    json={
                        "token_type": "gitlab",
                        "token": "gl-validate-token-123",  # pragma: allowlist secret
                        "expected_gitlab_url": expected_gitlab_url,
                    },
                    headers=_ADMIN_AUTH_HEADERS,
                )
        finally:
            app.dependency_overrides.pop(get_settings, None)

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["valid"] is expected_valid
        inst = mock_cls.return_value.__aenter__.return_value
        if expect_http:
            assert data["username"] == "gl-alice"
            assert inst.get.call_args.args[0] == f"{server_gitlab_url}/api/v4/user"
        else:
            mock_cls.assert_not_called()
            inst.get.assert_not_called()


class TestJiraPickerEndpoints:
    """Tests for POST /api/jira-projects and POST /api/jira-security-levels."""

    @staticmethod
    def _mock_jira_client(method_name: str, return_value: list[dict[str, Any]]):
        mock_client = AsyncMock()
        setattr(mock_client, method_name, AsyncMock(return_value=return_value))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        return mock_client

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "body"),
        [
            ("/api/jira-projects", {}),
            ("/api/jira-security-levels", {"project_key": "PROJ"}),
        ],
    )
    @pytest.mark.parametrize("case", ["no_url", "no_token", "empty_effective_url"])
    async def test_unconfigured_or_empty_effective_url_returns_empty(
        self, test_client, endpoint: str, body: dict[str, str], case: str
    ):
        from rootcoz.main import app, get_settings

        headers = _ADMIN_AUTH_HEADERS
        if case != "no_url":
            app.dependency_overrides[get_settings] = lambda: _build_wait_settings(
                jira_auth_mode="basic",
                jira_cloud_url="https://jira-cloud.example.com",
                jira_server_url="",
            )
        if case == "empty_effective_url":
            headers = await _tracker_user(
                f"picker-empty-{endpoint[-6:]}", jira_token="tok"
            )
        try:
            with patch("rootcoz.main.JiraClient") as MockJiraClient:
                resp = test_client.post(endpoint, json=body, headers=headers)
            assert resp.status_code == 200 and resp.json() == []
            MockJiraClient.assert_not_called()
        finally:
            app.dependency_overrides.pop(get_settings, None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "body", "extra_tokens"),
        [
            ("/api/jira-projects", {}, {}),
            ("/api/jira-projects", {}, {"jira_token": "user-pat"}),
            ("/api/jira-security-levels", {"project_key": "PROJ"}, {}),
        ],
    )
    async def test_legacy_sa_token_rejected(
        self,
        test_client,
        endpoint: str,
        body: dict[str, str],
        extra_tokens: dict[str, str],
    ):
        headers = await _tracker_user(
            f"picker-legacy-{endpoint[-6:]}-{bool(extra_tokens)}",
            jira_sa_token="legacy-secret-token",  # pragma: allowlist secret
            **extra_tokens,
        )
        resp = test_client.post(endpoint, json=body, headers=headers)
        assert resp.status_code == 400
        assert "not a recognized" in resp.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "user_tokens",
        [
            {"jira_sa_token": "ATST-user-token"},  # pragma: allowlist secret
            {
                "jira_token": "user-pat",  # pragma: allowlist secret
                "jira_sa_token": "ATST-user-token",  # pragma: allowlist secret
            },
            {
                "jira_token": "ATST-user-token",  # pragma: allowlist secret
                "jira_email": "user@example.com",
            },
        ],
    )
    async def test_atst_token_routes_to_atst_mode(
        self, test_client, user_tokens: dict[str, str]
    ):
        from rootcoz.main import app, get_settings

        app.dependency_overrides[get_settings] = lambda: _build_wait_settings(
            jira_auth_mode="basic",
            jira_cloud_url="https://jira-cloud.example.com",
            atlassian_oauth_cloud_id="cloud-id-123",
        )
        headers = await _tracker_user(
            f"picker-atst-{len(user_tokens)}-{bool('jira_email' in user_tokens)}",
            **user_tokens,
        )
        try:
            mock_client = self._mock_jira_client(
                "list_projects", [{"key": "PROJ", "name": "My Project"}]
            )
            with patch("rootcoz.main.JiraClient", return_value=mock_client) as MockCls:
                resp = test_client.post("/api/jira-projects", json={}, headers=headers)
            assert resp.status_code == 200
            assert any(p["key"] == "PROJ" for p in resp.json())
            effective = MockCls.call_args.args[0]
            assert effective.jira_auth_mode == "atst"
            assert effective.jira_atst_token.get_secret_value() == "ATST-user-token"
            assert effective.jira_email is None
        finally:
            app.dependency_overrides.pop(get_settings, None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "method_name", "payload", "expected_items"),
        [
            (
                "/api/jira-projects",
                "list_projects",
                {"query": "PRO", "jira_token": "body-tok"},
                [{"key": "PROJ", "name": "My Project"}],
            ),
            (
                "/api/jira-security-levels",
                "list_security_levels",
                {
                    "project_key": "PROJ",
                    "jira_token": "body-tok",
                    "jira_sa_token": "ATOA-body",
                },
                [{"id": "10", "name": "Internal", "description": "Internal only"}],
            ),
        ],
    )
    async def test_pickers_use_effective_method_url_and_row_credentials(
        self,
        test_client,
        endpoint: str,
        method_name: str,
        payload: dict[str, str],
        expected_items: list[dict[str, Any]],
    ):
        """Server basic URL empty + user PAT row uses effective server URL and ignores body tokens."""
        from rootcoz.main import app, get_settings

        app.dependency_overrides[get_settings] = lambda: _build_wait_settings(
            jira_auth_mode="basic",
            jira_cloud_url="",
            jira_server_url="https://jira-server.example.com",
        )
        headers = await _tracker_user(
            f"picker-row-{method_name}", jira_token="row-jira-pat"
        )
        try:
            mock_client = self._mock_jira_client(method_name, expected_items)
            with patch("rootcoz.main.JiraClient", return_value=mock_client) as MockCls:
                resp = test_client.post(endpoint, json=payload, headers=headers)
            assert resp.status_code == 200
            assert resp.json() == expected_items
            effective = MockCls.call_args.args[0]
            assert effective.jira_pat.get_secret_value() == "row-jira-pat"
            if method_name == "list_projects":
                assert mock_client.list_projects.call_args[1]["query"] == "PRO"
            else:
                assert mock_client.list_security_levels.call_args.args[0] == "PROJ"
        finally:
            app.dependency_overrides.pop(get_settings, None)


@pytest.mark.asyncio
class TestGetIssuePromptStoredPriority:
    """Tests for GET /results/{job_id}/issue-prompt stored prompt priority."""

    async def test_returns_stored_issue_prompt_from_request_params(
        self, test_client, temp_db_path: Path
    ) -> None:
        """Stored issue_prompt in request_params is returned directly."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-prompt-test",
                jenkins_url="https://jenkins.example.com/job/test/1/",
                status="completed",
                result={
                    "job_name": "test-job",
                    "build_number": 1,
                    "request_params": {
                        "issue_prompt": "My custom issue prompt",
                        "tests_repo_url": "https://github.com/org/repo",
                    },
                },
            )

            with patch("rootcoz.main.httpx.AsyncClient") as mock_http:
                resp = test_client.get("/results/job-prompt-test/issue-prompt")
                assert resp.status_code == 200
                assert resp.json()["prompt"] == "My custom issue prompt"
                mock_http.assert_not_called()  # GitHub API should not be called

    async def test_falls_through_when_issue_prompt_empty(
        self, test_client, temp_db_path: Path
    ) -> None:
        """Empty issue_prompt falls through to repo fetch."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-empty-prompt",
                jenkins_url="https://jenkins.example.com/job/test/1/",
                status="completed",
                result={
                    "job_name": "test-job",
                    "build_number": 1,
                    "request_params": {
                        "issue_prompt": "",
                        "tests_repo_url": "",
                    },
                },
            )

            resp = test_client.get("/results/job-empty-prompt/issue-prompt")
            assert resp.status_code == 200
            # Falls through — no repo configured either, returns empty
            assert resp.json()["prompt"] == ""

    async def test_falls_through_when_issue_prompt_whitespace(
        self, test_client, temp_db_path: Path
    ) -> None:
        """Whitespace-only issue_prompt is stripped and falls through."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                job_id="job-ws-prompt",
                jenkins_url="https://jenkins.example.com/job/test/1/",
                status="completed",
                result={
                    "job_name": "test-job",
                    "build_number": 1,
                    "request_params": {
                        "issue_prompt": "   \n  ",
                        "tests_repo_url": "",
                    },
                },
            )

            resp = test_client.get("/results/job-ws-prompt/issue-prompt")
            assert resp.status_code == 200
            assert resp.json()["prompt"] == ""


class TestBuildReportContextChildScope:
    """Tests for _build_report_context child job scoping."""

    @pytest.mark.parametrize(
        ("result_data", "child_name", "child_build", "expected_url"),
        [
            (
                {
                    "jenkins_url": "http://jenkins/parent/1/",
                    "child_job_analyses": [
                        {
                            "job_name": "child-A",
                            "build_number": 10,
                            "jenkins_url": "http://jenkins/child-A/10/",
                            "failures": [],
                        }
                    ],
                },
                None,
                None,
                "http://jenkins/parent/1/",
            ),
            (
                {
                    "jenkins_url": "http://jenkins/parent/1/",
                    "child_job_analyses": [
                        {
                            "job_name": "child-A",
                            "build_number": 10,
                            "jenkins_url": "http://jenkins/child-A/10/",
                            "failures": [],
                        },
                        {
                            "job_name": "child-B",
                            "build_number": 20,
                            "jenkins_url": "http://jenkins/child-B/20/",
                            "failures": [],
                        },
                    ],
                },
                "child-A",
                10,
                "http://jenkins/child-A/10/",
            ),
            (
                {
                    "jenkins_url": "",
                    "job_name": "parent-pipeline",
                    "build_number": 1,
                    "child_job_analyses": [
                        {
                            "job_name": "child-A",
                            "build_number": 10,
                            "jenkins_url": None,
                            "failures": [],
                        }
                    ],
                },
                "child-A",
                10,
                "child-A #10",
            ),
            (
                {"jenkins_url": "http://jenkins/parent/1/", "child_job_analyses": []},
                "nonexistent",
                10,
                "http://jenkins/parent/1/",
            ),
            (
                {
                    "jenkins_url": "http://jenkins/parent/1/",
                    "child_job_analyses": [
                        {
                            "job_name": "child-A",
                            "build_number": 99,
                            "jenkins_url": "http://jenkins/child-A/99/",
                            "failures": [],
                        }
                    ],
                },
                "child-A",
                0,
                "http://jenkins/child-A/99/",
            ),
            (
                {
                    "jenkins_url": "http://jenkins/parent/1/",
                    "child_job_analyses": [
                        {
                            "job_name": "intermediate",
                            "build_number": 5,
                            "jenkins_url": "http://jenkins/intermediate/5/",
                            "failures": [],
                            "failed_children": [
                                {
                                    "job_name": "leaf-child",
                                    "build_number": 42,
                                    "jenkins_url": "http://jenkins/leaf-child/42/",
                                    "failures": [],
                                }
                            ],
                        }
                    ],
                },
                "leaf-child",
                42,
                "http://jenkins/leaf-child/42/",
            ),
        ],
    )
    def test_build_report_context_child_scoping(
        self,
        result_data: dict[str, Any],
        child_name: str | None,
        child_build: int | None,
        expected_url: str,
    ):
        from rootcoz.main import _build_report_context

        kwargs: dict[str, Any] = {
            "include_links": False,
            "base_url": "",
            "job_id": "job-1",
            "result_data": result_data,
        }
        if child_name is not None:
            kwargs["child_job_name"] = child_name
            kwargs["child_build_number"] = child_build
        _, jenkins_url = _build_report_context(**kwargs)
        assert jenkins_url == expected_url


class TestStaticAssetHeaders:
    """Tests for GZip compression and cache headers on static assets and SPA shell."""

    def test_cache_headers_for_api_404_spa_shell_and_immutable_assets(
        self, test_client, tmp_path, monkeypatch
    ):
        from fastapi import FastAPI
        from fastapi.responses import Response
        from fastapi.testclient import TestClient

        from rootcoz.main import CacheControlMiddleware

        with patch(
            "rootcoz.monitoring.check_ai_provider",
            new_callable=AsyncMock,
            return_value={"status": "ok", "provider": "claude", "model": "m"},
        ):
            r_health = test_client.get(
                "/api/health", headers={"Accept-Encoding": "gzip"}
            )
        assert r_health.status_code == 200
        assert "immutable" not in r_health.headers.get("cache-control", "")

        r_404 = test_client.get("/assets/nonexistent-hash123.js")
        assert r_404.status_code == 404
        assert "immutable" not in r_404.headers.get("cache-control", "")

        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html><body>spa</body></html>")
        monkeypatch.setattr("rootcoz.main._FRONTEND_DIR", dist)
        for path in ("/", "/status/abc"):
            r_spa = test_client.get(path, headers={"Accept": "text/html"})
            assert r_spa.status_code == 200
            assert r_spa.headers.get("cache-control") == "no-cache"

        asset_app = FastAPI()
        asset_app.add_middleware(CacheControlMiddleware)

        @asset_app.get("/assets/index-abc123.js")
        async def _asset() -> Response:
            return Response("console.log(1)", media_type="application/javascript")

        r_asset = TestClient(asset_app).get("/assets/index-abc123.js")
        assert r_asset.status_code == 200
        assert (
            r_asset.headers.get("cache-control")
            == "public, max-age=31536000, immutable"
        )


class TestSSOBaseURLSaveGuard:
    """A browser provider saved without PUBLIC_BASE_URL is refused."""

    _PROVIDER_SETTINGS: ClassVar[dict[str, str]] = {
        "sso_google_client_id": "client-id",
        "sso_google_client_secret": "client-secret",  # pragma: allowlist secret
    }

    @pytest.mark.parametrize(
        ("payload", "expected_status"),
        [
            (_PROVIDER_SETTINGS, 400),
            (
                {**_PROVIDER_SETTINGS, "public_base_url": "https://rootcoz.example"},
                200,
            ),
            ({"sso_google_client_id": "client-id"}, 200),
            ({"sso_device_code_ttl_seconds": "900"}, 200),
        ],
    )
    def test_sso_provider_base_url_save_guard(
        self, test_client, payload: dict[str, str], expected_status: int
    ) -> None:
        response = test_client.put("/api/admin/settings", json={"settings": payload})
        assert response.status_code == expected_status, response.text
        if expected_status == 400:
            detail = response.json()["detail"]
            assert "google" in detail and "PUBLIC_BASE_URL" in detail
        elif "sso_device_code_ttl_seconds" in payload:
            assert get_settings().sso_device_code_ttl_seconds == 900


def test_an_env_configured_deployment_is_never_locked_out_of_settings(
    temp_db_path: Path,
) -> None:
    """Env-configured SSO without PUBLIC_BASE_URL still allows unrelated saves and fixing it."""
    for client in make_app_client(
        temp_db_path,
        {
            "SSO_GOOGLE_CLIENT_ID": "client-id",
            "SSO_GOOGLE_CLIENT_SECRET": "client-secret",  # pragma: allowlist secret
        },
    ):
        admin_login(client)
        assert (
            client.put(
                "/api/admin/settings", json={"settings": {"audit_retention_days": "90"}}
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/admin/settings",
                json={"settings": {"public_base_url": "https://rootcoz.example"}},
            ).status_code
            == 200
        )
        assert get_settings().public_base_url == "https://rootcoz.example"


class TestAdminSettingsEndpoints:
    """Tests for /api/admin/settings endpoints."""

    _NO_ADMIN_HEADERS: ClassVar[dict[str, str]] = {"Authorization": ""}

    def test_greenwave_test_connection_names_missing_mode_fields(
        self, test_client
    ) -> None:
        """The gap is reported where the admin can act on it: the test button."""
        settings = Settings(
            _env_file=None,
            greenwave_auth_mode="bearer",
            greenwave_url=None,
        )
        with patch("rootcoz.main.get_settings", return_value=settings):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is False
        assert "greenwave_url" in data["message"]
        assert "greenwave_api_token" in data["message"]

    def test_put_settings_clearing_mode_accepts_inert_http_url(
        self, test_client
    ) -> None:
        """An explicit CLEAR of the mode is judged on the cleared value.

        Regression (Qodo 18): clearing ``greenwave_auth_mode`` in the same
        batch as an http URL was validated against the OLD mode — so an
        admin disabling the exporter and pointing it at a public plain-HTTP
        ResultsDB in one save was wrongly rejected. The batch must be
        judged on the effective PROPOSED values, not ``or``-fallbacks to
        the pre-batch state.
        """
        put = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "bearer",
                    "greenwave_url": "https://resultsdb.example.com",
                    "greenwave_api_token": "rdb-token",  # pragma: allowlist secret
                }
            },
        )
        assert put.status_code == 200
        response = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "",
                    "greenwave_url": "http://127.0.0.1:8899",
                }
            },
        )
        assert response.status_code == 200, response.text
        assert "greenwave_auth_mode" in response.json()["updated"]

    def test_put_settings_clearing_mode_field_disables_the_exporter(
        self, test_client
    ) -> None:
        """Resetting a required field is allowed and leaves the exporter off.

        Clearing a credential must be storable — an admin needs to be able to
        remove one, and a save is never blocked on completeness (Jira behaves
        the same way). The exporter goes disabled, so the incomplete state can
        never be used by a push.
        """
        put = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "bearer",
                    "greenwave_url": "https://resultsdb.example.com",
                    "greenwave_api_token": "rdb-token",  # pragma: allowlist secret
                }
            },
        )
        assert put.status_code == 200
        response = test_client.put(
            "/api/admin/settings",
            json={"settings": {"greenwave_api_token": ""}},
        )
        assert response.status_code == 200, response.text

        with patch(
            "rootcoz.main.get_settings",
            return_value=Settings(
                _env_file=None,
                greenwave_auth_mode="bearer",
                greenwave_url="https://resultsdb.example.com",
            ),
        ):
            listing = test_client.get("/api/exporters")
        greenwave = next(item for item in listing.json() if item["name"] == "greenwave")
        assert greenwave["enabled"] is False

    def test_put_settings_clearing_url_with_mode_pick_accepted(
        self, test_client
    ) -> None:
        """A batch clearing the URL while picking a mode uses the new values.

        Regression (Qodo 49): the cleared URL fell back to the pre-batch DB
        value, so an admin replacing an old http URL (empty → reset) in the
        same batch as the mode pick was refused over a URL the batch had
        just removed. The genuinely-bad combination (credentials + http)
        is still rejected — see test_put_settings_http_url_rejected_outside_none_mode.
        """
        put = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "none",
                    "greenwave_url": "http://127.0.0.1:8899",
                }
            },
        )
        assert put.status_code == 200
        response = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "bearer",
                    "greenwave_url": "",
                    "greenwave_api_token": "rdb-token",  # pragma: allowlist secret
                }
            },
        )
        assert response.status_code == 200, response.text
        assert "greenwave_auth_mode" in response.json()["updated"]

    def test_put_settings_complete_mode_accepted(self, test_client) -> None:
        """A mode saved together with all its fields is storable."""
        response = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "bearer",
                    "greenwave_url": "https://resultsdb.example.com",
                    "greenwave_api_token": "rdb-token",  # pragma: allowlist secret
                }
            },
        )
        assert response.status_code == 200
        assert "greenwave_auth_mode" in response.json()["updated"]

    def test_put_settings_greenwave_url_with_credentials_rejected(
        self, test_client
    ) -> None:
        response = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_url": "https://user:pass@resultsdb.example.com",  # pragma: allowlist secret
                }
            },
        )
        assert response.status_code == 400
        assert "GREENWAVE_URL" in response.json()["detail"]

    def test_put_settings_http_url_accepted_with_none_mode(self, test_client) -> None:
        """Plain HTTP is accepted in none mode only for loopback hosts."""
        for loopback in ("http://127.0.0.1:8899", "http://localhost:8080"):
            response = test_client.put(
                "/api/admin/settings",
                json={
                    "settings": {
                        "greenwave_auth_mode": "none",
                        "greenwave_url": loopback,
                    }
                },
            )
            assert response.status_code == 200, loopback
            assert "greenwave_auth_mode" in response.json()["updated"]

            for mode in ("bearer", "sso"):
                refused = test_client.put(
                    "/api/admin/settings",
                    json={
                        "settings": {
                            "greenwave_auth_mode": mode,
                            "greenwave_url": loopback,
                        }
                    },
                )
                assert refused.status_code == 400, (mode, loopback)
                assert "GREENWAVE_URL" in refused.json()["detail"]

        remote = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "none",
                    "greenwave_url": "http://waiverdb.example.com",
                }
            },
        )
        assert remote.status_code == 400
        assert "GREENWAVE_URL" in remote.json()["detail"]

    def test_put_settings_http_url_rejected_outside_none_mode(
        self, test_client
    ) -> None:
        """Plain HTTP is storable only together with the none mode."""
        response = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "bearer",
                    "greenwave_url": "http://resultsdb.example.com",
                }
            },
        )
        assert response.status_code == 400
        assert "GREENWAVE_URL" in response.json()["detail"]

    def test_put_settings_invalid_greenwave_auth_mode(self, test_client) -> None:
        """An unknown mode value is rejected with the accepted list."""
        response = test_client.put(
            "/api/admin/settings",
            json={"settings": {"greenwave_auth_mode": "oauth"}},
        )
        assert response.status_code == 400
        assert "greenwave_auth_mode" in response.json()["detail"]
        assert "bearer" in response.json()["detail"]

    def test_put_settings_invalid_greenwave_url(self, test_client) -> None:
        """PUT rejects an http ResultsDB URL once a credential mode is set.

        http is tolerated only while the exporter is inert (no mode selected
        — the mode is DB-only, so a startup with env config cannot have one)
        or in the credential-less 'none' mode. Asserted here with a mode
        selected, which is the case that would leak a token in clear text.
        """
        response = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "bearer",
                    "greenwave_api_token": "a-token",  # pragma: allowlist secret
                    "greenwave_url": "http://resultsdb.example.com",
                }
            },
        )
        assert response.status_code == 400
        assert "GREENWAVE_URL" in response.json()["detail"]

    def test_put_settings_malformed_greenwave_url(self, test_client) -> None:
        response = test_client.put(
            "/api/admin/settings",
            json={"settings": {"greenwave_url": "not-a-url"}},
        )
        assert response.status_code == 400
        assert "GREENWAVE_URL" in response.json()["detail"]

    def test_put_settings_mode_with_missing_fields_is_accepted(
        self, test_client
    ) -> None:
        """An incomplete mode must be storable, or its fields are unreachable.

        The Server Settings UI renders a mode's fields only once that mode is
        persisted, so rejecting the switch dead-ends the admin: every mode
        but the current one would be unselectable. Jira behaves the same way —
        an incomplete method is allowed and the gap is reported by the
        connection test and by the exporter availability instead.
        """
        response = test_client.put(
            "/api/admin/settings",
            json={"settings": {"greenwave_auth_mode": "bearer"}},
        )
        assert response.status_code == 200, response.text
        # The exporter is disabled by the incomplete mode, never half-enabled.
        with patch(
            "rootcoz.main.get_settings",
            return_value=Settings(
                _env_file=None,
                greenwave_auth_mode="bearer",
                greenwave_url=None,
            ),
        ):
            listing = test_client.get("/api/exporters")
        assert listing.status_code == 200
        greenwave = next(item for item in listing.json() if item["name"] == "greenwave")
        assert greenwave["enabled"] is False

    def test_put_settings_rejects_http_oidc_token_url(self, test_client) -> None:
        """The OIDC token endpoint carries the client secret — HTTPS only."""
        response = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "greenwave_auth_mode": "oidc",
                    "greenwave_oidc_token_url": "http://sso.example.com/token",
                }
            },
        )
        assert response.status_code == 400
        assert "GREENWAVE_OIDC_TOKEN_URL" in response.json()["detail"]

    def test_put_settings_valid_greenwave_url_accepted(self, test_client) -> None:
        response = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {"greenwave_url": "https://waiverdb.example.com/api/v1.0"}
            },
        )
        assert response.status_code == 200
        assert "greenwave_url" in response.json()["updated"]

    def test_get_settings_metadata_masking_and_is_set(self, test_client) -> None:
        """GET returns metadata, masks secrets, and tracks boolean is_set accurately."""
        data = test_client.get("/api/admin/settings").json()
        assert len(data) > 0
        required = {
            "key",
            "env_var",
            "value",
            "source",
            "category",
            "type",
            "sensitive",
            "is_set",
            "description",
        }
        assert required <= set(data[0])
        assert all(isinstance(i["is_set"], bool) for i in data)
        for si in [i for i in data if i["sensitive"] and i["value"]]:
            assert si["value"] == "••••••••"

        for key in ("github_token", "gcs_bucket"):
            item = _settings_item(test_client, key)
            assert item["value"] == "" and item["is_set"] is False

        assert (
            test_client.put(
                "/api/admin/settings", json={"settings": {"gcs_bucket": "my-bucket"}}
            ).status_code
            == 200
        )
        assert _settings_item(test_client, "gcs_bucket")["is_set"] is True

        secret = "gh-configured-token"  # pragma: allowlist secret
        assert (
            test_client.put(
                "/api/admin/settings", json={"settings": {"github_token": secret}}
            ).status_code
            == 200
        )
        gh = _settings_item(test_client, "github_token")
        assert gh["is_set"] is True
        assert gh["value"] == "••••••••" and secret not in json.dumps(gh)

    def test_runtime_settings_metadata_validation_and_round_trip(
        self, test_client, monkeypatch
    ) -> None:
        """Lockout toggle/threshold, repo clone limit, jira_auth_mode, and active_server_providers."""
        from rootcoz.jira import resolve_jira_connection

        monkeypatch.setenv("JIRA_AUTH_MODE", "basic")
        monkeypatch.setattr(
            storage,
            "list_server_ai_providers",
            AsyncMock(return_value=[{"provider": "claude"}, {"provider": "gemini"}]),
        )
        clear_settings_cache()

        settings = test_client.get("/api/admin/settings").json()
        keys = [s["key"] for s in settings]
        by_key = {s["key"]: s for s in settings}

        assert keys.index("login_lockout_enabled") + 1 == keys.index(
            "login_lockout_threshold"
        )
        assert (
            by_key["login_lockout_enabled"]["category"],
            by_key["login_lockout_enabled"]["type"],
            by_key["login_lockout_enabled"]["default"],
        ) == ("Auth & Security", "boolean", "true")
        assert (
            by_key["login_lockout_threshold"]["category"],
            by_key["login_lockout_threshold"]["type"],
            by_key["login_lockout_threshold"]["default"],
        ) == ("Auth & Security", "integer", "5")
        assert (
            test_client.put(
                "/api/admin/settings",
                json={"settings": {"login_lockout_threshold": "-1"}},
            ).status_code
            == 400
        )
        assert (
            test_client.put(
                "/api/admin/settings",
                json={
                    "settings": {
                        "login_lockout_threshold": "0",
                        "login_lockout_enabled": "false",
                    }
                },
            ).status_code
            == 200
        )
        assert get_settings().login_lockout_threshold == 0
        assert get_settings().login_lockout_enabled is False

        assert (
            by_key["max_concurrent_repo_clones"]["category"],
            by_key["max_concurrent_repo_clones"]["default"],
        ) == ("Repos & workspace", "10")
        assert (
            test_client.put(
                "/api/admin/settings",
                json={"settings": {"max_concurrent_repo_clones": "0"}},
            ).status_code
            == 400
        )
        assert (
            test_client.put(
                "/api/admin/settings",
                json={"settings": {"max_concurrent_repo_clones": "3"}},
            ).status_code
            == 200
        )
        assert get_settings().max_concurrent_repo_clones == 3

        jm = by_key["jira_auth_mode"]
        assert (jm["value"], jm["source"], jm["env_var"]) == ("", "default", "")
        assert resolve_jira_connection(get_settings()).mode == "none"
        bad_jm = test_client.put(
            "/api/admin/settings", json={"settings": {"jira_auth_mode": "nope"}}
        )
        assert bad_jm.status_code == 400 and "oauth" in bad_jm.json()["detail"]
        assert (
            test_client.put(
                "/api/admin/settings", json={"settings": {"jira_auth_mode": "basic"}}
            ).status_code
            == 200
        )
        assert _settings_item(test_client, "jira_auth_mode")["value"] == "basic"
        assert (
            test_client.put(
                "/api/admin/settings", json={"settings": {"jira_auth_mode": ""}}
            ).status_code
            == 200
        )

        asp = by_key["active_server_providers"]
        assert asp["options"] == ["claude", "gemini"]
        assert (
            test_client.put(
                "/api/admin/settings",
                json={"settings": {"active_server_providers": "claude"}},
            ).status_code
            == 200
        )
        assert get_settings().active_server_providers == "claude"
        assert (
            test_client.put(
                "/api/admin/settings",
                json={"settings": {"active_server_providers": ""}},
            ).status_code
            == 200
        )
        assert get_settings().active_server_providers == ""

    def test_settings_provider_options_sidecar_discovery_and_redaction(
        self, test_client, monkeypatch
    ) -> None:
        """#586: provider options exclude catalog-only providers, survive outages, and bound/cooldown hangs."""
        from rootcoz import ai_client

        monkeypatch.setattr(
            ai_client,
            "deployment_provider_credentials",
            lambda *_: {"openai": "deployment-value"},
        )
        monkeypatch.setattr(
            ai_client,
            "_agent_manifest",
            lambda: {"mygateway": {"apiKey": "sk-side"}},  # pragma: allowlist secret
        )
        monkeypatch.setattr(
            storage,
            "list_server_ai_providers",
            AsyncMock(return_value=[{"provider": "EnMaaS"}]),
        )
        resp = test_client.get("/api/admin/settings")
        assert resp.status_code == 200
        asp = next(s for s in resp.json() if s["key"] == "active_server_providers")
        assert asp["options"] == ["EnMaaS", "mygateway", "openai"]
        assert "deployment-value" not in resp.text and "sk-side" not in resp.text

        monkeypatch.setattr(ai_client, "deployment_provider_credentials", lambda *_: {})
        monkeypatch.setattr(ai_client, "_agent_manifest", dict)
        discover = AsyncMock(side_effect=httpx.ConnectError("sidecar down"))
        monkeypatch.setattr(ai_client, "_list_models_raw", discover)
        monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
        assert _settings_item(test_client, "active_server_providers")["options"] == [
            "EnMaaS"
        ]
        assert discover.await_count == 1

        monkeypatch.setattr(ai_client, "_COLD_CATALOG_TIMEOUT_SECONDS", 0.1)
        monkeypatch.setattr(ai_client, "_COLD_CATALOG_RETRY_SECONDS", 60.0)
        monkeypatch.setattr(ai_client, "_cold_catalog_retry_at", 0.0)
        attempts: list[int] = []

        async def _hang(*_: object) -> list[dict]:
            attempts.append(1)
            await asyncio.sleep(1)
            return []

        monkeypatch.setattr(ai_client, "_list_models_raw", _hang)
        monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
        t0 = time.monotonic()
        assert test_client.get("/api/admin/settings").status_code == 200
        assert 0.1 <= time.monotonic() - t0 < 0.5
        t1 = time.monotonic()
        assert _settings_item(test_client, "active_server_providers")["options"] == [
            "EnMaaS"
        ]
        assert time.monotonic() - t1 < 0.1
        assert len(attempts) == 1
        monkeypatch.setattr(ai_client, "_cold_catalog_retry_at", 0.0)
        assert test_client.get("/api/admin/settings").status_code == 200
        assert len(attempts) == 2

    @pytest.mark.parametrize(
        ("method", "path", "payload"),
        [
            ("GET", "/api/admin/settings", None),
            ("PUT", "/api/admin/settings", {"settings": {"ai_call_timeout": "20"}}),
            ("DELETE", "/api/admin/settings/jenkins_url", None),
            ("GET", "/api/admin/settings/export", None),
            (
                "POST",
                "/api/admin/settings/import",
                {"version": 1, "settings": {"ai_call_timeout": "30"}},
            ),
        ],
    )
    def test_settings_endpoints_non_admin_forbidden(
        self, test_client, method: str, path: str, payload: dict[str, Any] | None
    ) -> None:
        resp = test_client.request(
            method, path, json=payload, headers=self._NO_ADMIN_HEADERS
        )
        assert resp.status_code in (401, 403)

    def test_put_delete_env_shadowing_and_validated_persistence(
        self, test_client
    ) -> None:
        """PUT stores DB overrides, DELETE resets, has_env_var tracks env shadowing, floats persist validated."""
        resp = test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "ai_call_timeout": "20",
                    "atlassian_oauth_cloud_id": "2b9e35e3-6bd3-4cec-b838-f4249ee02432",
                    "auto_push_exporters": "reportportal",
                    "require_approval": "false",
                    "public_base_url": "https://rootcoz.example.com",
                    "session_ttl_hours": 1.5,
                    "smtp_port": 1.5,
                }
            },
        )
        assert resp.status_code == 200, resp.text
        ai_timeout = _settings_item(test_client, "ai_call_timeout")
        assert (ai_timeout["source"], ai_timeout["value"]) == ("db", "20")
        assert "has_env_var" not in ai_timeout
        assert (
            _settings_item(test_client, "atlassian_oauth_cloud_id")["value"]
            == "2b9e35e3-6bd3-4cec-b838-f4249ee02432"
        )
        assert _settings_item(test_client, "session_ttl_hours")["value"] == "720"
        assert _settings_item(test_client, "smtp_port")["value"] == "587"

        test_client.put(
            "/api/admin/settings",
            json={"settings": {"jenkins_url": "https://other.jenkins.com"}},
        )
        jurl = _settings_item(test_client, "jenkins_url")
        assert jurl["source"] == "db" and jurl.get("has_env_var") is True

        del_resp = test_client.delete("/api/admin/settings/ai_call_timeout")
        assert del_resp.status_code == 200
        assert _settings_item(test_client, "ai_call_timeout")["source"] != "db"
        assert (
            test_client.delete("/api/admin/settings/nonexistent_key").status_code == 404
        )
        assert (
            test_client.delete("/api/admin/settings/ai_call_timeout").status_code == 404
        )

    @pytest.mark.parametrize(
        ("settings_payload", "expected_status", "expected_substrings", "single_key"),
        [
            ({"nonexistent_key": "value"}, 400, ["Unknown settings"], None),
            (
                {"db_path": "/tmp/other.db", "debug": "true"},
                400,
                ["Unknown settings", "db_path", "debug"],
                None,
            ),
            ({}, 400, [], None),
            ({"prow_url": "http://prow.example.com"}, 400, ["https://"], None),
            (
                {
                    "prow_url": "https://user:pass@prow.example.com",  # pragma: allowlist secret
                },
                400,
                ["credentials"],
                None,
            ),
            (
                {
                    "atlassian_oauth_cloud_id": "712020:f0a60b32-1a2b-3c4d-5e6f-789012345678"
                },
                422,
                ["atlassian_oauth_cloud_id", "account ID", "tenant_info"],
                None,
            ),
            (
                {
                    "jira_site_url": "https://api.atlassian.com/ex/jira/2b9e35e3-6bd3-4cec-b838-f4249ee02432"
                },
                422,
                ["jira_site_url", "gateway", "atlassian.net"],
                None,
            ),
            (
                {"jira_site_url": "https://[::1"},
                422,
                ["jira_site_url", "absolute http(s)"],
                None,
            ),
            ({"secure_cookies": "not-a-bool"}, 400, ["secure_cookies"], None),
            (
                {"peer_analysis_max_rounds": "0"},
                400,
                ["must be >= 1"],
                "peer_analysis_max_rounds",
            ),
            (
                {"jenkins_timeout": "abc"},
                400,
                ["must be an integer"],
                "jenkins_timeout",
            ),
        ],
    )
    def test_put_settings_validation_rejections(
        self,
        test_client,
        settings_payload: dict[str, str],
        expected_status: int,
        expected_substrings: list[str],
        single_key: str | None,
    ) -> None:
        resp = test_client.put(
            "/api/admin/settings", json={"settings": settings_payload}
        )
        assert resp.status_code == expected_status, resp.text
        detail = resp.json()["detail"]
        for expected in expected_substrings:
            assert expected in detail
        if single_key:
            assert detail.count(single_key) == 1

    @pytest.mark.parametrize(
        ("case", "typed", "expected_status", "expected_val", "expected_substrings"),
        [
            (
                "canonical_dedupe",
                " Claude ,  gemini,CLAUDE ,, ",
                200,
                "claude, gemini",
                [],
            ),
            ("env_cred", "claude", 200, "claude", []),
            ("sidecar_cred", "Google-Vertex-Claude", 200, "google-vertex-claude", []),
            ("empty_allowed", "", 200, "", []),
            ("no_cred", "claude", 400, None, ["no deployment credential", "claude"]),
            (
                "unknown_typo",
                "google-vertex-claud",
                400,
                None,
                [
                    "Unknown provider id(s) in AMBIENT_AUTH_PROVIDERS",
                    "google-vertex-claud",
                    "known: claude, gemini",
                ],
            ),
            ("full_known_list", "nope", 400, None, ["provider-0", "provider-14"]),
            (
                "cold_catalog_fail_open",
                "Some New Provider",
                200,
                "Some New Provider",
                [],
            ),
            ("unknown_creds_fail_open", "claude", 200, "claude", []),
        ],
    )
    def test_ambient_auth_providers_validation(
        self,
        test_client,
        monkeypatch,
        caplog,
        case: str,
        typed: str,
        expected_status: int,
        expected_val: str | None,
        expected_substrings: list[str],
    ) -> None:
        """AMBIENT_AUTH_PROVIDERS validates provider IDs & deployment creds, failing open on outage."""
        from rootcoz import ai_client

        _no_key_providers(monkeypatch)
        if case == "canonical_dedupe":
            _provider_auth_status(monkeypatch, {"claude": True, "gemini": True})
            monkeypatch.setenv(
                "CLAUDE_API_KEY",
                "claude-key",  # pragma: allowlist secret
            )
        elif case == "env_cred":
            _provider_auth_status(monkeypatch, {})
            ai_client.update_model_catalog([{"provider": "claude", "id": "sonnet"}])
            monkeypatch.setenv(
                "CLAUDE_API_KEY",
                "claude-key",  # pragma: allowlist secret
            )
        elif case == "sidecar_cred":
            monkeypatch.setattr(
                "rootcoz.ai_client.supported_key_providers",
                AsyncMock(return_value=["google-vertex-claude"]),
            )
            _provider_auth_status(monkeypatch, {"google-vertex-claude": True})
            monkeypatch.delenv("GOOGLE_VERTEX_CLAUDE_API_KEY", raising=False)
        elif case == "no_cred":
            _provider_auth_status(monkeypatch, {"claude": False})
            ai_client.update_model_catalog([{"provider": "claude", "id": "sonnet"}])
            monkeypatch.delenv("CLAUDE_API_KEY", raising=False)
        elif case == "full_known_list":
            ai_client.update_model_catalog(
                [
                    {"provider": f"provider-{i}", "id": f"provider-{i}/m"}
                    for i in range(15)
                ]
            )
        elif case == "cold_catalog_fail_open":
            monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
            _provider_auth_status(monkeypatch, {})
        elif case == "unknown_creds_fail_open":
            monkeypatch.setattr(
                "rootcoz.ai_client.deployment_provider_credentials", lambda *_: None
            )

        before = (
            _settings_item(test_client, "ambient_auth_providers")
            if expected_status != 200
            else None
        )
        with capture_main_logs(
            caplog, logging.WARNING, logger="rootcoz.settings_registry"
        ):
            resp = test_client.put(
                "/api/admin/settings",
                json={"settings": {"ambient_auth_providers": typed}},
            )
        assert resp.status_code == expected_status, resp.text
        if expected_status == 200:
            assert (
                _settings_item(test_client, "ambient_auth_providers")["value"]
                == expected_val
            )
            if case == "cold_catalog_fail_open":
                assert any(
                    "No provider catalog" in r.getMessage() for r in caplog.records
                )
            elif case == "unknown_creds_fail_open":
                assert any(
                    "Deployment credentials unknown" in r.getMessage()
                    for r in caplog.records
                )
        else:
            detail = resp.json()["detail"]
            for expected in expected_substrings:
                assert expected in detail
            if case == "full_known_list":
                assert "more)" not in detail and "(+" not in detail
            assert _settings_item(test_client, "ambient_auth_providers") == before

    @pytest.mark.parametrize(
        ("setup", "payload", "expected_status"),
        [
            (
                {"sso_device_poll_interval_seconds": "100"},
                {"sso_device_code_ttl_seconds": "50"},
                400,
            ),
            (
                {"sso_device_code_ttl_seconds": "50"},
                {"sso_device_poll_interval_seconds": "100"},
                400,
            ),
            (
                {},
                {
                    "sso_device_poll_interval_seconds": "5",
                    "sso_device_code_ttl_seconds": "600",
                },
                200,
            ),
            (
                {},
                {
                    "sso_device_code_ttl_seconds": "2",
                    "sso_device_poll_interval_seconds": "1",
                },
                200,
            ),
            (
                {},
                {
                    "sso_device_poll_interval_seconds": "1",
                    "sso_device_code_ttl_seconds": "2",
                },
                200,
            ),
            (
                {},
                {
                    "sso_device_code_ttl_seconds": "2",
                    "sso_device_poll_interval_seconds": "3",
                },
                400,
            ),
            (
                {},
                {
                    "sso_device_poll_interval_seconds": "3",
                    "sso_device_code_ttl_seconds": "2",
                },
                400,
            ),
        ],
    )
    def test_device_poll_interval_and_ttl_cross_validation(
        self,
        test_client,
        setup: dict[str, str],
        payload: dict[str, str],
        expected_status: int,
    ) -> None:
        """Device poll interval <= TTL is enforced across single-key and both-order batch saves."""
        from rootcoz.config import db_setting_is_set

        if setup:
            assert (
                test_client.put(
                    "/api/admin/settings", json={"settings": setup}
                ).status_code
                == 200
            )
        resp = test_client.put("/api/admin/settings", json={"settings": payload})
        assert resp.status_code == expected_status, resp.text
        if expected_status == 400:
            detail = resp.json()["detail"]
            assert "sso_device_poll_interval_seconds" in detail
            assert "sso_device_code_ttl_seconds" in detail
            for key in payload:
                assert db_setting_is_set(key) is False
        else:
            effective = get_settings()
            assert effective.sso_device_poll_interval_seconds == int(
                payload["sso_device_poll_interval_seconds"]
            )
            assert effective.sso_device_code_ttl_seconds == int(
                payload["sso_device_code_ttl_seconds"]
            )

    def test_empty_override_semantics_and_atomic_batch_rejection(
        self, test_client, monkeypatch
    ) -> None:
        """Empty string overrides env for ai_model/ai_provider; non-empty-required keys reject atomically."""
        from rootcoz.config import clear_db_settings_cache

        monkeypatch.setenv("AI_MODEL", "claude-opus-4-6-1m")
        monkeypatch.setenv("AI_PROVIDER", "claude")
        clear_db_settings_cache()
        clear_settings_cache()

        for key, env_val in (
            ("ai_model", "claude-opus-4-6-1m"),
            ("ai_provider", "claude"),
        ):
            assert (
                test_client.put(
                    "/api/admin/settings", json={"settings": {key: ""}}
                ).status_code
                == 200
            )
            item = _settings_item(test_client, key)
            assert (item["source"], item["value"]) == ("db", "")
            assert getattr(get_settings(), key) == ""
            assert test_client.delete(f"/api/admin/settings/{key}").status_code == 200
            restored = _settings_item(test_client, key)
            assert (restored["source"], restored["value"]) == ("env", env_val)

        for key in (
            "ai_call_timeout",
            "default_user_role",
            "sidecar_host",
            "sidecar_port",
        ):
            resp = test_client.put("/api/admin/settings", json={"settings": {key: ""}})
            assert resp.status_code == 400, key
            assert "cannot be empty" in resp.json()["detail"]

        bad_batch = test_client.put(
            "/api/admin/settings",
            json={"settings": {"jenkins_user": "bot", "sidecar_port": ""}},
        )
        assert bad_batch.status_code == 400
        assert _settings_item(test_client, "jenkins_user")["source"] != "db"


# #379: the choice contract every enumerated setting must publish, and the
# exact values the UI codes against.
_ENUM_SETTING_CHOICES: dict[str, dict[str, Any]] = {
    "default_user_role": {
        "options": ["viewer", "reviewer", "operator"],
        "options_source": None,
        "multiple": False,
        "allow_custom": False,
    },
    "jira_auth_mode": {
        "options": ["oauth", "basic", "pat", "atst"],
        "options_source": None,
        "multiple": False,
        "allow_custom": False,
    },
    "log_level": {
        "options": ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        "options_source": None,
        "multiple": False,
        "allow_custom": False,
    },
    "auto_push_exporters": {
        "options": None,
        "options_source": "exporters",
        "multiple": True,
        "allow_custom": False,
    },
    "ambient_auth_providers": {
        "options": None,
        "options_source": "providers",
        "multiple": True,
        "allow_custom": False,
    },
    "allowed_users": {
        "options": None,
        "options_source": "users",
        "multiple": True,
        "allow_custom": True,
    },
    "datadog_site": {
        "options": [
            "datadoghq.com",
            "us3.datadoghq.com",
            "us5.datadoghq.com",
            "datadoghq.eu",
            "ap1.datadoghq.com",
            "ap2.datadoghq.com",
            "ddog-gov.com",
            "us3.ddog-gov.com",
        ],
        "options_source": None,
        "multiple": False,
        "allow_custom": True,
    },
}


class TestAdditionalReposDuplicateNames:
    """#402: a repeated repo name is refused wherever it enters the system."""

    _DUP = (
        "shared-infra:https://example.com/a/shared-infra,"
        "shared-infra:https://example.com/b/shared-infra"
    )
    _MESSAGE = "Duplicate additional repo names: shared-infra"

    def test_put_settings_refuses_a_duplicate_name(self, test_client) -> None:
        response = test_client.put(
            "/api/admin/settings", json={"settings": {"additional_repos": self._DUP}}
        )
        assert response.status_code == 400, response.json()
        assert self._MESSAGE in response.json()["detail"]
        assert _settings_item(test_client, "additional_repos")["value"] == ""

    @pytest.mark.parametrize("source", ["stored_setting", "request_body"])
    def test_analysis_refuses_duplicate_additional_repos(
        self, test_client, source: str
    ) -> None:
        from rootcoz.config import update_db_settings_cache

        body: dict[str, Any] = {
            "type": "raw",
            "failures": [
                {
                    "test_name": "test_a",
                    "error_message": "assert False",
                    "stack_trace": "l1",
                }
            ],
            "ai_provider": "claude",
            "ai_model": "test-model",
        }
        if source == "stored_setting":
            update_db_settings_cache({"additional_repos": self._DUP})
        else:
            body["additional_repos"] = [
                {"name": "shared-infra", "url": "https://example.com/a"},
                {"name": "shared-infra", "url": "https://example.com/b"},
            ]
        with patch("rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock):
            response = test_client.post("/analyze", json=body)
        assert response.status_code == 422, response.json()
        assert self._MESSAGE in str(response.json()["detail"])


class TestEnumeratedSettings:
    """#379: enumerated settings publish their choices and enforce them."""

    def test_choice_contract_and_brand_labels(self, test_client) -> None:
        """All settings expose the 4 choice keys; enumerated metadata & brand labels match."""
        items = test_client.get("/api/admin/settings").json()
        by_key = {item["key"]: item for item in items}
        for item in items:
            assert {"options", "options_source", "multiple", "allow_custom"} <= set(
                item
            )
        for key, expected in _ENUM_SETTING_CHOICES.items():
            assert {f: by_key[key][f] for f in expected} == expected
        brand_labels = {
            "enable_datadog": "Enable Datadog",
            "datadog_site": "Datadog site",
            "datadog_api_key": "Datadog API key",  # pragma: allowlist secret
            "dd_push_classifications": "DD push classifications",
            "dd_allow_unreviewed_push": "DD allow unreviewed push",
            "enable_reportportal": "Enable ReportPortal",
            "rp_push_rootcoz_url": "RP push RootCoz URL",
        }
        for key, label in brand_labels.items():
            assert by_key[key]["label"] == label

    def test_static_enums_accept_canonicalize_and_reject(self, test_client) -> None:
        """Every allowed static enum value saves; canonicalization normalizes; invalid values 400."""
        for key, contract in _ENUM_SETTING_CHOICES.items():
            for value in contract["options"] or []:
                resp = test_client.put(
                    "/api/admin/settings", json={"settings": {key: value}}
                )
                assert resp.status_code == 200, (key, value, resp.text)
                assert _settings_item(test_client, key)["value"] == value

        for key, typed, stored in (
            ("log_level", " info ", "INFO"),
            ("jira_auth_mode", "PAT", "pat"),
            ("datadog_site", " https://datadoghq.eu/ ", "datadoghq.eu"),
            ("datadog_site", "api.datadoghq.com", "datadoghq.com"),
        ):
            assert (
                test_client.put(
                    "/api/admin/settings", json={"settings": {key: typed}}
                ).status_code
                == 200
            )
            assert _settings_item(test_client, key)["value"] == stored

        for key, bad in (
            ("default_user_role", "admin"),
            ("jira_auth_mode", "none"),
            ("log_level", "LOUD"),
            ("datadog_site", "https://not a site/"),
        ):
            before = _settings_item(test_client, key)
            resp = test_client.put("/api/admin/settings", json={"settings": {key: bad}})
            assert resp.status_code == 400
            detail = resp.json()["detail"]
            assert key.upper() in detail.upper()
            for opt in _ENUM_SETTING_CHOICES[key]["options"]:
                assert opt in detail
            assert _settings_item(test_client, key) == before

    def test_dynamic_enums_exporters_and_allowed_users(
        self, test_client, monkeypatch, caplog
    ) -> None:
        """auto_push_exporters validates against registry (failing open if empty); allowed_users checks shape."""
        from rootcoz import main

        assert (
            test_client.put(
                "/api/admin/settings",
                json={"settings": {"auto_push_exporters": " ReportPortal "}},
            ).status_code
            == 200
        )
        assert (
            _settings_item(test_client, "auto_push_exporters")["value"]
            == "reportportal"
        )
        bad_exp = test_client.put(
            "/api/admin/settings",
            json={"settings": {"auto_push_exporters": "reportportal,nope"}},
        )
        assert bad_exp.status_code == 400
        assert "nope" in bad_exp.json()["detail"]

        monkeypatch.setattr(main, "_EXPORTER_CLASSES", {})
        with capture_main_logs(
            caplog, logging.WARNING, logger="rootcoz.settings_registry"
        ):
            assert (
                test_client.put(
                    "/api/admin/settings",
                    json={"settings": {"auto_push_exporters": "not-loaded-yet"}},
                ).status_code
                == 200
            )
        assert any("registry is empty" in r.getMessage() for r in caplog.records)

        assert (
            test_client.put(
                "/api/admin/settings",
                json={"settings": {"allowed_users": "  alice ,bob,,  carol "}},
            ).status_code
            == 200
        )
        assert (
            _settings_item(test_client, "allowed_users")["value"] == "alice, bob, carol"
        )
        assert (
            test_client.put(
                "/api/admin/settings",
                json={"settings": {"allowed_users": "alice smith"}},
            ).status_code
            == 400
        )

    @pytest.mark.parametrize(
        ("key", "bad", "expected_snippet"),
        [
            ("default_user_role", "admin", "DEFAULT_USER_ROLE"),
            ("jira_auth_mode", "none", "JIRA_AUTH_MODE"),
            ("log_level", "LOUD", "LOG_LEVEL"),
            ("auto_push_exporters", "nope", "AUTO_PUSH_EXPORTERS"),
            ("ambient_auth_providers", "nope-provider", "AMBIENT_AUTH_PROVIDERS"),
            ("ambient_auth_providers", "claude", "no deployment credential"),
            ("allowed_users", "alice smith", "ALLOWED_USERS"),
        ],
    )
    def test_import_rejects_invalid_enumerated_values(
        self,
        test_client,
        monkeypatch,
        key: str,
        bad: str,
        expected_snippet: str,
    ) -> None:
        from rootcoz import ai_client

        _no_key_providers(monkeypatch)
        _provider_auth_status(monkeypatch, {"claude": False})
        monkeypatch.delenv("CLAUDE_API_KEY", raising=False)
        ai_client.update_model_catalog([{"provider": "claude", "id": "claude/model"}])
        resp = test_client.post(
            "/api/admin/settings/import", json={"version": 1, "settings": {key: bad}}
        )
        assert resp.status_code == 422, resp.text
        assert expected_snippet.lower() in resp.json()["detail"].lower()
        assert _settings_item(test_client, key)["source"] != "db"


class TestAdminSettingsExportImport:
    """Tests for GET /api/admin/settings/export and POST /api/admin/settings/import."""

    def test_export_db_only_sensitive_opt_in_and_excludes_internal_and_derived(
        self, test_client
    ) -> None:
        """Export includes DB overrides only, gates secrets on include_sensitive, skips internal/derived rows."""
        test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "jenkins_url": "https://db.jenkins.com",
                    "github_token": "gh-secret",  # pragma: allowlist secret
                    "jira_auth_mode": "basic",
                    "sidecar_url": "http://127.0.0.1:9100",
                }
            },
        )
        resp = test_client.get("/api/admin/settings/export")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        doc = resp.json()
        assert doc["version"] == 1 and "exported_at" in doc
        assert doc["settings"] == {
            "jenkins_url": "https://db.jenkins.com",
            "jira_auth_mode": "basic",
        }
        assert "warning" not in doc

        sens = test_client.get(
            "/api/admin/settings/export", params={"include_sensitive": "true"}
        ).json()
        assert sens["settings"]["github_token"] == "gh-secret"
        assert "secrets" in sens["warning"]
        assert "sidecar_url" not in sens["settings"]
        assert "jira_verified_method" not in sens["settings"]

        test_client.put("/api/admin/settings", json={"settings": {"github_token": ""}})
        sens_empty = test_client.get(
            "/api/admin/settings/export", params={"include_sensitive": "true"}
        ).json()
        assert sens_empty["settings"]["github_token"] == ""

    def test_import_apply_diff_restart_masking_dry_run_and_strip(
        self, test_client
    ) -> None:
        """Import computes diff, flags restart_required, masks secrets, strips host, supports dry_run."""
        dry = test_client.post(
            "/api/admin/settings/import",
            json={
                "version": 1,
                "dry_run": True,
                "settings": {"ai_call_timeout": "40"},
            },
        )
        assert dry.status_code == 200
        assert dry.json()["dry_run"] is True
        assert dry.json()["applied"] == {"ai_call_timeout": {"from": None, "to": "40"}}
        assert _settings_item(test_client, "ai_call_timeout")["source"] != "db"

        test_client.put(
            "/api/admin/settings",
            json={
                "settings": {
                    "ai_call_timeout": "10",
                    "log_level": "INFO",
                    "github_token": "old-secret",  # pragma: allowlist secret
                }
            },
        )
        resp = test_client.post(
            "/api/admin/settings/import",
            json={
                "version": 1,
                "settings": {
                    "ai_call_timeout": "25",
                    "log_level": "INFO",
                    "public_base_url": "https://rootcoz.example.com",
                    "vapid_claim_email": "a@b.c",
                    "github_token": "new-secret",  # pragma: allowlist secret
                    "sidecar_host": " 127.0.0.1 ",
                },
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["applied"]["ai_call_timeout"] == {"from": "10", "to": "25"}
        assert data["applied"]["github_token"] == {"from": "***", "to": "***"}
        assert "old-secret" not in resp.text and "new-secret" not in resp.text
        assert data["unchanged"] == ["log_level"]
        assert "vapid_claim_email" in data["restart_required"]
        assert "log_level" not in data["restart_required"]
        assert _settings_item(test_client, "sidecar_host")["value"] == "127.0.0.1"
        sens = test_client.get(
            "/api/admin/settings/export", params={"include_sensitive": "true"}
        ).json()
        assert sens["settings"]["github_token"] == "new-secret"

    @pytest.mark.parametrize(
        ("body", "expected_snippet", "single_key"),
        [
            (
                {
                    "version": 1,
                    "settings": {"ai_call_timeout": "30", "jenkins_timeout": "abc"},
                },
                "jenkins_timeout",
                None,
            ),
            (
                {"version": 1, "settings": {"nonexistent_key": "x"}},
                "Unknown settings",
                None,
            ),
            ({"version": 1, "settings": {"bogus": None}}, "Unknown settings", None),
            ({"version": 1, "settings": {"bogus": ""}}, "Unknown settings", None),
            (
                {
                    "version": 1,
                    "settings": {"admin_key": "new-key"},  # pragma: allowlist secret
                },
                "Server-only",
                None,
            ),
            (
                {
                    "version": 1,
                    "settings": {
                        "sidecar_url": "http://127.0.0.1:9100",
                        "ai_call_timeout": "30",
                    },
                },
                "sidecar_url",
                None,
            ),
            (
                {"version": 2, "settings": {"ai_call_timeout": "30"}},
                "version",
                None,
            ),
            ({"version": 1, "settings": {}}, "", None),
            (
                {"version": 1, "settings": {"secure_cookies": "not-a-bool"}},
                "secure_cookies",
                None,
            ),
            (
                {"version": 1, "settings": {"peer_analysis_max_rounds": "0"}},
                "must be >= 1",
                "peer_analysis_max_rounds",
            ),
        ],
    )
    def test_import_rejections_are_atomic(
        self,
        test_client,
        body: dict[str, Any],
        expected_snippet: str,
        single_key: str | None,
    ) -> None:
        """Invalid, unknown, server-only (ADMIN_KEY), derived (sidecar_url), or wrong-version imports 422 atomically."""
        test_client.put(
            "/api/admin/settings", json={"settings": {"ai_call_timeout": "10"}}
        )
        resp = test_client.post("/api/admin/settings/import", json=body)
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        if expected_snippet:
            assert expected_snippet in detail
        if single_key:
            assert detail.count(single_key) == 1
        assert _settings_item(test_client, "ai_call_timeout")["value"] == "10"

    @pytest.mark.parametrize(
        ("key", "raw_value", "expected_export", "expected_masked_to", "secret_tokens"),
        [
            (
                "additional_repos",
                "main:https://user:pass@github.com/org/repo@secret-token",  # pragma: allowlist secret
                "main:https://github.com/org/repo",
                "main:https://***@github.com/org/repo@***",
                ["user:pass", "secret-token"],
            ),
            (
                "tests_repo_url",
                "https://user:pass@github.com/org/tests",  # pragma: allowlist secret
                "https://github.com/org/tests",
                "https://***@github.com/org/tests",
                ["user:pass"],
            ),
            (
                "tests_repo_url",
                "git://user:pass@host/repo",  # pragma: allowlist secret
                "git://host/repo",
                "git://***@host/repo",
                ["user:pass"],
            ),
            (
                "tests_repo_url",
                "https://user:pass@[broken",  # pragma: allowlist secret
                "https://[broken",
                "https://***@[broken",
                ["user:pass"],
            ),
            (
                "tests_repo_url",
                "https://git.example/repo?token=SECRET#frag",  # pragma: allowlist secret
                "https://git.example/repo",
                "https://git.example/repo?***",
                ["SECRET"],
            ),
            (
                "additional_repos",
                "infra:https://git.example/infra?token=SECRET",  # pragma: allowlist secret
                "infra:https://git.example/infra",
                "infra:https://git.example/infra?***",
                ["SECRET"],
            ),
            (
                "additional_repos",
                "main:https://github.com/org/repo@secret-token,other:https://user:pass@github.com/org/other,",  # pragma: allowlist secret
                None,
                "***",
                ["secret-token", "user:pass"],
            ),
        ],
    )
    def test_export_and_import_credential_scrubbing_and_roundtrip_preservation(
        self,
        test_client,
        key: str,
        raw_value: str,
        expected_export: str | None,
        expected_masked_to: str,
        secret_tokens: list[str],
    ) -> None:
        """Default export strips credentials (or skips malformed); import masks diff & preserves target tokens."""
        imp = test_client.post(
            "/api/admin/settings/import",
            json={"version": 1, "settings": {key: raw_value}},
        )
        assert imp.status_code == 200, imp.text
        assert imp.json()["applied"][key]["to"] == expected_masked_to
        for tok in secret_tokens:
            assert tok not in imp.text

        doc = test_client.get("/api/admin/settings/export").json()
        for tok in secret_tokens:
            assert tok not in json.dumps(doc)
        if expected_export is None:
            assert key not in doc["settings"]
        else:
            assert doc["settings"][key] == expected_export
            reimp = test_client.post(
                "/api/admin/settings/import",
                json={"version": 1, "settings": doc["settings"]},
            )
            assert reimp.status_code == 200
            assert key in reimp.json()["unchanged"]
            assert key not in reimp.json()["applied"]
            assert _settings_item(test_client, key)["value"] == raw_value

        sens = test_client.get(
            "/api/admin/settings/export", params={"include_sensitive": "true"}
        ).json()
        assert sens["settings"][key] == raw_value


class TestIntegrationConnectionEndpoints:
    """Tests for POST /api/admin/settings/test/{integration}."""

    _NO_ADMIN_HEADERS: ClassVar[dict[str, str]] = {"Authorization": ""}
    _DD_APP_KEY: ClassVar[str] = "b" * 40  # pragma: allowlist secret

    def test_capabilities_exclude_removed_greenwave_flags(self) -> None:
        """Removed ResultsDB/default-product-version flags are absent from caps."""
        from rootcoz import main as main_module

        caps = main_module._build_capabilities(Settings(_env_file=None))
        assert "exporters" in caps
        assert "greenwave_waivers" not in caps
        assert "greenwave_has_default_product_version" not in caps

    @pytest.mark.parametrize(
        ("env", "exp_enabled", "exp_url", "exp_server_tok", "exp_att_reason"),
        [
            (
                {
                    "GITLAB_URL": "https://gitlab.example.com/sub/",
                    "GITLAB_TOKEN": "glpat-cap-server-tok",  # pragma: allowlist secret  # gitleaks:allow
                    "PUBLIC_BASE_URL": "https://rootcoz.example.com",
                },
                True,
                "https://gitlab.example.com/sub",
                True,
                "available",
            ),
            (
                {
                    "GITLAB_URL": "https://gitlab.example.com",
                    "ENABLE_GITLAB_ISSUES": "false",
                    "PUBLIC_BASE_URL": "https://rootcoz.example.com",
                },
                False,
                "https://gitlab.example.com",
                False,
                "tracker_disabled",
            ),
            (
                {
                    "GITLAB_URL": "https://gitlab.example.com",
                },
                True,
                "https://gitlab.example.com",
                False,
                "public_base_url_required",
            ),
            (
                {},
                False,
                "",
                False,
                "tracker_disabled",
            ),
        ],
    )
    def test_capabilities_gitlab_fields(
        self,
        test_client,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        exp_enabled: bool,
        exp_url: str,
        exp_server_tok: bool,
        exp_att_reason: str,
    ) -> None:
        """GET /api/capabilities exposes gitlab_issues_enabled, gitlab_url, server_gitlab_token, and report_gitlab."""
        for key in (
            "GITLAB_URL",
            "GITLAB_TOKEN",
            "ENABLE_GITLAB_ISSUES",
            "PUBLIC_BASE_URL",
        ):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        clear_settings_cache()
        try:
            resp = test_client.get("/api/capabilities")
        finally:
            clear_settings_cache()
        assert resp.status_code == 200
        caps = resp.json()
        assert caps["gitlab_issues_enabled"] is exp_enabled
        assert caps["gitlab_url"] == exp_url
        assert caps["server_gitlab_token"] is exp_server_tok
        assert caps["issue_attachments"]["report_gitlab"] == {
            "available": exp_att_reason == "available",
            "reason": exp_att_reason,
        }

    @pytest.mark.parametrize(
        ("repo_url", "gitlab_url", "expected"),
        [
            (
                "https://gitlab.example.com/group/project",
                "https://gitlab.example.com",
                ("https://gitlab.example.com", "group/project"),
            ),
            (
                "http://gitlab.example.com/group/project.git",
                "http://gitlab.example.com",
                ("http://gitlab.example.com", "group/project"),
            ),
            (
                "git://gitlab.example.com/group/project.git",
                "https://gitlab.example.com",
                ("https://gitlab.example.com", "group/project"),
            ),
            (
                "https://GITLAB.EXAMPLE.COM/group/sub/deep/project/",
                "https://gitlab.example.com/",
                ("https://gitlab.example.com", "group/sub/deep/project"),
            ),
            (
                "https://gitlab.example.com:443/group/project?ref=main#top",
                "https://gitlab.example.com",
                ("https://gitlab.example.com", "group/project"),
            ),
            (
                "https://gitlab.example.com:8443/group/project.git",
                "https://gitlab.example.com:8443",
                ("https://gitlab.example.com:8443", "group/project"),
            ),
            (
                "https://gitlab.example.com/gitlab/group/sub/project.git",
                "https://gitlab.example.com/gitlab",
                ("https://gitlab.example.com/gitlab", "group/sub/project"),
            ),
            (
                "https://oauth2:glpat-embedded-secret@gitlab.example.com/group/project",  # pragma: allowlist secret  # gitleaks:allow
                "https://gitlab.example.com",
                ("https://gitlab.example.com", "group/project"),
            ),
            (
                "https://gitlab.example.com/group/proj//",
                "https://gitlab.example.com",
                ("https://gitlab.example.com", "group/proj"),
            ),
            (
                "https://gitlab.example.com/group/proj.GIT",
                "https://gitlab.example.com",
                ("https://gitlab.example.com", "group/proj"),
            ),
            (
                "https://gitlab.example.com/team/my%2Dproject",
                "https://gitlab.example.com",
                ("https://gitlab.example.com", "team/my-project"),
            ),
            (
                "https://gitlab.example.com/team/my%2Dproject%2Egit",
                "https://gitlab.example.com",
                ("https://gitlab.example.com", "team/my-project"),
            ),
        ],
    )
    def test_parse_gitlab_repo_url_valid(
        self, repo_url: str, gitlab_url: str, expected: tuple[str, str]
    ) -> None:
        from rootcoz.gitlab import parse_gitlab_repo_url

        assert parse_gitlab_repo_url(repo_url, gitlab_url) == expected

    @pytest.mark.parametrize(
        ("repo_url", "gitlab_url", "secret_sentinel"),
        [
            (
                "https://gitlab.example.com/group/project",
                "",
                "",
            ),
            (
                "",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://oauth2:glpat-host-mismatch-secret@other.example.com/group/project",  # pragma: allowlist secret  # gitleaks:allow
                "https://gitlab.example.com",
                "glpat-host-mismatch-secret",  # pragma: allowlist secret  # gitleaks:allow
            ),
            (
                "https://gitlab.example.com:9443/group/project",
                "https://gitlab.example.com:8443",
                "",
            ),
            (
                "https://gitlab.example.com/gitlab2/group/project",
                "https://gitlab.example.com/gitlab",
                "",
            ),
            (
                "https://gitlab.example.com/single-segment",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/group/../other/project",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/group/..proj",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/group/project\nsecret_line",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://oauth2:glpat-ctrl-secret@gitlab.example.com/group/proj\x00ect",  # pragma: allowlist secret  # gitleaks:allow
                "https://gitlab.example.com",
                "glpat-ctrl-secret",  # pragma: allowlist secret  # gitleaks:allow
            ),
            (
                "ftp://gitlab.example.com/group/project",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/group/proj@bad",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/group/proj/.git",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/team%2Fproj",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/team/sub%2Fproj",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/team/%2e%2e/proj",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/team/my%252Dproject",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/team/my%20project",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/team/my%40project",
                "https://gitlab.example.com",
                "",
            ),
            (
                "https://gitlab.example.com/team/my%5Cproject",
                "https://gitlab.example.com",
                "",
            ),
        ],
    )
    def test_parse_gitlab_repo_url_invalid_without_echoing_secret(
        self, repo_url: str, gitlab_url: str, secret_sentinel: str
    ) -> None:
        from rootcoz.gitlab import parse_gitlab_repo_url

        with pytest.raises(ValueError) as exc_info:
            parse_gitlab_repo_url(repo_url, gitlab_url)
        if secret_sentinel:
            assert secret_sentinel not in str(exc_info.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "repo_url",
        [
            "https://gitlab.example.com/team/my%2Dproject",
            "https://gitlab.example.com/team/my%2Dproject%2Egit",
        ],
    )
    async def test_gitlab_issues_url_normalizes_percent_encoded_unreserved_chars(
        self, repo_url: str
    ) -> None:
        from rootcoz.gitlab import (
            create_gitlab_issue,
            parse_gitlab_repo_url,
            search_gitlab_duplicates,
        )

        gitlab_url = "https://gitlab.example.com"
        expected_issues_url = (
            "https://gitlab.example.com/api/v4/projects/team%2Fmy-project/issues"
        )
        assert parse_gitlab_repo_url(repo_url, gitlab_url) == (
            gitlab_url,
            "team/my-project",
        )

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.get.return_value = httpx.Response(
            200,
            json=[],
            request=httpx.Request("GET", expected_issues_url),
        )
        fake_client.post.return_value = httpx.Response(
            201,
            json={
                "iid": 7,
                "title": "Bug",
                "web_url": "https://gitlab.example.com/team/my-project/-/issues/7",
            },
            request=httpx.Request("POST", expected_issues_url),
        )

        with patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client):
            await search_gitlab_duplicates("Bug", repo_url, gitlab_url)
            created = await create_gitlab_issue(
                title="Bug",
                body="Details",
                repo_url=repo_url,
                gitlab_url=gitlab_url,
                gitlab_token="$$GLTOKEN_norm_test$$",  # pragma: allowlist secret  # gitleaks:allow
            )

        assert fake_client.get.call_args.args[0] == expected_issues_url
        assert fake_client.post.call_args.args[0] == expected_issues_url
        assert created["number"] == 7

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("raw_token", "expected_headers"),
        [
            (
                "  $$GLTOKEN_dup_search$$  ",  # pragma: allowlist secret  # gitleaks:allow
                {
                    "PRIVATE-TOKEN": "$$GLTOKEN_dup_search$$"  # pragma: allowlist secret  # gitleaks:allow
                },
            ),
            ("", {}),
        ],
    )
    async def test_search_gitlab_duplicates_maps_results_and_strips_token(
        self, raw_token: str, expected_headers: dict[str, str]
    ) -> None:
        from rootcoz.gitlab import search_gitlab_duplicates

        req = httpx.Request(
            "GET",
            "https://gitlab.example.com/api/v4/projects/group%2Fsub%2Fproj/issues",
        )
        payload: list[Any] = [
            {
                "iid": i,
                "title": f"Issue {i}",
                "web_url": f"https://gitlab.example.com/group/sub/proj/-/issues/{i}",
                "state": "opened" if i % 2 else "closed",
            }
            for i in range(1, 7)
        ]
        payload.insert(1, "non-dict-ignored")
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.get.return_value = httpx.Response(200, json=payload, request=req)

        with patch(
            "rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client
        ) as client_cls:
            results = await search_gitlab_duplicates(
                "  login failure  ",
                "https://gitlab.example.com/group/sub/proj.git",
                "https://gitlab.example.com",
                raw_token,
                verify_ssl=False,
            )

        client_cls.assert_called_once_with(
            verify=False, timeout=10.0, follow_redirects=False
        )
        fake_client.get.assert_awaited_once_with(
            "https://gitlab.example.com/api/v4/projects/group%2Fsub%2Fproj/issues",
            params={"search": "login failure", "per_page": 5},
            headers=expected_headers,
        )
        assert results == [
            {
                "number": 1,
                "title": "Issue 1",
                "url": "https://gitlab.example.com/group/sub/proj/-/issues/1",
                "status": "opened",
            },
            {
                "number": 2,
                "title": "Issue 2",
                "url": "https://gitlab.example.com/group/sub/proj/-/issues/2",
                "status": "closed",
            },
            {
                "number": 3,
                "title": "Issue 3",
                "url": "https://gitlab.example.com/group/sub/proj/-/issues/3",
                "status": "opened",
            },
            {
                "number": 4,
                "title": "Issue 4",
                "url": "https://gitlab.example.com/group/sub/proj/-/issues/4",
                "status": "closed",
            },
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("title", "repo_url", "gitlab_url", "token"),
        [
            ("   ", "https://gitlab.example.com/g/p", "https://gitlab.example.com", ""),
            ("Bug", "https://other.example.com/g/p", "https://gitlab.example.com", ""),
            ("Bug", "https://gitlab.example.com/g/p", "", ""),
            (
                "Bug",
                "https://gitlab.example.com/g/p",
                "https://gitlab.example.com",
                "bad\ntoken",
            ),
        ],
    )
    async def test_search_gitlab_duplicates_short_circuits_without_http(
        self, title: str, repo_url: str, gitlab_url: str, token: str
    ) -> None:
        from rootcoz.gitlab import search_gitlab_duplicates

        with patch("rootcoz.gitlab.httpx.AsyncClient") as client_cls:
            results = await search_gitlab_duplicates(title, repo_url, gitlab_url, token)

        assert results == []
        client_cls.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "outcome",
        ["non_200", "invalid_json", "non_list_json", "request_error"],
    )
    async def test_search_gitlab_duplicates_swallows_errors(self, outcome: str) -> None:
        from rootcoz.gitlab import search_gitlab_duplicates

        req = httpx.Request(
            "GET",
            "https://gitlab.example.com/api/v4/projects/g%2Fp/issues",
        )
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        if outcome == "non_200":
            fake_client.get.return_value = httpx.Response(500, text="err", request=req)
        elif outcome == "invalid_json":
            fake_client.get.return_value = httpx.Response(
                200, content=b"not-json", request=req
            )
        elif outcome == "non_list_json":
            fake_client.get.return_value = httpx.Response(
                200, json={"error": "unexpected"}, request=req
            )
        else:
            fake_client.get.side_effect = httpx.ConnectError("down", request=req)

        with patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client):
            results = await search_gitlab_duplicates(
                "failure title",
                "https://gitlab.example.com/g/p",
                "https://gitlab.example.com",
            )

        assert results == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("items", "expected"),
        [
            pytest.param(
                [
                    {
                        "iid": 11,
                        "title": "Object state",
                        "web_url": "https://gitlab.example.com/g/p/-/issues/11",
                        "state": {"name": "opened"},
                    },
                    {
                        "iid": 12,
                        "title": "List state",
                        "web_url": "https://gitlab.example.com/g/p/-/issues/12",
                        "state": ["closed"],
                    },
                    {
                        "iid": 13,
                        "title": "Int state",
                        "web_url": "https://gitlab.example.com/g/p/-/issues/13",
                        "state": 1,
                    },
                ],
                [
                    {
                        "number": 11,
                        "title": "Object state",
                        "url": "https://gitlab.example.com/g/p/-/issues/11",
                        "status": "",
                    },
                    {
                        "number": 12,
                        "title": "List state",
                        "url": "https://gitlab.example.com/g/p/-/issues/12",
                        "status": "",
                    },
                    {
                        "number": 13,
                        "title": "Int state",
                        "url": "https://gitlab.example.com/g/p/-/issues/13",
                        "status": "",
                    },
                ],
                id="non-string-state-coerced-to-empty-string",
            ),
            pytest.param(
                [
                    {
                        "iid": True,
                        "title": "Bool iid",
                        "web_url": "https://gitlab.example.com/g/p/-/issues/1",
                        "state": "opened",
                    },
                    {
                        "iid": 0,
                        "title": "Zero iid",
                        "web_url": "https://gitlab.example.com/g/p/-/issues/2",
                        "state": "opened",
                    },
                    {
                        "iid": "3",
                        "title": "Str iid",
                        "web_url": "https://gitlab.example.com/g/p/-/issues/3",
                        "state": "opened",
                    },
                    {
                        "iid": 4,
                        "title": {"nested": "title"},
                        "web_url": "https://gitlab.example.com/g/p/-/issues/4",
                        "state": "opened",
                    },
                    {
                        "iid": 5,
                        "title": "Bad scheme url",
                        "web_url": "javascript:alert(1)",
                        "state": "opened",
                    },
                ],
                [],
                id="malformed-iid-title-and-web-url-dropped",
            ),
            pytest.param(
                [
                    {
                        "iid": 6,
                        "title": "Empty url",
                        "web_url": "   ",
                        "state": "opened",
                    },
                    {
                        "iid": 7,
                        "title": "Non-str url",
                        "web_url": ["https://gitlab.example.com/g/p/-/issues/7"],
                        "state": "opened",
                    },
                    {
                        "iid": 8,
                        "title": "Valid entry",
                        "web_url": "https://gitlab.example.com/g/p/-/issues/8",
                        "state": "opened",
                    },
                ],
                [
                    {
                        "number": 8,
                        "title": "Valid entry",
                        "url": "https://gitlab.example.com/g/p/-/issues/8",
                        "status": "opened",
                    },
                ],
                id="empty-or-non-str-web-url-dropped-while-valid-kept",
            ),
        ],
    )
    async def test_search_gitlab_duplicates_validates_item_fields(
        self, items: list[dict[str, Any]], expected: list[dict[str, Any]]
    ) -> None:
        from rootcoz.gitlab import search_gitlab_duplicates

        req = httpx.Request(
            "GET",
            "https://gitlab.example.com/api/v4/projects/g%2Fp/issues",
        )
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.get.return_value = httpx.Response(200, json=items, request=req)

        with patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client):
            results = await search_gitlab_duplicates(
                "failure title",
                "https://gitlab.example.com/g/p",
                "https://gitlab.example.com",
            )

        assert results == expected

    @pytest.mark.asyncio
    async def test_create_gitlab_issue_strips_token_whitespace(self) -> None:
        from rootcoz.gitlab import create_gitlab_issue

        req = httpx.Request(
            "POST",
            "https://gitlab.example.com/api/v4/projects/group%2Fproj/issues",
        )
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.return_value = httpx.Response(
            201,
            json={
                "iid": 42,
                "title": "Bug",
                "web_url": "https://gitlab.example.com/group/proj/-/issues/42",
            },
            request=req,
        )
        raw_token = (
            "  $$GLTOKEN_padded123$$  "  # pragma: allowlist secret  # gitleaks:allow
        )
        with patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client):
            created = await create_gitlab_issue(
                title="Bug",
                body="Details",
                repo_url="https://gitlab.example.com/group/proj",
                gitlab_url="https://gitlab.example.com",
                gitlab_token=raw_token,
            )

        assert created["number"] == 42
        sent_headers = fake_client.post.call_args.kwargs["headers"]
        assert sent_headers["PRIVATE-TOKEN"] == raw_token.strip()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(
                {"web_url": "not-a-url", "iid": 1, "title": "t"},
                id="invalid-web-url",
            ),
            pytest.param(
                {"web_url": {"href": "https://x"}, "iid": 1, "title": "t"},
                id="non-string-web-url",
            ),
            pytest.param(
                {"web_url": "", "iid": 1, "title": "t"},
                id="empty-web-url",
            ),
            pytest.param(
                {
                    "web_url": "https://gitlab.example.com/g/p/-/issues/1",
                    "iid": True,
                    "title": "t",
                },
                id="bool-iid",
            ),
            pytest.param(
                {
                    "web_url": "https://gitlab.example.com/g/p/-/issues/1",
                    "iid": "1",
                    "title": "t",
                },
                id="string-iid",
            ),
            pytest.param(
                {
                    "web_url": "https://gitlab.example.com/g/p/-/issues/1",
                    "iid": 1,
                    "title": 123,
                },
                id="non-string-title",
            ),
        ],
    )
    async def test_create_gitlab_issue_invalid_2xx_fields_raise_unreadable(
        self, payload: dict[str, Any]
    ) -> None:
        from rootcoz.gitlab import (
            GitLabUnreadableResponseError,
            create_gitlab_issue,
        )

        req = httpx.Request(
            "POST",
            "https://gitlab.example.com/api/v4/projects/group%2Fproj/issues",
        )
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.__aexit__.return_value = False
        fake_client.post.return_value = httpx.Response(201, json=payload, request=req)
        with (
            patch("rootcoz.gitlab.httpx.AsyncClient", return_value=fake_client),
            pytest.raises(GitLabUnreadableResponseError),
        ):
            await create_gitlab_issue(
                title="Bug",
                body="Details",
                repo_url="https://gitlab.example.com/group/proj",
                gitlab_url="https://gitlab.example.com",
                gitlab_token="$$GLTOKEN_invalid2xx$$",  # pragma: allowlist secret  # gitleaks:allow
            )

    @pytest.mark.parametrize(
        "exc_kind",
        ["redirect", "ssl", "connect_error"],
    )
    def test_gitlab_issue_refusal_marks_not_filed(self, exc_kind: str) -> None:
        import ssl

        from rootcoz.main import _create_may_have_filed, _gitlab_issue_refusal

        req = httpx.Request(
            "POST", "https://gitlab.example.com/api/v4/projects/g%2Fp/issues"
        )
        if exc_kind == "redirect":
            resp = httpx.Response(
                302, headers={"location": "https://other"}, request=req
            )
            exc: Exception = httpx.HTTPStatusError(
                "redirect", request=req, response=resp
            )
        elif exc_kind == "ssl":
            exc = httpx.ConnectError("tls failed", request=req)
            exc.__cause__ = ssl.SSLCertVerificationError("self-signed")
        else:
            exc = httpx.ConnectError("refused", request=req)

        refusal = _gitlab_issue_refusal(exc, subject="bug report")
        refusal.__cause__ = exc
        assert refusal.status_code == 502
        assert getattr(refusal, "issue_may_exist", False) is False
        assert _create_may_have_filed(refusal) is False
        # Cross-layer contract with frontend createOutcomeUnknown (issueCreateError.ts).
        assert re.search(r"\bnot filed\b", refusal.detail, re.IGNORECASE)

    def test_gitlab_issue_refusal_post_send_ssl_drop_warns_may_have_filed(
        self,
    ) -> None:
        import ssl

        from rootcoz.main import _create_may_have_filed, _gitlab_issue_refusal

        req = httpx.Request(
            "POST", "https://gitlab.example.com/api/v4/projects/g%2Fp/issues"
        )
        exc = httpx.ReadError("eof", request=req)
        exc.__cause__ = ssl.SSLEOFError("eof")

        refusal = _gitlab_issue_refusal(exc, subject="bug report")
        refusal.__cause__ = exc
        assert refusal.status_code == 502
        assert _create_may_have_filed(refusal) is True
        assert not re.search(r"\bnot filed\b", refusal.detail, re.IGNORECASE)

    @pytest.mark.parametrize("status_code", [500, 504])
    def test_gitlab_issue_refusal_5xx_marks_issue_may_exist(
        self, status_code: int
    ) -> None:
        from rootcoz.main import _create_may_have_filed, _gitlab_issue_refusal

        req = httpx.Request(
            "POST", "https://gitlab.example.com/api/v4/projects/g%2Fp/issues"
        )
        exc = httpx.HTTPStatusError(
            f"HTTP {status_code}",
            request=req,
            response=httpx.Response(status_code, request=req),
        )
        refusal = _gitlab_issue_refusal(exc, subject="bug report")
        refusal.__cause__ = exc
        assert refusal.status_code == 502
        assert getattr(refusal, "issue_may_exist", False) is True
        assert _create_may_have_filed(refusal) is True
        assert not re.search(r"\bnot filed\b", refusal.detail, re.IGNORECASE)

    @pytest.mark.parametrize("status_code", [400, 422])
    def test_gitlab_issue_refusal_4xx_returns_400_without_echoing_body(
        self, status_code: int
    ) -> None:
        from rootcoz.main import _create_may_have_filed, _gitlab_issue_refusal

        req = httpx.Request(
            "POST", "https://gitlab.example.com/api/v4/projects/g%2Fp/issues"
        )
        exc = httpx.HTTPStatusError(
            f"HTTP {status_code}",
            request=req,
            response=httpx.Response(
                status_code,
                text="secret-upstream-validation-detail",
                request=req,
            ),
        )
        refusal = _gitlab_issue_refusal(exc, subject="bug report")
        refusal.__cause__ = exc
        assert refusal.status_code == 400
        assert getattr(refusal, "issue_may_exist", False) is False
        assert _create_may_have_filed(refusal) is False
        assert "secret-upstream-validation-detail" not in refusal.detail
        assert re.search(r"\bnot filed\b", refusal.detail, re.IGNORECASE)

    @pytest.mark.parametrize(
        ("caller_token", "deploy_token", "expected_exc"),
        [
            pytest.param(
                "glpat-héllo",  # pragma: allowlist secret
                "glpat-deploy-ascii",  # pragma: allowlist secret
                ValueError,
                id="non-ascii-caller-raises-value-error-before-compare",
            ),
            pytest.param(
                "glpat-valid-ascii",  # pragma: allowlist secret
                "glpat-déploy-non-ascii",  # pragma: allowlist secret
                None,
                id="non-ascii-deployment-with-valid-caller-no-type-error",
            ),
            pytest.param(
                "glpat-deploy-exact",  # pragma: allowlist secret
                "glpat-deploy-exact",  # pragma: allowlist secret
                "deployment_refused",
                id="exact-deployment-token-still-refused",
            ),
        ],
    )
    def test_prepare_gitlab_issue_target_token_validation_and_utf8_compare(
        self,
        caller_token: str,
        deploy_token: str,
        expected_exc: type[Exception] | str | None,
    ) -> None:
        from rootcoz.gitlab import (
            GitLabDeploymentCredentialRefused,
            prepare_gitlab_issue_target,
        )

        with patch(
            "rootcoz.gitlab.get_settings",
            return_value=Settings(gitlab_token=SecretStr(deploy_token)),
        ):
            if expected_exc == "deployment_refused":
                with pytest.raises(GitLabDeploymentCredentialRefused):
                    prepare_gitlab_issue_target(
                        "https://gitlab.example.com/group/proj",
                        "https://gitlab.example.com",
                        caller_token,
                    )
            elif expected_exc is ValueError:
                with pytest.raises(
                    ValueError, match="Invalid GitLab token format"
                ) as exc_info:
                    prepare_gitlab_issue_target(
                        "https://gitlab.example.com/group/proj",
                        "https://gitlab.example.com",
                        caller_token,
                    )
                assert not isinstance(exc_info.value, GitLabDeploymentCredentialRefused)
            else:
                base_url, project_path, clean = prepare_gitlab_issue_target(
                    "https://gitlab.example.com/group/proj",
                    "https://gitlab.example.com",
                    caller_token,
                )
                assert (base_url, project_path, clean) == (
                    "https://gitlab.example.com",
                    "group/proj",
                    caller_token,
                )

    @pytest.mark.parametrize(
        ("url", "gitlab_url", "expected"),
        [
            ("https://gitlab.atlassian.net/browse/PROJ-1", "", "jira"),
            ("https://gitlab.atlassian.com/browse/PROJ-1", "", "jira"),
            ("https://jira.gitlab.example.com/browse/PROJ-1", "", "jira"),
            ("https://gitlab.example.com/group/proj/-/issues/42", "", "gitlab"),
            ("https://gitlab.example.com/group/proj", "", "gitlab"),
            ("https://gitlab.atlassian.net/group/proj/-/issues/42", "", "gitlab"),
            (
                "https://code.internal.example/group/proj",
                "https://code.internal.example",
                "gitlab",
            ),
            ("https://github.com/org/gitlab/-/issues/1", "", "github"),
            ("https://enterprise.github.com/org/repo/issues/1", "", "github"),
            ("https://example.com/github.com/not-github", "", ""),
            ("github.com/org/repo/issues/1", "", "github"),
            ("https://example.com/issues/1", "", ""),
        ],
    )
    def test_detect_tracker_type_precedence(
        self, url: str, gitlab_url: str, expected: str
    ) -> None:
        from rootcoz.main import _detect_tracker_type

        assert _detect_tracker_type(url, gitlab_url) == expected

    def test_greenwave_basic_mode_authenticated_request(self, test_client) -> None:
        """A non-bearer mode: the basic strategy authenticates the probe."""
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_auth_mode="basic",
            greenwave_basic_user="svc-rootcoz",
            greenwave_basic_password=SecretStr("not-a-real-password"),
        )
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("Authorization", "")
            return httpx.Response(200, json={"data": []})

        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            self._greenwave_transport_client(handler),
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert data["details"]["auth_mode"] == "basic"
        expected = base64.b64encode(b"svc-rootcoz:not-a-real-password").decode()
        assert seen["authorization"] == f"Basic {expected}"
        assert "not-a-real-password" not in json.dumps(data)

    @pytest.mark.parametrize(
        ("failure", "message_fragment"),
        [
            # An HTTP refusal from WaiverDB itself.
            ("http-403", "WaiverDB connection failed: HTTP 403"),
            # A transport outage: the shared transport turns every
            # httpx.HTTPError into _IntegrationTestError, which is the branch
            # that used to be unreachable and let the failure read as a crash.
            ("connect-error", "ConnectError"),
        ],
    )
    def test_greenwave_connection_failure(
        self, test_client, failure: str, message_fragment: str
    ) -> None:
        """A failed WaiverDB exchange yields ok:false with the mode reported."""
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_api_token=SecretStr("not-a-real-token"),
            greenwave_auth_mode="bearer",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if failure == "connect-error":
                raise httpx.ConnectError("nodename nor servname provided")
            return httpx.Response(403, json={"error": "forbidden"})

        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            self._greenwave_transport_client(handler),
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is False
        assert data["message"].startswith("WaiverDB connection failed: ")
        assert message_fragment in data["message"]
        assert data["details"]["auth_mode"] == "bearer"
        # Neither shape is reported as an unexpected crash.
        assert "unexpected" not in data["message"]

    def test_greenwave_kerberos_no_negotiate_message(self, test_client) -> None:
        """No 401 challenge: reachable, but the keytab was never exercised."""
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_auth_mode="kerberos",
            greenwave_keytab_path="/secrets/rootcoz.keytab",
            greenwave_keytab_principal="rootcoz@EXAMPLE.COM",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": []})

        fake = fake_spnego_module(fresh_spnego_record())
        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            patch.dict(sys.modules, {"spnego": fake}),
            self._greenwave_transport_client(handler),
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert data["details"]["auth_mode"] == "kerberos"
        assert "did not request Negotiate" in data["message"]
        assert "keytab was not exercised" in data["message"]

    def test_greenwave_kerberos_spnego_completed_message(self, test_client) -> None:
        """A completed Negotiate exchange is reported as authenticated.

        Regression: the success message always claimed the keytab was not
        exercised, even when the SPNEGO dance completed — misleading for an
        admin verifying kerberos setup.
        """
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_auth_mode="kerberos",
            greenwave_keytab_path="/secrets/rootcoz.keytab",
            greenwave_keytab_principal="rootcoz@EXAMPLE.COM",
        )
        server_token = base64.b64encode(b"server-challenge").decode()

        def handler(request: httpx.Request) -> httpx.Response:
            if not request.headers.get("Authorization"):
                return httpx.Response(
                    401, headers={"WWW-Authenticate": f"Negotiate {server_token}"}
                )
            return httpx.Response(200, json={"data": []})

        fake = fake_spnego_module(fresh_spnego_record())
        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            patch.dict(sys.modules, {"spnego": fake}),
            self._greenwave_transport_client(handler),
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert data["details"]["auth_mode"] == "kerberos"
        assert "SPNEGO exchange completed" in data["message"]
        assert "not exercised" not in data["message"]

    def test_greenwave_malformed_api_token_is_refused(self, test_client) -> None:
        """A bearer token the transport would refuse fails before any HTTP call."""
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_api_token=SecretStr("bad\ntoken"),
            greenwave_auth_mode="bearer",
        )
        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is False
        assert "GREENWAVE_API_TOKEN" in data["message"]
        MockClient.assert_not_called()

    def test_greenwave_missing_mode_fields_makes_no_http_call(
        self, test_client
    ) -> None:
        """A selected mode with missing fields fails fast, naming the gaps."""
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_auth_mode="bearer",
        )
        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is False
        assert "greenwave_api_token" in data["message"]
        MockClient.assert_not_called()

    def test_greenwave_no_mode_makes_no_http_call(self, test_client) -> None:
        """An unselected mode fails fast without any HTTP request."""
        settings = Settings(greenwave_url="https://waiverdb.example.com")
        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is False
        assert "No Greenwave auth method selected" in data["message"]
        MockClient.assert_not_called()

    def test_greenwave_success(self, test_client) -> None:
        """Greenwave test probes WaiverDB end-to-end with bearer auth."""
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_api_token=SecretStr("not-a-real-token"),
            greenwave_auth_mode="bearer",
        )
        seen: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    str(request.url),
                    request.headers.get("Authorization", ""),
                )
            )
            return httpx.Response(200, json={"data": []})

        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            self._greenwave_transport_client(handler),
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert "waiverdb.example.com" in data["message"]
        assert "subject_type" not in data["message"]
        assert data["details"]["auth_mode"] == "bearer"
        assert "subject_type" not in data["details"]
        assert seen == [
            (
                "https://waiverdb.example.com/api/v1.0/waivers/?limit=1",
                "Bearer not-a-real-token",
            ),
        ]
        assert "not-a-real-token" not in json.dumps(data)

    @pytest.mark.parametrize("error_cls", [FileNotFoundError, OSError])
    def test_greenwave_unreadable_mtls_file_is_reported_and_scrubbed(
        self, test_client, tmp_path, error_cls
    ) -> None:
        """An unreadable mTLS cert/key is a failed test, with the path scrubbed.

        The strategy loads the configured cert/key/CA files into an
        ``ssl.SSLContext`` while the connection test configures its client, so
        a missing file surfaces as an ``OSError`` raised by
        ``auth.client_kwargs()`` inside the connection test's ``try``. It must
        not read as an unexpected crash: the admin needs the selected auth
        mode and an actionable message — and the raw credential path must not
        reach the API response.
        """
        cert = str(tmp_path / "client.crt")
        key = str(tmp_path / "client.key")
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_auth_mode="mtls",
            greenwave_client_cert=cert,
            greenwave_client_key=key,
            greenwave_ca_bundle=str(tmp_path / "ca.pem"),
        )

        with (
            patch("rootcoz.main.get_settings", return_value=settings),
            patch(
                "rootcoz.exporters.greenwave_auth._build_greenwave_ssl_context",
                side_effect=error_cls(2, "No such file or directory", cert),
            ),
        ):
            response = test_client.post("/api/admin/settings/test/greenwave")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is False
        assert data["details"]["auth_mode"] == "mtls"
        assert "WaiverDB connection failed" in data["message"]
        rendered = json.dumps(data)
        assert cert not in rendered
        assert key not in rendered
        assert "<client-cert>" in rendered
        assert "unexpected" not in data["message"]

    @staticmethod
    def _greenwave_transport_client(handler) -> Any:
        """Patch target: real httpx.AsyncClient backed by a MockTransport.

        Running the real client (instead of an AsyncMock) is the point —
        the selected auth mode's ``httpx.Auth`` flow executes against the
        transport, so the test proves the exact code path a push uses.
        """
        real_client = httpx.AsyncClient

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(**kwargs)

        return patch("rootcoz.main.httpx.AsyncClient", factory)

    @staticmethod
    def _mock_async_client(
        get_responses, *, target: str = "rootcoz.main.httpx.AsyncClient"
    ):
        mock_instance = AsyncMock()
        if isinstance(get_responses, (list, BaseException)):
            mock_instance.get.side_effect = get_responses
        else:
            mock_instance.get.return_value = get_responses
        mock_client_cls = MagicMock()
        mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
        return patch(target, mock_client_cls), mock_client_cls

    @staticmethod
    def _http_response(status: int, payload: Any, url: str) -> httpx.Response:
        return httpx.Response(status, json=payload, request=httpx.Request("GET", url))

    def _jira_myself_response(self) -> httpx.Response:
        return self._http_response(
            200,
            {"displayName": "Test User"},
            "https://jira.example.com/rest/api/3/myself",
        )

    def _dd_settings(self, **overrides) -> Settings:
        params: dict[str, Any] = {
            "datadog_api_key": SecretStr("not-a-real-key"),
            "datadog_app_key": SecretStr(self._DD_APP_KEY),
            "datadog_site": "datadoghq.eu",
        }
        params.update(overrides)
        return Settings(**params)

    def test_access_control_and_unknown_integration(self, test_client) -> None:
        assert test_client.post(
            "/api/admin/settings/test/jenkins", headers=self._NO_ADMIN_HEADERS
        ).status_code in (401, 403)
        unknown = test_client.post("/api/admin/settings/test/nonsense")
        assert unknown.status_code == 400
        assert unknown.json() == {"detail": "Unknown integration: nonsense"}

    @pytest.mark.parametrize(
        ("case", "whoami_result", "whoami_exc", "expected_ok", "expected_snippet"),
        [
            (
                "success",
                {
                    "_class": "hudson.security.WhoAmI",
                    "anonymous": False,
                    "authenticated": True,
                    "name": "testuser",
                    "authorities": ["authenticated"],
                },
                None,
                True,
                "",
            ),
            (
                "anonymous",
                {
                    "_class": "hudson.security.WhoAmI",
                    "anonymous": True,
                    "authenticated": True,
                    "name": "anonymous",
                    "authorities": ["anonymous"],
                },
                None,
                False,
                "anonymous",
            ),
            ("missing_anonymous_flag", {"name": "myakove"}, None, False, ""),
            (
                "http_401",
                None,
                jenkins.JenkinsException("authentication failed (HTTP 401)"),
                False,
                "HTTP 401",
            ),
            (
                "conn_refused",
                None,
                jenkins.JenkinsException("connection refused"),
                False,
                "Jenkins connection failed",
            ),
            ("not_configured", None, None, False, "not configured"),
        ],
    )
    def test_jenkins_connection_cases(
        self,
        test_client,
        case: str,
        whoami_result: dict[str, Any] | None,
        whoami_exc: Exception | None,
        expected_ok: bool,
        expected_snippet: str,
    ) -> None:
        if case == "not_configured":
            with patch(
                "rootcoz.main.get_settings", return_value=Settings(jenkins_url="")
            ):
                resp = test_client.post("/api/admin/settings/test/jenkins")
        else:
            with patch("rootcoz.main.JenkinsClient") as mock_cls:
                if whoami_exc is not None:
                    mock_cls.return_value.get_whoami_security.side_effect = whoami_exc
                else:
                    mock_cls.return_value.get_whoami_security.return_value = (
                        whoami_result
                    )
                resp = test_client.post("/api/admin/settings/test/jenkins")
                if case == "success":
                    mock_cls.assert_called_once_with(
                        url="https://jenkins.example.com",
                        username="testuser",
                        password=Settings().jenkins_password,
                        ssl_verify=True,
                        timeout=10,
                    )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is expected_ok
        if expected_snippet:
            assert expected_snippet in data["message"]
        if case == "success":
            assert data["details"]["authenticated_user"] == "testuser"
        elif case == "anonymous":
            assert data["details"]["authenticated_user"] == "anonymous"

    @pytest.mark.parametrize(
        "case", ["basic_ok", "oauth_ok", "oauth_mint_401", "http_401", "malformed_200"]
    )
    def test_jira_connection_probes(self, test_client, case: str) -> None:
        """Jira probes basic/oauth, masks secrets on 401/mint failures, and rejects non-object 200."""
        import rootcoz.jira as jira_module

        jira_module._sa_token_cache.clear()
        if case in ("oauth_ok", "oauth_mint_401"):
            settings = Settings(
                atlassian_oauth_cloud_id="cloud-id-123",
                jira_site_url="https://myorg.atlassian.net",
                jira_auth_mode="oauth",
                jira_oauth_client_secret=SecretStr("ATOA-not-a-real-secret"),
                atlassian_oauth_client_id="test-client-id",
            )
            mint_resp = httpx.Response(
                200 if case == "oauth_ok" else 401,
                json=(
                    {"access_token": "minted-token", "expires_in": 3600}
                    if case == "oauth_ok"
                    else {"error": "invalid_client"}
                ),
                request=httpx.Request("POST", "https://auth.atlassian.com/oauth/token"),
            )
            proj_resp = self._http_response(
                200,
                [{"key": "PROJ"}],
                "https://api.atlassian.com/ex/jira/cloud-id-123/rest/api/3/project",
            )
            patcher, mock_cls = self._mock_async_client(proj_resp)
            instance = mock_cls.return_value.__aenter__.return_value
            instance.post = AsyncMock(return_value=mint_resp)
        else:
            settings = Settings(
                jira_cloud_url="https://jira.example.com",
                jira_auth_mode="basic",
                jira_email="user@example.com",
                jira_api_token=SecretStr("super-secret-token"),
            )
            resp_obj = (
                self._jira_myself_response()
                if case == "basic_ok"
                else self._http_response(
                    401 if case == "http_401" else 200,
                    {"message": "Unauthorized"}
                    if case == "http_401"
                    else ["not", "obj"],
                    "https://jira.example.com/rest/api/3/myself",
                )
            )
            patcher, mock_cls = self._mock_async_client(resp_obj)
            instance = mock_cls.return_value.__aenter__.return_value

        try:
            with patch("rootcoz.main.get_settings", return_value=settings), patcher:
                resp = test_client.post("/api/admin/settings/test/jira")
        finally:
            jira_module._sa_token_cache.clear()
        assert resp.status_code == 200
        data = resp.json()
        assert "super-secret-token" not in json.dumps(data)
        assert "ATOA-not-a-real-secret" not in json.dumps(data)
        if case == "basic_ok":
            assert data["ok"] is True
            assert data["details"] == {"auth_mode": "basic", "user": "Test User"}
            assert (
                _settings_item(test_client, "jira_auth_mode")["jira_verified_method"]
                == "basic"
            )
        elif case == "oauth_ok":
            assert data["ok"] is True
            assert data["details"] == {"auth_mode": "oauth", "user": "service account"}
            assert instance.get.call_args.args[0].endswith("/rest/api/3/project")
            assert instance.get.call_args.kwargs["params"] == {"maxResults": 1}
            assert (
                mock_cls.call_args.kwargs["headers"]["Authorization"]
                == "Bearer minted-token"
            )
            assert (
                _settings_item(test_client, "jira_auth_mode")["jira_verified_method"]
                == "oauth"
            )
        elif case == "oauth_mint_401":
            assert data["ok"] is False and "HTTP 401" in data["message"]
            assert (
                _settings_item(test_client, "jira_auth_mode")["jira_verified_method"]
                == ""
            )
        elif case == "http_401":
            assert data["ok"] is False and "authentication failed" in data["message"]
        else:
            assert data["ok"] is False and "unexpected" in data["message"]
            assert (
                _settings_item(test_client, "jira_auth_mode")["jira_verified_method"]
                == ""
            )

    @pytest.mark.parametrize(
        ("settings_kwargs", "forbidden"),
        [
            (
                {
                    "jira_cloud_url": "https://jira.example.com",
                    "jira_auth_mode": "oauth",
                    "jira_oauth_client_secret": SecretStr("ATOA-not-a-real-secret"),
                },
                "atlassian_oauth_client_id",
            ),
            ({"jira_cloud_url": "", "jira_auth_mode": "basic"}, "jira_cloud_url"),
            (
                {
                    "jira_cloud_url": "",
                    "jira_auth_mode": "basic",
                    "jira_email": "user@example.com",
                },
                "jira_api_token",
            ),
            (
                {
                    "jira_cloud_url": "https://jira.example.com",
                    "jira_email": "user@example.com",
                    "jira_api_token": SecretStr("not-a-real-token"),
                    "jira_pat": "not-a-real-pat",
                    "jira_oauth_client_secret": SecretStr("ATOA-not-a-real-secret"),
                },
                "jira_auth_mode",
            ),
        ],
    )
    def test_jira_unconfigured_or_missing_mode_answers_actor_sentence(
        self, test_client, settings_kwargs: dict[str, Any], forbidden: str
    ) -> None:
        settings = Settings(**settings_kwargs)
        with patch("rootcoz.main.get_settings", return_value=settings):
            resp = test_client.post("/api/admin/settings/test/jira")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False
        assert data["message"] == unavailable_sentence("jira", "server_unconfigured")
        assert forbidden not in data["message"]
        assert (
            _settings_item(test_client, "jira_auth_mode")["jira_verified_method"] == ""
        )

    async def test_jira_verified_method_marker_lifecycle(self, test_client) -> None:
        """Verified marker persists once, survives failed re-test & unrelated edits, skips midflight changes, clears on Jira edits."""
        snapshot = Settings(
            jira_cloud_url="https://jira.example.com",
            jira_auth_mode="basic",
            jira_email="user@example.com",
            jira_api_token=SecretStr("old-token"),
        )
        changed = Settings(
            jira_cloud_url="https://jira.example.com",
            jira_auth_mode="basic",
            jira_email="other@example.com",
            jira_api_token=SecretStr("new-token"),
        )

        # 1. Mid-flight credential change skips writing verification record
        state = {"updated": False}

        def _flip_get(*_a: Any, **_k: Any) -> httpx.Response:
            state["updated"] = True
            return self._jira_myself_response()

        patcher, mock_cls = self._mock_async_client(self._jira_myself_response())
        mock_cls.return_value.__aenter__.return_value.get.side_effect = _flip_get
        with (
            patcher,
            patch(
                "rootcoz.main.get_settings",
                side_effect=lambda: changed if state["updated"] else snapshot,
            ),
        ):
            mid = test_client.post("/api/admin/settings/test/jira").json()
        assert mid["ok"] is True and "changed during the test" in mid["details"]["note"]
        assert (
            _settings_item(test_client, "jira_auth_mode")["jira_verified_method"] == ""
        )

        # 2. Failed marker write reports ok:false
        with (
            patch("rootcoz.main.get_settings", return_value=snapshot),
            self._mock_async_client(self._jira_myself_response())[0],
            patch.object(
                storage,
                "set_server_setting",
                AsyncMock(side_effect=RuntimeError("db down")),
            ),
        ):
            fail_write = test_client.post("/api/admin/settings/test/jira").json()
        assert (
            fail_write["ok"] is False
            and "could not be recorded" in fail_write["message"]
        )

        # 3. Repeated successes write marker once
        with (
            patch("rootcoz.main.get_settings", return_value=snapshot),
            self._mock_async_client(self._jira_myself_response())[0],
        ):
            assert test_client.post("/api/admin/settings/test/jira").json()["ok"]
            assert test_client.post("/api/admin/settings/test/jira").json()["ok"]
        assert (
            len(await storage.get_server_settings_history(key="jira_verified_method"))
            == 1
        )

        # 4. Failed re-test and unrelated setting update preserve marker
        unauth = self._http_response(
            401,
            {"message": "Unauthorized"},
            "https://jira.example.com/rest/api/3/myself",
        )
        with (
            patch("rootcoz.main.get_settings", return_value=snapshot),
            self._mock_async_client(unauth)[0],
        ):
            assert not test_client.post("/api/admin/settings/test/jira").json()["ok"]
        test_client.put(
            "/api/admin/settings", json={"settings": {"ai_call_timeout": "20"}}
        )
        assert (
            _settings_item(test_client, "jira_auth_mode")["jira_verified_method"]
            == "basic"
        )

        # 5. Jira credential or mode update clears marker
        test_client.put(
            "/api/admin/settings", json={"settings": {"jira_pat": "new-pat"}}
        )
        assert (
            _settings_item(test_client, "jira_auth_mode")["jira_verified_method"] == ""
        )
        with (
            patch("rootcoz.main.get_settings", return_value=snapshot),
            self._mock_async_client(self._jira_myself_response())[0],
        ):
            assert test_client.post("/api/admin/settings/test/jira").json()["ok"]
        test_client.put(
            "/api/admin/settings", json={"settings": {"jira_auth_mode": "pat"}}
        )
        assert (
            _settings_item(test_client, "jira_auth_mode")["jira_verified_method"] == ""
        )

    @pytest.mark.parametrize(
        (
            "integration",
            "settings_kwargs",
            "responses",
            "expected_ok",
            "expected_snippet",
        ),
        [
            (
                "github",
                {"github_token": SecretStr("not-a-real-token")},
                httpx.Response(
                    200,
                    json={"login": "octocat"},
                    request=httpx.Request("GET", "https://api.github.com/user"),
                ),
                True,
                "",
            ),
            ("github", None, None, False, "not configured"),
            (
                "reportportal",
                {
                    "reportportal_url": "https://rp.example.com",
                    "reportportal_api_token": SecretStr("not-a-real-token"),
                    "reportportal_project": "my-project",
                },
                httpx.Response(
                    200,
                    json={"id": 1},
                    request=httpx.Request(
                        "GET", "https://rp.example.com/api/v1/project/my-project"
                    ),
                ),
                True,
                "",
            ),
            (
                "reportportal",
                {
                    "reportportal_url": "https://rp.example.com",
                    "reportportal_api_token": SecretStr("not-a-real-token"),
                    "reportportal_project": "my-project",
                },
                httpx.Response(
                    403,
                    json={"message": "Forbidden"},
                    request=httpx.Request(
                        "GET", "https://rp.example.com/api/v1/project/my-project"
                    ),
                ),
                False,
                "Report Portal connection failed",
            ),
            (
                "prow",
                {"prow_url": "https://prow.example.com", "gcs_bucket": "test-bucket"},
                [
                    httpx.Response(
                        200,
                        json={},
                        request=httpx.Request(
                            "GET", "https://prow.example.com/api/jobs"
                        ),
                    ),
                    httpx.Response(
                        200,
                        json={"items": []},
                        request=httpx.Request(
                            "GET",
                            "https://storage.googleapis.com/storage/v1/b/test-bucket/o",
                        ),
                    ),
                ],
                True,
                "listable",
            ),
            (
                "prow",
                {
                    "prow_url": "https://prow.example.com",
                    "gcs_bucket": "private-bucket",
                },
                [
                    httpx.Response(
                        200,
                        json={},
                        request=httpx.Request(
                            "GET", "https://prow.example.com/api/jobs"
                        ),
                    ),
                    httpx.Response(
                        403,
                        json={"error": "Forbidden"},
                        request=httpx.Request(
                            "GET",
                            "https://storage.googleapis.com/storage/v1/b/private-bucket/o",
                        ),
                    ),
                ],
                False,
                "not listable",
            ),
        ],
    )
    def test_github_reportportal_and_prow_connections(
        self,
        test_client,
        integration: str,
        settings_kwargs: dict[str, Any] | None,
        responses: Any,
        expected_ok: bool,
        expected_snippet: str,
    ) -> None:
        settings_patch = (
            patch("rootcoz.main.get_settings", return_value=Settings(**settings_kwargs))
            if settings_kwargs is not None
            else nullcontext()
        )
        if responses is not None:
            http_patch, mock_cls = self._mock_async_client(responses)
        else:
            http_patch, mock_cls = nullcontext(), None
        with settings_patch, http_patch:
            resp = test_client.post(f"/api/admin/settings/test/{integration}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is expected_ok
        if expected_snippet:
            assert expected_snippet in data["message"]
        if integration == "github" and expected_ok:
            assert data["details"] == {"login": "octocat"}
            assert (
                mock_cls.call_args.kwargs["headers"]["Authorization"]
                == "Bearer not-a-real-token"
            )
        elif integration == "prow" and expected_ok:
            assert data["details"]["prow_http_status"] == 200
            inst = mock_cls.return_value.__aenter__.return_value
            assert inst.get.call_args_list[1].kwargs["params"] == {"maxResults": 1}

    @pytest.mark.parametrize(
        ("case", "overrides", "http_resp", "expected_ok", "expected_snippet"),
        [
            (
                "ok_eu",
                {},
                (200, {"valid": True}, "https://api.datadoghq.eu/api/v1/validate"),
                True,
                "site datadoghq.eu",
            ),
            (
                "normalize_site",
                {"datadog_site": "https://api.datadoghq.com/"},
                (200, {"valid": True}, "https://api.datadoghq.com/api/v1/validate"),
                True,
                "site datadoghq.com",
            ),
            (
                "invalid_401",
                {},
                (
                    401,
                    {"errors": ["Invalid"]},
                    "https://api.datadoghq.eu/api/v1/validate",
                ),
                False,
                "API key rejected",
            ),
            (
                "non_dict_200",
                {},
                (200, ["unexpected"], "https://api.datadoghq.eu/api/v1/validate"),
                False,
                "API key rejected",
            ),
            (
                "missing_api_key",
                {"datadog_api_key": None},
                None,
                False,
                "datadog_api_key",
            ),
            (
                "empty_api_key",
                {"datadog_api_key": SecretStr("")},
                None,
                False,
                "datadog_api_key",
            ),
            (
                "missing_app_key",
                {"datadog_app_key": None},
                None,
                False,
                "datadog_app_key",
            ),
            (
                "invalid_site",
                {"datadog_site": "not a site!!"},
                None,
                False,
                "Invalid Datadog site",
            ),
        ],
    )
    def test_datadog_connection_cases(
        self,
        test_client,
        case: str,
        overrides: dict[str, Any],
        http_resp: tuple[int, Any, str] | None,
        expected_ok: bool,
        expected_snippet: str,
    ) -> None:
        settings = self._dd_settings(**overrides)
        resp_obj = self._http_response(*http_resp) if http_resp else None
        patcher, mock_cls = self._mock_async_client(resp_obj)
        with patch("rootcoz.main.get_settings", return_value=settings), patcher:
            resp = test_client.post("/api/admin/settings/test/datadog")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is expected_ok
        assert expected_snippet in data["message"]
        assert "not-a-real-key" not in json.dumps(data)
        assert self._DD_APP_KEY not in json.dumps(data)
        inst = mock_cls.return_value.__aenter__.return_value
        if http_resp is None:
            inst.get.assert_not_called()
        elif case == "ok_eu":
            assert [c.args[0] for c in inst.get.call_args_list] == [
                "https://api.datadoghq.eu/api/v1/validate"
            ]
            assert (
                mock_cls.call_args.kwargs["headers"]["DD-API-KEY"] == "not-a-real-key"
            )
            assert (
                mock_cls.call_args.kwargs["headers"]["DD-APPLICATION-KEY"]
                == self._DD_APP_KEY
            )
        elif case == "normalize_site":
            assert [c.args[0] for c in inst.get.call_args_list] == [
                "https://api.datadoghq.com/api/v1/validate"
            ]

    @pytest.mark.parametrize(
        (
            "case",
            "gitlab_url",
            "token_value",
            "ssl_verify",
            "http_result",
            "expected_ok",
        ),
        [
            (
                "ok",
                "https://gitlab.example.com/",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.Response(200, json={"username": "gl-bot"}),
                True,
            ),
            (
                "ok_ssl_verify_false",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                False,
                httpx.Response(200, json={"username": "gl-bot"}),
                True,
            ),
            (
                "missing_url",
                "",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                None,
                False,
            ),
            (
                "missing_token",
                "https://gitlab.example.com",
                None,
                True,
                None,
                False,
            ),
            (
                "non_ascii_token",
                "https://gitlab.example.com",
                "glpat-café",  # pragma: allowlist secret
                True,
                None,
                False,
            ),
            (
                "http_401",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.Response(401, json={"message": "Unauthorized"}),
                False,
            ),
            (
                "http_403",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.Response(403, json={"message": "Forbidden"}),
                False,
            ),
            (
                "redirect_302",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.Response(
                    302, headers={"Location": "https://login.example.com/sign_in"}
                ),
                False,
            ),
            (
                "invalid_json",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.Response(200, text="<html>login</html>"),
                False,
            ),
            (
                "missing_username",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.Response(200, json={"id": 1}),
                False,
            ),
            (
                "ssl_error",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                "ssl_error",
                False,
            ),
            (
                "connect_error",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.ConnectError("connection refused"),
                False,
            ),
            (
                "timeout",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.TimeoutException("timed out"),
                False,
            ),
            (
                "invalid_url_exc",
                "https://gitlab.example.com",
                "gitlab-admin-token-4409",  # pragma: allowlist secret
                True,
                httpx.InvalidURL(
                    "Invalid port: https://user:secret-url-leak@gitlab.bad:99999"  # pragma: allowlist secret
                ),
                False,
            ),
        ],
    )
    def test_gitlab_connection_cases(
        self,
        test_client,
        caplog,
        case: str,
        gitlab_url: str,
        token_value: str | None,
        ssl_verify: bool,
        http_result: httpx.Response | BaseException | str | None,
        expected_ok: bool,
    ) -> None:
        settings = Settings(
            _env_file=None,
            gitlab_url=gitlab_url,
            gitlab_token=SecretStr(token_value) if token_value is not None else None,
            gitlab_ssl_verify=ssl_verify,
        )
        effective_result: httpx.Response | BaseException | None
        if http_result == "ssl_error":
            ssl_exc = httpx.ConnectError("tls handshake failed")
            ssl_exc.__cause__ = ssl.SSLError("CERTIFICATE_VERIFY_FAILED")
            effective_result = ssl_exc
        else:
            effective_result = http_result

        patcher, mock_cls = self._mock_async_client(
            effective_result, target="rootcoz.gitlab.httpx.AsyncClient"
        )
        with (
            capture_main_logs(caplog, logging.DEBUG),
            patch("rootcoz.main.get_settings", return_value=settings),
            patcher,
        ):
            resp = test_client.post("/api/admin/settings/test/gitlab")

        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is expected_ok
        assert data["message"]
        logged = "\n".join(r.getMessage() for r in caplog.records)
        for secret in (token_value, "secret-url-leak", "gitlab.bad"):
            if secret:
                assert secret not in resp.text and secret not in logged
        if case == "invalid_url_exc":
            assert gitlab_url not in resp.text

        inst = mock_cls.return_value.__aenter__.return_value
        if effective_result is None:
            mock_cls.assert_not_called()
            inst.get.assert_not_called()
        else:
            assert mock_cls.call_args.kwargs["verify"] is ssl_verify
            assert mock_cls.call_args.kwargs["follow_redirects"] is False
            assert (
                inst.get.call_args.args[0] == "https://gitlab.example.com/api/v4/user"
            )
            assert inst.get.call_args.kwargs["headers"] == {
                "PRIVATE-TOKEN": token_value
            }
            if expected_ok:
                assert data["details"] == {"username": "gl-bot"}

    @pytest.mark.parametrize(
        ("env", "steps"),
        [
            pytest.param(
                {},
                [
                    (
                        "put",
                        {
                            "gitlab_url": "https://gitlab-a.example.com",
                            "gitlab_token": "$$GLTOKEN_db_a$$",  # pragma: allowlist secret  # gitleaks:allow
                        },
                        True,
                        "https://gitlab-a.example.com/api/v4/user",
                        "$$GLTOKEN_db_a$$",  # pragma: allowlist secret  # gitleaks:allow
                    ),
                    (
                        "put",
                        {"gitlab_url": "https://gitlab-b.example.com"},
                        False,
                        None,
                        None,
                    ),
                ],
                id="db-save-together-then-url-only-change-refuses",
            ),
            pytest.param(
                {
                    "GITLAB_URL": "https://gitlab-a.example.com",
                    "GITLAB_TOKEN": "$$GLTOKEN_env_a$$",  # pragma: allowlist secret  # gitleaks:allow
                },
                [
                    (
                        "put",
                        {"gitlab_url": "https://gitlab-b.example.com"},
                        False,
                        None,
                        None,
                    ),
                    (
                        "delete",
                        "gitlab_url",
                        True,
                        "https://gitlab-a.example.com/api/v4/user",
                        "$$GLTOKEN_env_a$$",  # pragma: allowlist secret  # gitleaks:allow
                    ),
                ],
                id="env-pair-db-url-override-refuses-then-reset-probes-env",
            ),
            pytest.param(
                {
                    "GITLAB_URL": "https://gitlab-a.example.com",
                    "GITLAB_TOKEN": "$$GLTOKEN_env_a$$",  # pragma: allowlist secret  # gitleaks:allow
                },
                [
                    (
                        "put",
                        {"gitlab_url": "https://gitlab-b.example.com"},
                        False,
                        None,
                        None,
                    ),
                    (
                        "persist",
                        "gitlab_token",
                        False,
                        None,
                        None,
                    ),
                    (
                        "delete",
                        "gitlab_url",
                        True,
                        "https://gitlab-a.example.com/api/v4/user",
                        "$$GLTOKEN_env_a$$",  # pragma: allowlist secret  # gitleaks:allow
                    ),
                ],
                id="env-pair-db-url-override-persist-preserves-env-binding",
            ),
            pytest.param(
                {
                    "GITLAB_TOKEN": "$$GLTOKEN_env_only$$",  # pragma: allowlist secret  # gitleaks:allow
                },
                [
                    (
                        "put",
                        {"gitlab_url": "https://gitlab-b.example.com"},
                        False,
                        None,
                        None,
                    ),
                    (
                        "put",
                        {
                            "gitlab_token": "$$GLTOKEN_db_b$$",  # pragma: allowlist secret  # gitleaks:allow
                        },
                        True,
                        "https://gitlab-b.example.com/api/v4/user",
                        "$$GLTOKEN_db_b$$",  # pragma: allowlist secret  # gitleaks:allow
                    ),
                ],
                id="env-token-without-url-refuses-until-db-token-saved",
            ),
        ],
    )
    def test_gitlab_settings_connection_instance_binding(
        self,
        test_client,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        steps: list[tuple[str, Any, bool, str | None, str | None]],
    ) -> None:
        from rootcoz.config import clear_settings_cache

        for var in ("GITLAB_URL", "GITLAB_TOKEN"):
            monkeypatch.delenv(var, raising=False)
        for var, val in env.items():
            monkeypatch.setenv(var, val)
        clear_settings_cache()

        for action, payload, expected_ok, expected_url, expected_token in steps:
            if action == "put":
                r = test_client.put("/api/admin/settings", json={"settings": payload})
                assert r.status_code == 200, r.text
                assert "gitlab_token_url" not in r.json().get("updated", [])
            elif action == "delete":
                r = test_client.delete(f"/api/admin/settings/{payload}")
                assert r.status_code == 200, r.text
                assert "gitlab_token_url" not in r.json().get("reset_keys", [])
            elif action == "persist":
                r = test_client.post(f"/api/admin/settings/{payload}/persist")
                assert r.status_code == 200, r.text

            ok_resp = self._http_response(
                200,
                {"username": "gl-bot"},
                expected_url or "https://gitlab-a.example.com/api/v4/user",
            )
            patcher, mock_cls = self._mock_async_client(
                ok_resp, target="rootcoz.gitlab.httpx.AsyncClient"
            )
            with patcher:
                resp = test_client.post("/api/admin/settings/test/gitlab")

            assert resp.status_code == 200
            data = resp.json()
            assert data["ok"] is expected_ok
            inst = mock_cls.return_value.__aenter__.return_value
            if expected_ok:
                assert inst.get.call_args.args[0] == expected_url
                assert inst.get.call_args.kwargs["headers"] == {
                    "PRIVATE-TOKEN": expected_token
                }
            else:
                mock_cls.assert_not_called()
                inst.get.assert_not_called()

    def test_error_redaction_and_overall_route_deadline(
        self, test_client, caplog
    ) -> None:
        """Crash logs, HTTP errors, and transport errors never leak URL credentials; hanging testers time out."""
        # 1. Crash catch-all redacts URL password & omits raw exc_info
        crash_url = (
            "https://user:secretpass@jenkins.example.com/"  # pragma: allowlist secret
        )

        async def _crash(_settings: Settings) -> dict[str, Any]:
            raise RuntimeError(f"boom at {crash_url}")

        with (
            patch.dict("rootcoz.main._INTEGRATION_TESTERS", {"jenkins": _crash}),
            capture_main_logs(caplog, logging.WARNING),
        ):
            r_crash = test_client.post("/api/admin/settings/test/jenkins").json()
        assert r_crash["ok"] is False and "secretpass" not in json.dumps(r_crash)
        crash_logs = [r for r in caplog.records if "crashed" in r.getMessage()]
        assert crash_logs and all(
            "secretpass" not in r.getMessage() and r.exc_info is None
            for r in crash_logs
        )

        # 2. HTTP 500 & ConnectError redact URL userinfo/query
        secret_url = "https://user:pass@rp.example.com/?token=topsecret"  # pragma: allowlist secret
        rp_settings = Settings(
            reportportal_url=secret_url,
            reportportal_api_token=SecretStr("not-a-real-token"),
            reportportal_project="my-project",
        )
        for mock_resp in (
            self._http_response(
                500, {"message": "boom"}, f"{secret_url}/api/v1/project/my-project"
            ),
            [httpx.ConnectError(f"refused {secret_url}/api/v1/project/my-project")],
        ):
            with (
                patch("rootcoz.main.get_settings", return_value=rp_settings),
                self._mock_async_client(mock_resp)[0],
            ):
                r_err = test_client.post("/api/admin/settings/test/reportportal").json()
            assert r_err["ok"] is False
            dumped = json.dumps(r_err)
            assert (
                "user:pass" not in dumped
                and "topsecret" not in dumped
                and "token=" not in dumped
            )

        # 3. Route deadline bounds hanging testers
        async def _hang(_settings: Settings) -> dict[str, Any]:
            await asyncio.sleep(60)
            return {"ok": True, "message": "never"}

        with (
            patch.dict("rootcoz.main._INTEGRATION_TESTERS", {"jenkins": _hang}),
            patch("rootcoz.main._INTEGRATION_TEST_TIMEOUT", 0.05),
        ):
            r_timeout = test_client.post("/api/admin/settings/test/jenkins").json()
        assert r_timeout["ok"] is False and "timed out" in r_timeout["message"]


class TestUserTokenTestEndpoint:
    """Tests for POST /api/user/tokens/test/{integration} (#537)."""

    _FAKE_GITHUB_TOKEN = "ghp_own_saved_token_4731"  # pragma: allowlist secret
    _FAKE_GITLAB_TOKEN = "gitlab-own-saved-token-8812"  # pragma: allowlist secret
    _FAKE_JIRA_TOKEN = "jira_own_saved_token_9182"  # pragma: allowlist secret

    async def test_saved_tokens_probe_and_row_isolation(self, test_client) -> None:
        """Probes caller's own row (ignoring username params), returns 200 on failure, never writes jira_verified_method."""
        from rootcoz.main import _IntegrationTestError

        await _tracker_user(
            "other-user",
            github_token="ghp_other_users_token",
            gitlab_token="gitlab-other-users-token",  # pragma: allowlist secret
            gitlab_token_url="https://gitlab.example.com",
        )
        gh_headers = await _tracker_user("own-gh", github_token=self._FAKE_GITHUB_TOKEN)
        probe = AsyncMock(return_value={"login": "octocat"})
        with patch("rootcoz.main._integration_test_get_json", probe):
            ok_gh = test_client.post(
                "/api/user/tokens/test/github?username=other-user",
                headers=gh_headers,
                json={"username": "other-user"},
            )
        assert ok_gh.status_code == 200 and ok_gh.json()["ok"] is True
        assert ok_gh.json()["details"]["login"] == "octocat"
        assert (
            probe.call_args.kwargs["headers"]["Authorization"]
            == f"Bearer {self._FAKE_GITHUB_TOKEN}"
        )

        fail_probe = AsyncMock(
            side_effect=_IntegrationTestError("authentication failed (HTTP 401)")
        )
        with patch("rootcoz.main._integration_test_get_json", fail_probe):
            bad_gh = test_client.post(
                "/api/user/tokens/test/github", headers=gh_headers
            )
        assert bad_gh.status_code == 200 and bad_gh.json()["ok"] is False
        assert "GitHub connection failed" in bad_gh.json()["message"]

        gl_headers = await _tracker_user(
            "own-gl",
            gitlab_token=self._FAKE_GITLAB_TOKEN,
            gitlab_token_url="https://gitlab.example.com",
        )
        gl_settings = Settings(
            _env_file=None,
            gitlab_url="https://gitlab.example.com",
            gitlab_token=SecretStr("gitlab-server-never-used"),
            gitlab_ssl_verify=False,
        )
        gl_ok_patcher, gl_ok_cls = (
            TestIntegrationConnectionEndpoints._mock_async_client(
                httpx.Response(200, json={"username": "gl-own"}),
                target="rootcoz.gitlab.httpx.AsyncClient",
            )
        )
        with (
            patch("rootcoz.main.get_settings", return_value=gl_settings),
            gl_ok_patcher,
        ):
            ok_gl = test_client.post(
                "/api/user/tokens/test/gitlab?username=other-user",
                headers=gl_headers,
                json={"username": "other-user"},
            )
        assert ok_gl.status_code == 200 and ok_gl.json()["ok"] is True
        assert ok_gl.json()["details"] == {"username": "gl-own"}
        assert gl_ok_cls.call_args.kwargs["verify"] is False
        assert gl_ok_cls.call_args.kwargs["follow_redirects"] is False
        gl_inst = gl_ok_cls.return_value.__aenter__.return_value
        assert gl_inst.get.call_args.kwargs["headers"] == {
            "PRIVATE-TOKEN": self._FAKE_GITLAB_TOKEN
        }

        gl_fail_patcher, _ = TestIntegrationConnectionEndpoints._mock_async_client(
            httpx.Response(401, json={"message": "Unauthorized"}),
            target="rootcoz.gitlab.httpx.AsyncClient",
        )
        with (
            patch("rootcoz.main.get_settings", return_value=gl_settings),
            gl_fail_patcher,
        ):
            bad_gl = test_client.post(
                "/api/user/tokens/test/gitlab", headers=gl_headers
            )
        assert bad_gl.status_code == 200 and bad_gl.json()["ok"] is False
        assert bad_gl.json()["message"]
        assert self._FAKE_GITLAB_TOKEN not in bad_gl.text

        jira_headers = await _tracker_user(
            "own-jira", jira_email="own@example.com", jira_token=self._FAKE_JIRA_TOKEN
        )
        jira_probe = AsyncMock(return_value={"displayName": "Own Jira User"})
        with (
            _enable_feature("jira_enabled"),
            patch("rootcoz.main._integration_test_get_json", jira_probe),
        ):
            ok_jira = test_client.post(
                "/api/user/tokens/test/jira", headers=jira_headers
            )
        assert ok_jira.status_code == 200 and ok_jira.json()["ok"] is True
        assert ok_jira.json()["details"] == {
            "auth_mode": "basic",
            "user": "Own Jira User",
        }
        assert jira_probe.call_args.kwargs["auth"] == (
            "own@example.com",
            self._FAKE_JIRA_TOKEN,
        )
        assert await storage.get_server_setting("jira_verified_method") is None

    @pytest.mark.parametrize(
        ("case", "integration", "expected_status", "expected_snippet"),
        [
            ("viewer", "github", 403, ""),
            ("viewer_gitlab", "gitlab", 403, ""),
            ("unknown_integration", "jenkins", 400, "Unknown integration: jenkins"),
            ("bootstrap_admin", "github", 200, "no profile to store one"),
            ("bootstrap_admin_gitlab", "gitlab", 200, ""),
            ("no_saved_gitlab", "gitlab", 200, ""),
            ("unset_gitlab_url", "gitlab", 200, ""),
            ("no_saved_jira", "jira", 200, "Profile Settings"),
            ("legacy_sa_only", "jira", 200, "not a recognized"),
            ("legacy_sa_and_regular", "jira", 200, "service account token"),
        ],
    )
    async def test_access_and_unusable_credentials_refused_without_probing(
        self,
        test_client,
        case: str,
        integration: str,
        expected_status: int,
        expected_snippet: str,
    ) -> None:
        if case in ("viewer", "viewer_gitlab"):
            _, key = await storage.create_user(f"token-{case}", role="viewer")
            headers: dict[str, str] | None = {"Authorization": f"Bearer {key}"}
        elif case in ("bootstrap_admin", "bootstrap_admin_gitlab"):
            headers = None
        elif case == "unset_gitlab_url":
            headers = await _tracker_user(
                "own-gl-no-url", gitlab_token=self._FAKE_GITLAB_TOKEN
            )
        elif case == "legacy_sa_only":
            headers = await _tracker_user("own-leg-1", jira_sa_token="legacy-pat")
        elif case == "legacy_sa_and_regular":
            headers = await _tracker_user(
                "own-leg-2",
                jira_email="both@example.com",
                jira_token=self._FAKE_JIRA_TOKEN,
                jira_sa_token="legacy-pat",
            )
        else:
            headers = await _tracker_user(f"own-{case}")

        # Configure server gitlab_url + server gitlab_token for all cases except
        # unset_gitlab_url, proving missing user token NEVER falls back to server token.
        gl_settings = Settings(
            _env_file=None,
            gitlab_url=""
            if case == "unset_gitlab_url"
            else "https://gitlab.example.com",
            gitlab_token=SecretStr("gitlab-server-no-fallback"),
        )
        probe = AsyncMock(return_value={"displayName": "never"})
        gl_patcher, gl_cls = TestIntegrationConnectionEndpoints._mock_async_client(
            httpx.Response(200, json={"username": "never"}),
            target="rootcoz.gitlab.httpx.AsyncClient",
        )
        settings_ctx = (
            patch("rootcoz.main.get_settings", return_value=gl_settings)
            if integration == "gitlab"
            else _enable_feature("jira_enabled")
        )
        with (
            settings_ctx,
            patch("rootcoz.main._integration_test_get_json", probe),
            gl_patcher,
        ):
            resp = test_client.post(
                f"/api/user/tokens/test/{integration}", headers=headers
            )
        assert resp.status_code == expected_status
        probe.assert_not_called()
        gl_cls.assert_not_called()
        if expected_status == 200:
            assert resp.json()["ok"] is False
            assert resp.json()["message"]
            if expected_snippet:
                assert expected_snippet in resp.json()["message"]
        elif expected_snippet:
            assert expected_snippet in resp.json()["detail"]

    async def test_no_token_value_in_the_response_or_the_logs(
        self, test_client, caplog
    ) -> None:
        """Distinctive saved tokens never appear in response bodies or debug logs."""
        from rootcoz.main import _IntegrationTestError

        gh_headers = await _tracker_user(
            "own-gh-leak", github_token=self._FAKE_GITHUB_TOKEN
        )
        gl_headers = await _tracker_user(
            "own-gl-leak",
            gitlab_token=self._FAKE_GITLAB_TOKEN,
            gitlab_token_url="https://gitlab.example.com",
        )
        jira_headers = await _tracker_user(
            "own-jira-leak",
            jira_email="leak@example.com",
            jira_token=self._FAKE_JIRA_TOKEN,
        )
        probe = AsyncMock(
            side_effect=_IntegrationTestError("authentication failed (HTTP 401)")
        )
        gl_patcher, _ = TestIntegrationConnectionEndpoints._mock_async_client(
            httpx.Response(401, json={"message": "Unauthorized"}),
            target="rootcoz.gitlab.httpx.AsyncClient",
        )
        gl_settings = Settings(_env_file=None, gitlab_url="https://gitlab.example.com")
        with (
            capture_main_logs(caplog, logging.DEBUG),
            patch("rootcoz.main._integration_test_get_json", probe),
            gl_patcher,
        ):
            bodies = [
                test_client.post(
                    "/api/user/tokens/test/github", headers=gh_headers
                ).text,
                test_client.post(
                    "/api/user/tokens/test/jira", headers=jira_headers
                ).text,
            ]
            with patch("rootcoz.main.get_settings", return_value=gl_settings):
                gl_resp = test_client.post(
                    "/api/user/tokens/test/gitlab", headers=gl_headers
                )
                assert gl_resp.status_code == 200
                assert gl_resp.json()["ok"] is False
                assert gl_resp.json()["message"]
                bodies.append(gl_resp.text)
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert caplog.records
        for token in (
            self._FAKE_GITHUB_TOKEN,
            self._FAKE_GITLAB_TOKEN,
            self._FAKE_JIRA_TOKEN,
        ):
            assert all(token not in b for b in bodies) and token not in logged
        assert "integration=github ok=False" in logged
        assert "integration=jira ok=False" in logged


class TestSubmitterAutoTag:
    """Tests for auto-tagging analyses with the submitter username and protecting system tags."""

    def test_ensure_and_strip_submitter_tag_helpers(self) -> None:
        from rootcoz.main import _ensure_submitter_tag, _strip_old_submitter_tag

        assert _ensure_submitter_tag(None, "Alice") == ["alice"]
        assert _ensure_submitter_tag(["nightly"], "Carol") == ["nightly", "carol"]
        assert _ensure_submitter_tag(["Admin"], "admin") == ["Admin"]
        assert _ensure_submitter_tag(["ALICE", "nightly"], "alice") == [
            "ALICE",
            "nightly",
        ]
        assert _ensure_submitter_tag(["nightly"], "") == ["nightly"]
        assert _ensure_submitter_tag(None, "  ") == []
        assert _ensure_submitter_tag([], "re-analyze") == []
        assert _ensure_submitter_tag(["nightly"], "Re-Analyze") == ["nightly"]
        assert _strip_old_submitter_tag(
            ["re-analyze", "nightly"],
            {"request_params": {"submitted_by": "re-analyze"}},
        ) == ["re-analyze", "nightly"]

    @pytest.mark.parametrize(
        ("payload", "expected_tags"),
        [
            (
                {
                    "type": "raw",
                    "failures": [
                        {"test_name": "t", "error_message": "e", "stack_trace": "s"}
                    ],
                    "tags": ["nightly", "regression"],
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                {"nightly", "regression", "admin"},
            ),
            (
                {
                    "type": "jenkins",
                    "job_name": "test-job",
                    "build_number": 1,
                    "tags": ["Admin"],
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
                {"admin"},
            ),
        ],
    )
    def test_analyze_auto_tags_and_dedups_submitter(
        self, test_client, payload: dict[str, Any], expected_tags: set[str]
    ) -> None:
        with patch("rootcoz.main._process_ci_source_analysis"):
            resp = test_client.post("/analyze", json=payload)
        assert resp.status_code == 202
        tags = test_client.get(f"/results/{resp.json()['job_id']}").json()["result"][
            "tags"
        ]
        assert set(tags) == expected_tags and tags.count("admin") == 1

    @pytest.mark.asyncio
    async def test_tag_update_protects_submitter_and_system_tags(
        self, test_client
    ) -> None:
        """PUT /results/{id}/tags preserves submitter & existing system tags, and rejects user-added system tags."""
        data, _ = _post_analyze_queued(
            test_client,
            {
                "type": "raw",
                "failures": [
                    {"test_name": "t", "error_message": "e", "stack_trace": "s"}
                ],
                "ai_provider": "claude",
                "ai_model": "test-model",
            },
        )
        job_id = data["job_id"]
        # User cannot add system tag "re-analyze"
        r1 = test_client.put(
            f"/results/{job_id}/tags", json={"tags": ["re-analyze", "custom"]}
        )
        assert r1.status_code == 200
        assert set(r1.json()["tags"]) == {"custom", "admin"}

        # Existing system tag "re-analyze" and submitter tag cannot be removed
        await storage.patch_result_json(
            job_id, lambda d: d.update({"tags": ["admin", "re-analyze", "nightly"]})
        )
        r2 = test_client.put(f"/results/{job_id}/tags", json={"tags": ["new-tag"]})
        assert r2.status_code == 200
        assert set(r2.json()["tags"]) == {"new-tag", "re-analyze", "admin"}

    @pytest.mark.asyncio
    async def test_reanalyze_replaces_old_submitter_tag(self, test_client) -> None:
        await storage.save_result(
            "job-alice",
            "http://jenkins/job/test-job/1/",
            "completed",
            {
                "summary": "1 failure",
                "job_name": "test-job",
                "build_number": 1,
                "failures": [],
                "tags": ["alice", "nightly"],
                "request_params": encrypt_sensitive_fields(
                    {
                        "job_name": "test-job",
                        "build_number": 1,
                        "ai_provider": "claude",
                        "ai_model": "opus",
                        "jenkins_url": "https://jenkins.example.com",
                        "jenkins_user": "testuser",
                        "jenkins_password": "testpw",  # pragma: allowlist secret
                        "submitted_by": "alice",
                    }
                ),
            },
        )
        with patch("rootcoz.main._process_ci_source_analysis"):
            new_id = test_client.post("/re-analyze/job-alice", json={}).json()["job_id"]
        tags = test_client.get(f"/results/{new_id}").json()["result"]["tags"]
        assert "admin" in tags and "alice" not in tags
        assert "nightly" in tags and "re-analyze" in tags


class TestSanitizeControlChars:
    """Tests for _sanitize_control_chars."""

    @pytest.mark.parametrize(
        "input_val, expected",
        [
            ("alice", "alice"),
            ("", ""),
            ("alice\nfake", "alicefake"),
            ("bob\r\nINFO", "bobINFO"),
            ("tab\there", "tabhere"),
            ("null\x00here", "nullhere"),
            ("del\x7fhere", "delhere"),
            ("\x01\x02test\x1f", "test"),
        ],
        ids=[
            "normal",
            "empty",
            "newline",
            "crlf",
            "tab",
            "null_byte",
            "del_char",
            "mixed_control",
        ],
    )
    def test_sanitize_control_chars(self, input_val: str, expected: str) -> None:
        from rootcoz.main import _sanitize_control_chars

        assert _sanitize_control_chars(input_val) == expected


class TestAiModelsListingAndRefresh:
    """Tests for GET /api/ai-models and POST /api/admin/ai-models/refresh."""

    @staticmethod
    def _request(*, is_admin: bool) -> SimpleNamespace:
        return SimpleNamespace(
            state=principal_state(
                username="alice",
                role="admin" if is_admin else "reviewer",
                is_admin=is_admin,
            )
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_admin", "provider_filter"), [(True, ""), (False, ""), (True, "EnMaaS")]
    )
    async def test_list_ai_models_status_by_scope(
        self, monkeypatch, is_admin: bool, provider_filter: str
    ) -> None:
        from rootcoz import ai_catalog, main

        catalog = {"EnMaaS": [{"provider": "EnMaaS", "id": "m1"}]}
        listing = {"EnMaaS": {"modelListingSupported": True}}
        monkeypatch.setattr(
            main,
            "scoped_models_for_request",
            AsyncMock(
                return_value=ai_catalog.ScopedCatalog(
                    providers=catalog, provider_status=listing
                )
            ),
        )
        data = await main.list_ai_models(
            self._request(is_admin=is_admin), provider=provider_filter
        )
        if provider_filter:
            assert "provider_status" not in data
        else:
            assert data["providers"] == catalog
            assert data["provider_status"]["EnMaaS"]["modelListingSupported"] is True

    @pytest.mark.parametrize(
        "registry_payload",
        [
            None,
            "providers",
            [None, "junk", {"provider": ""}, {"provider": 3}],
            [None, "junk", {"provider": "EnMaaS"}],
        ],
    )
    def test_refresh_ai_models_success_and_malformed_registry_survival(
        self, test_client, monkeypatch, registry_payload: object
    ) -> None:
        from rootcoz import ai_client

        mock_models = [
            {"provider": "EnMaaS", "id": "m1", "name": "M1"},
            {"provider": "gemini", "id": "m2", "name": "M2"},
        ]
        monkeypatch.setattr(
            ai_client,
            "get_sidecar_client",
            lambda: SimpleNamespace(
                get_providers=AsyncMock(return_value=registry_payload)
            ),
        )
        with patch("pi_sidecar_client.get_sidecar_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.refresh_models.return_value = mock_models
            mock_get_client.return_value = mock_client
            resp = test_client.post("/api/admin/ai-models/refresh")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 2 and data["models"] == mock_models
        assert "provider_status" not in data
        mock_client.refresh_models.assert_awaited_once()

    @pytest.mark.parametrize("fail_at", ["get_client", "refresh_call"])
    def test_refresh_ai_models_sidecar_failure_returns_502(
        self, test_client, fail_at: str
    ) -> None:
        if fail_at == "get_client":
            patcher = patch(
                "pi_sidecar_client.get_sidecar_client",
                side_effect=RuntimeError("sidecar down"),
            )
        else:
            mock_client = AsyncMock()
            mock_client.refresh_models.side_effect = RuntimeError("sidecar down")
            patcher = patch(
                "pi_sidecar_client.get_sidecar_client", return_value=mock_client
            )
        with patcher:
            resp = test_client.post("/api/admin/ai-models/refresh")
        assert resp.status_code == 502 and "Failed to refresh" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "admin, credential_source",
    [(False, "user"), (False, "server"), (True, "user"), (True, "server")],
)
async def test_chat_send_validates_with_sender_credentials(
    monkeypatch, tmp_path, admin, credential_source
):
    from rootcoz import ai_catalog, ai_client, main
    from rootcoz.models import ChatMessageRequest

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "send.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.save_ai_session_source("sid", "alice", "openai", credential_source)
    await storage.add_chat_message(
        main.ADMIN_CHAT_JOB_ID if admin else "job",
        "assistant",
        "",
        username="alice",
        ai_provider="openai",
        ai_model="test-model",
        session_id="sid",
    )

    request = SimpleNamespace(
        state=principal_state(
            username="alice", role="admin" if admin else "reviewer", is_admin=admin
        )
    )
    monkeypatch.setattr(
        main,
        "get_result",
        AsyncMock(return_value={"result": {"request_params": {}}}),
    )
    monkeypatch.setattr(
        main.storage, "add_chat_message_pair", AsyncMock(return_value=(1, 2))
    )
    monkeypatch.setattr(main, "notify_chat_changed", lambda *args, **kwargs: None)
    seen = []

    async def validate(provider, model, *, username=None):
        seen.append((username, "validated"))
        return ai_catalog.ResolvedAiSelection(provider, model, credential_source)

    monkeypatch.setattr(ai_catalog, "resolve_ai_selection", validate)
    send = main.send_admin_chat_message if admin else main.send_chat_message
    args = (
        ChatMessageRequest(
            message="hello", ai_provider="openai", ai_model="test-model"
        ),
        request,
        BackgroundTasks(),
    )
    original_user = ai_client.ai_username.set("previous")
    try:
        result = await (send(*args) if admin else send("job", *args))
        assert result["assistant_message_id"] == 2
        # The sender's identity is passed explicitly, without mutating ambient context.
        assert seen == [("alice", "validated")]
        assert ai_client.ai_username.get() == "previous"

        monkeypatch.setattr(
            ai_catalog,
            "resolve_ai_selection",
            AsyncMock(side_effect=ValueError("invalid model")),
        )
        with pytest.raises(HTTPException) as exc:
            await (send(*args) if admin else send("job", *args))
        assert exc.value.status_code == 422
        assert ai_client.ai_username.get() == "previous"
    finally:
        ai_client.ai_username.reset(original_user)


@pytest.mark.asyncio
async def test_admin_chat_init_uses_selected_source(monkeypatch, tmp_path):
    from rootcoz import ai_catalog, ai_client, main
    from rootcoz.engine import chat
    from rootcoz.models import ChatInitRequest

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "admin-init.db")
    await storage.init_db()
    await storage.create_admin_user("alice")

    async def validate(provider, model, *, username=None):
        return ai_catalog.ResolvedAiSelection(provider, model, "server")

    monkeypatch.setattr(main, "_validate_catalog_selection", validate)
    monkeypatch.setattr(chat, "ensure_chat_workspace", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(main.storage, "get_chat_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        main.storage, "get_user_ai_credential_generation", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(main.storage, "add_chat_message", AsyncMock(return_value=1))
    seen = []

    async def init(**kwargs):
        seen.append((ai_client.ai_username.get(), kwargs["pinned_credential_source"]))
        return "session"

    monkeypatch.setattr(chat, "init_admin_chat_session", init)
    request = SimpleNamespace(state=principal_state(username="alice", is_admin=True))
    original_user = ai_client.ai_username.set("previous")
    try:
        body = ChatInitRequest(ai_provider="openai", ai_model="test-model")
        assert (await main.init_admin_chat(request, body))["session_id"] == "session"
        assert seen == [("alice", "server")]
        assert ai_client.ai_username.get() == "previous"
        monkeypatch.setattr(
            chat,
            "init_admin_chat_session",
            AsyncMock(side_effect=RuntimeError("unavailable")),
        )
        await storage.delete_chat_messages(main.ADMIN_CHAT_JOB_ID, username="alice")
        with pytest.raises(RuntimeError, match="unavailable"):
            await main.init_admin_chat(request, body)
        assert ai_client.ai_username.get() == "previous"
    finally:
        ai_client.ai_username.reset(original_user)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_admin_chat_processing_uses_session_source_and_resets_context(
    monkeypatch, tmp_path, fails
):
    from rootcoz import ai_client, main
    from rootcoz.engine import chat

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "admin-process.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.save_ai_session_source("sid", "alice", "openai", "server")
    await storage.add_chat_message(
        main.ADMIN_CHAT_JOB_ID,
        "assistant",
        "",
        username="alice",
        ai_provider="openai",
        ai_model="test-model",
        session_id="sid",
    )

    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(
            ai_provider="openai",
            ai_model="test-model",
            ai_call_timeout=30,
            enable_github_issues=False,
            enable_gitlab_issues=False,
            enable_jira_issues=False,
            gitlab_url="",
            tests_repo_url="",
        ),
    )
    monkeypatch.setattr(
        main.storage, "get_user_ai_credential_generation", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(main.storage, "count_chat_messages", AsyncMock(return_value=0))
    monkeypatch.setattr(chat, "ensure_chat_workspace", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(main, "_build_internal_server_url", lambda: "http://localhost")
    monkeypatch.setattr(chat, "build_admin_custom_tools", lambda **kwargs: [])
    monkeypatch.setattr(main.storage, "update_chat_message_content", AsyncMock())
    monkeypatch.setattr(main.storage, "update_chat_message_status", AsyncMock())
    monkeypatch.setattr(
        main.storage, "get_chat_message_status", AsyncMock(return_value="pending")
    )
    monkeypatch.setattr(
        main.storage,
        "complete_chat_message_if_generation",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(main, "notify_chat_changed", lambda *args, **kwargs: None)
    seen = []

    async def run(**kwargs):
        seen.append((ai_client.ai_username.get(), kwargs["pinned_credential_source"]))
        if fails:
            raise RuntimeError("unavailable")
        return True, "reply", "session"

    monkeypatch.setattr(chat, "admin_chat_with_ai", run)
    original_user = ai_client.ai_username.set("previous")
    try:
        await main._process_admin_chat_message(
            user_msg_id=1,
            assistant_msg_id=2,
            message="hello",
            ai_provider_override="openai",
            ai_model_override="test-model",
            username="alice",
            credential_source="server",
        )
        assert seen == [("alice", "server")]
        assert ai_client.ai_username.get() == "previous"
    finally:
        ai_client.ai_username.reset(original_user)


class TestResolveChatAiConfig:
    """Tests for shared chat provider/model resolution helper."""

    def test_resolve_chat_ai_config_precedence_and_errors(self) -> None:
        from rootcoz.main import _resolve_chat_ai_config

        assert _resolve_chat_ai_config(
            override_provider="cursor",
            override_model="composer-1",
            settings_provider="claude",
            settings_model="sonnet",
            result_data={"ai_provider": "gemini", "ai_model": "pro"},
        ) == ("cursor", "composer-1")
        assert _resolve_chat_ai_config(
            override_provider=None,
            override_model=None,
            settings_provider="claude",
            settings_model="sonnet",
            result_data={"ai_provider": "gemini", "ai_model": ""},
            request_params={"ai_model": "flash"},
        ) == ("gemini", "flash")
        with pytest.raises(RuntimeError, match="Both AI provider and model"):
            _resolve_chat_ai_config(
                override_provider="cursor",
                override_model=None,
                settings_provider="claude",
                settings_model="sonnet",
            )
        with pytest.raises(RuntimeError, match="Server Settings"):
            _resolve_chat_ai_config(
                override_provider=None,
                override_model=None,
                settings_provider="",
                settings_model="",
                is_admin=True,
            )
        with pytest.raises(RuntimeError, match="contact a server administrator"):
            _resolve_chat_ai_config(
                override_provider=None,
                override_model=None,
                settings_provider="",
                settings_model="",
                is_admin=False,
            )


class TestGetJobTestsEndpoint:
    """Tests for GET /api/results/{job_id}/tests."""

    @pytest.mark.asyncio
    async def test_placeholder_status_treated_as_omitted(self, test_client) -> None:
        """Sidecar `{status}` placeholder must not 400 — treat as no filter."""
        await storage.save_result(
            job_id="job-tests-placeholder",
            jenkins_url="https://jenkins.example.com/job/t/1/",
            status="completed",
            result={"summary": "ok"},
        )
        await storage.save_test_entries(
            "job-tests-placeholder",
            [
                {
                    "test_name": "a.pass",
                    "duration": 0.1,
                    "status": "passed",
                },
                {
                    "test_name": "a.fail",
                    "duration": 0.2,
                    "status": "failed",
                },
            ],
        )

        response = test_client.get(
            "/api/results/job-tests-placeholder/tests",
            params={"status": "{status}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 2

    @pytest.mark.asyncio
    async def test_child_scope_filter(self, test_client) -> None:
        """Child filters return only that child's test entries."""
        await storage.save_result(
            job_id="job-tests-child",
            jenkins_url="https://jenkins.example.com/job/pipe/1/",
            status="completed",
            result={"summary": "ok"},
        )
        await storage.save_test_entries(
            "job-tests-child",
            [
                {
                    "test_name": "child.pass",
                    "duration": 1.0,
                    "status": "passed",
                }
            ],
            child_job_name="runner",
            child_build_number=7,
        )

        response = test_client.get(
            "/api/results/job-tests-child/tests",
            params={
                "status": "passed",
                "child_job_name": "runner",
                "child_build_number": 7,
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["entries"][0]["test_name"] == "child.pass"


class TestGetJobResultFullEndpoint:
    """Tests for GET /api/results/{job_id}/full."""

    @pytest.mark.asyncio
    async def test_full_response_joins_everything(self, test_client) -> None:
        """Failures across child jobs are flattened with reviews, comments, and tracked_in joined."""
        result_data = {
            "status": "completed",
            "summary": "2 failures",
            "job_name": "pipeline-main",
            "build_number": 42,
            "passed_count": 10,
            "skipped_count": 2,
            "failed_count": 3,
            "failures": [
                {
                    "test_name": "test_top",
                    "error": "boom",
                    "error_signature": "sig-top",
                    "analysis": {"classification": "CODE ISSUE", "pattern": "NEW"},
                }
            ],
            "child_job_analyses": [
                {
                    "job_name": "child-job",
                    "build_number": 7,
                    "failures": [
                        {
                            "test_name": "test_child",
                            "error": "crash",
                            "error_signature": "sig-child",
                            "analysis": {
                                "classification": "PRODUCT BUG",
                                "pattern": "REGRESSION",
                            },
                        }
                    ],
                    "failed_children": [],
                }
            ],
        }
        await storage.save_result(
            "job-full-1", "http://jenkins", "completed", result_data
        )
        await storage.set_reviewed(
            "job-full-1", "test_top", reviewed=True, username="alice"
        )
        await storage.set_reviewed(
            "job-full-1",
            "test_child",
            reviewed=True,
            username="bob",
            child_job_name="child-job",
            child_build_number=0,
        )
        await storage.add_comment(
            "job-full-1", "test_top", "investigating", username="carol"
        )
        await storage.add_tracked_in_link(
            "job-full-1",
            "test_top",
            "https://github.com/org/repo/issues/1",
            "github",
            tracked_by="alice",
        )

        response = test_client.get("/api/results/job-full-1/full")
        assert response.status_code == 200
        data = response.json()
        assert data["job"]["job_id"] == "job-full-1"
        assert data["job"]["job_name"] == "pipeline-main"
        assert data["job"]["build_number"] == 42
        assert data["counts"] == {"passed": 10, "skipped": 2, "failed": 3}
        top, child = data["failures"]
        assert (
            top["test_name"],
            top["classification"],
            top["reviewed"],
            top["reviewed_by"],
        ) == (
            "test_top",
            "CODE ISSUE",
            True,
            "alice",
        )
        assert (
            child["test_name"],
            child["child_job_name"],
            child["child_build_number"],
            child["reviewed_by"],
        ) == ("test_child", "child-job", 7, "bob")
        assert data["summary"] == {
            "total_failures": 2,
            "reviewed_count": 2,
            "classifications": {"CODE ISSUE": 1, "PRODUCT BUG": 1},
        }
        assert data["comments"][0]["comment"] == "investigating"
        assert "test_top" in data["tracked_in"]

    @pytest.mark.asyncio
    async def test_review_scoping_and_classification_override(
        self, test_client
    ) -> None:
        """Exact child review beats wildcard; bare review never covers child; overrides apply."""
        await storage.save_result(
            "job-full-scope",
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "",
                "failures": [
                    {
                        "test_name": "test_override",
                        "error": "e",
                        "analysis": {"classification": "CODE ISSUE"},
                    }
                ],
                "child_job_analyses": [
                    {
                        "job_name": "runner",
                        "build_number": 9,
                        "failures": [
                            {
                                "test_name": "test_x",
                                "error": "e",
                                "analysis": {"classification": "INFRASTRUCTURE"},
                            },
                            {
                                "test_name": "test_y",
                                "error": "e",
                                "analysis": {"classification": "CODE ISSUE"},
                            },
                        ],
                    }
                ],
            },
        )
        await storage.set_reviewed(
            "job-full-scope",
            "test_x",
            reviewed=True,
            username="wildcard",
            child_job_name="runner",
            child_build_number=0,
        )
        await storage.set_reviewed(
            "job-full-scope",
            "test_x",
            reviewed=True,
            username="exact",
            child_job_name="runner",
            child_build_number=9,
        )
        await storage.set_reviewed(
            "job-full-scope", "test_y", reviewed=True, username="alice"
        )
        await storage.override_classification(
            "job-full-scope", "test_override", "PRODUCT BUG", username="alice"
        )

        data = test_client.get("/api/results/job-full-scope/full").json()
        by_name = {f["test_name"]: f for f in data["failures"]}
        assert by_name["test_override"]["classification"] == "PRODUCT BUG"
        assert by_name["test_x"]["reviewed_by"] == "exact"
        assert (
            by_name["test_y"]["reviewed"] is False
            and by_name["test_y"]["reviewed_by"] == ""
        )
        assert data["summary"]["reviewed_count"] == 1
        assert data["summary"]["classifications"] == {
            "PRODUCT BUG": 1,
            "INFRASTRUCTURE": 1,
            "CODE ISSUE": 1,
        }

    @pytest.mark.asyncio
    async def test_tests_section_pagination_filters_and_invalid_status(
        self, test_client
    ) -> None:
        await storage.save_result(
            "job-full-5",
            "http://jenkins",
            "completed",
            {"status": "completed", "summary": "ok", "passed_count": 3},
        )
        await storage.save_test_entries(
            "job-full-5",
            [
                {"test_name": f"t{i}", "duration": 0.1, "status": "passed"}
                for i in range(3)
            ],
        )
        base = "/api/results/job-full-5/full"
        p1 = test_client.get(f"{base}?limit=2").json()["tests"]
        assert p1["total"] == 3 and len(p1["entries"]) == 2 and p1["has_more"] is True
        p2 = test_client.get(f"{base}?limit=2&offset=2").json()["tests"]
        assert len(p2["entries"]) == 1 and p2["has_more"] is False
        assert test_client.get(f"{base}?status=failed").json()["tests"]["total"] == 0
        bad = test_client.get(base, params={"status": "bogus"})
        assert (
            bad.status_code == 400 and "Invalid status values" in bad.json()["detail"]
        )

    @pytest.mark.asyncio
    async def test_status_codes_and_legacy_string_analysis(self, test_client) -> None:
        """404 for missing, 202 for running, 200 tolerating legacy plain-string analysis."""
        assert test_client.get("/api/results/job-full-missing/full").status_code == 404

        await storage.save_result(
            "job-full-run", "http://jenkins", "running", {"summary": ""}
        )
        r202 = test_client.get("/api/results/job-full-run/full")
        assert r202.status_code == 202
        assert (
            r202.json()["job"]["status"] == "running" and r202.json()["failures"] == []
        )

        await storage.save_result(
            "job-full-legacy",
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "",
                "failures": [
                    {"test_name": "test_legacy", "error": "e", "analysis": "plain text"}
                ],
            },
        )
        r_leg = test_client.get("/api/results/job-full-legacy/full")
        assert r_leg.status_code == 200
        f = r_leg.json()["failures"][0]
        assert (f["classification"], f["pattern"]) == ("", "")
        assert r_leg.json()["summary"]["classifications"] == {}

    @pytest.mark.asyncio
    async def test_compressed_blob_full_and_sparse_reads(self, test_client) -> None:
        """Compressed BLOB result_json serves complete /full and ?fields= responses (#409)."""
        long_analysis = "root cause: " + "detail " * 400
        analysis = {
            "classification": "CODE ISSUE",
            "pattern": "NEW",
            "analysis": long_analysis,
        }
        await storage.save_result(
            "job-zstd-full",
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "2 failures",
                "job_name": "zstd-job",
                "build_number": 11,
                "failures": [
                    {
                        "id": f"zstd-f-{i}",
                        "test_name": f"test_zstd_{i}",
                        "error": "boom " + "detail " * 200,
                        "analysis": analysis,
                    }
                    for i in range(2)
                ],
                "child_job_analyses": [
                    {
                        "job_name": "child-job",
                        "build_number": 3,
                        "failures": [
                            {
                                "id": "zstd-child",
                                "test_name": "test_child",
                                "error": "child boom " + "detail " * 200,
                                "analysis": analysis,
                            }
                        ],
                        "failed_children": [],
                    }
                ],
            },
        )
        async with storage._connect_db() as db:
            row = await (
                await db.execute(
                    "SELECT typeof(result_json) FROM results WHERE job_id = ?",
                    ("job-zstd-full",),
                )
            ).fetchone()
        assert row[0] == "blob"

        full = test_client.get("/api/results/job-zstd-full/full").json()
        assert full["summary"]["total_failures"] == 3
        assert [(f["test_name"], f["classification"]) for f in full["failures"]] == [
            ("test_zstd_0", "CODE ISSUE"),
            ("test_zstd_1", "CODE ISSUE"),
            ("test_child", "CODE ISSUE"),
        ]
        sparse = test_client.get(
            "/results/job-zstd-full",
            params={"fields": "result.failures.analysis,result.summary,status"},
        ).json()
        assert sparse["result"]["summary"] == "2 failures"
        assert sparse["result"]["failures"][0]["analysis"]["analysis"] == long_analysis

    @pytest.mark.asyncio
    async def test_cli_parity_with_endpoint_response(self, test_client) -> None:
        """API client and CLI `results full --json` preserve the exact endpoint payload."""
        await storage.save_result(
            "job-full-parity",
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "1 failure",
                "job_name": "pipeline-parity",
                "build_number": 7,
                "passed_count": 2,
                "skipped_count": 1,
                "failed_count": 1,
                "failures": [
                    {
                        "test_name": "test_parity",
                        "error": "boom",
                        "error_signature": "sig-parity",
                        "analysis": {"classification": "CODE ISSUE", "pattern": "NEW"},
                    }
                ],
            },
        )
        await storage.set_reviewed(
            "job-full-parity", "test_parity", reviewed=True, username="alice"
        )
        await storage.save_test_entries(
            "job-full-parity",
            [
                {"test_name": "t.pass", "duration": 0.1, "status": "passed"},
                {"test_name": "t.skip", "duration": 0.0, "status": "skipped"},
            ],
        )
        await storage.add_comment(
            "job-full-parity", "test_parity", "looks real", username="bob"
        )
        await storage.add_tracked_in_link(
            "job-full-parity",
            "test_parity",
            "https://github.com/org/repo/issues/3",
            "github",
            tracked_by="alice",
        )

        endpoint_payload = test_client.get("/api/results/job-full-parity/full").json()
        api_client = make_test_client(
            lambda request: httpx.Response(200, json=endpoint_payload)
        )
        assert api_client.get_full_result("job-full-parity") == endpoint_payload

        from typer.testing import CliRunner

        from rootcoz.cli import main as cli_main
        from rootcoz.cli.config import ServerConfig

        mock_cli_client = MagicMock()
        mock_cli_client.get_full_result.return_value = endpoint_payload
        with (
            patch.dict(os.environ, {"ROOTCOZ_SERVER": "parity-test"}),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url="http://localhost:8700"),
            ),
            patch("rootcoz.cli.main._get_client", return_value=mock_cli_client),
        ):
            cli_result = CliRunner().invoke(
                cli_main.app, ["results", "full", "job-full-parity", "--json"]
            )
        assert cli_result.exit_code == 0
        assert json.loads(cli_result.output) == endpoint_payload


class TestGetJobResultsFullEndpoint:
    """Tests for GET /api/results/full (batch, issue #492)."""

    @pytest.mark.asyncio
    async def test_batch_order_dedupe_missing_and_truncation_free(
        self, test_client
    ) -> None:
        """Preserves request order, deduplicates, reports missing, never truncates 120 failures."""
        for job_id, fail_count in (("batch-c", 0), ("batch-a", 120), ("batch-b", 0)):
            await storage.save_result(
                job_id,
                "http://jenkins",
                "completed",
                {
                    "job_name": f"pipe-{job_id}",
                    "build_number": 1,
                    "failures": [
                        {
                            "test_name": f"test_{i}",
                            "error": f"boom-{i}",
                            "error_signature": f"sig-{i}",
                            "analysis": {
                                "classification": "CODE ISSUE",
                                "pattern": "NEW",
                            },
                        }
                        for i in range(fail_count)
                    ],
                },
            )

        resp = test_client.get(
            "/api/results/full",
            params=[
                ("job_ids", "batch-c"),
                ("job_ids", "batch-missing-1"),
                ("job_ids", "batch-a"),
                ("job_ids", "batch-b"),
                ("job_ids", "batch-a"),
                ("job_ids", "batch-missing-1"),
            ],
        )
        assert resp.status_code == 200
        data = resp.json()
        assert [j["job"]["job_id"] for j in data["jobs"]] == [
            "batch-c",
            "batch-a",
            "batch-b",
        ]
        assert data["missing"] == ["batch-missing-1"]
        assert data["forbidden"] == []
        assert set(data["jobs"][0]) == {
            "job",
            "counts",
            "failures",
            "summary",
            "comments",
            "tracked_in",
        }
        assert len(data["jobs"][1]["failures"]) == 120

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("params", "expected_snippet"),
        [
            ([], "job_ids"),
            ([("job_ids", f"batch-id-{i}") for i in range(51)], "50"),
            ([("job_ids", "batch-dup")] * 51, "50"),
            ([("job_ids", "x" * 65)], "64"),
            ([("job_ids", "")], "job_ids"),
            ([("job_ids", "   ")], "job_ids"),
            (
                [("job_ids", "batch-a"), ("job_ids", "   "), ("job_ids", "batch-b")],
                "job_ids",
            ),
        ],
    )
    async def test_batch_validation_errors(
        self, test_client, params: list[tuple[str, str]], expected_snippet: str
    ) -> None:
        resp = test_client.get("/api/results/full", params=params)
        assert resp.status_code == 400
        assert expected_snippet in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_batch_accepts_boundary_values(self, test_client) -> None:
        long_id = "x" * 64
        ids = [long_id] + [f"batch-unknown-{i}" for i in range(49)]
        resp = test_client.get(
            "/api/results/full", params=[("job_ids", v) for v in ids]
        )
        assert resp.status_code == 200
        assert len(resp.json()["missing"]) == 50 and long_id in resp.json()["missing"]

    @pytest.mark.asyncio
    async def test_batch_scrubs_items_and_serves_in_progress_jobs_as_200(
        self, test_client, monkeypatch
    ) -> None:
        from rootcoz import main

        await storage.save_result(
            "batch-running",
            "http://jenkins",
            "running",
            {
                "job_name": "pipe",
                "build_number": 4,
                "failures": [
                    {
                        "test_name": "test_partial",
                        "error": "boom",
                        "analysis": {"classification": "CODE ISSUE"},
                    }
                ],
            },
        )
        await storage.add_comment(
            "batch-running", "test_partial", "working", username="carol"
        )
        await storage.add_tracked_in_link(
            "batch-running",
            "test_partial",
            "https://github.com/org/repo/issues/9",
            "github",
            tracked_by="alice",
        )
        real = main.strip_sensitive_from_response
        scrubbed: list[str] = []

        def _spy(payload):
            scrubbed.append(payload["job"]["job_id"])
            return real(payload)

        monkeypatch.setattr(main, "strip_sensitive_from_response", _spy)
        resp = test_client.get("/api/results/full", params={"job_ids": "batch-running"})
        assert resp.status_code == 200
        item = resp.json()["jobs"][0]
        assert item["job"]["status"] == "running" and "tests" not in item
        assert item["comments"][0]["comment"] == "working"
        assert item["tracked_in"]["test_partial"][0]["tracked_in_url"] == (
            "https://github.com/org/repo/issues/9"
        )
        assert scrubbed == ["batch-running"]

    @pytest.mark.asyncio
    async def test_batch_permission_split_matches_single_job_read(
        self, test_client
    ) -> None:
        await storage.save_result(
            "batch-foreign",
            "http://jenkins",
            "completed",
            {
                "job_name": "pipe",
                "build_number": 8,
                "request_params": {"submitted_by": "someone-else"},
                "failures": [
                    {
                        "test_name": "test_f",
                        "error": "boom",
                        "error_signature": "sig-f",
                        "analysis": {"classification": "CODE ISSUE"},
                    }
                ],
            },
        )
        _, viewer_key = await storage.create_user("batch-viewer", role="viewer")
        viewer_headers = {"Authorization": f"Bearer {viewer_key}"}
        assert (
            test_client.put(
                "/results/batch-foreign/reviewed",
                json={"test_name": "test_f", "reviewed": True},
                headers=viewer_headers,
            ).status_code
            == 403
        )
        single = test_client.get(
            "/api/results/batch-foreign/full", headers=viewer_headers
        )
        batch = test_client.get(
            "/api/results/full",
            params={"job_ids": "batch-foreign"},
            headers=viewer_headers,
        )
        assert single.status_code == 200 and batch.status_code == 200
        data = batch.json()
        assert data["forbidden"] == [] and data["missing"] == []
        assert {k: v for k, v in single.json().items() if k != "tests"} == data["jobs"][
            0
        ]


class TestPersistTestEntriesAndCacheCounts:
    """Tests for the shared early-exit counts helper."""

    @pytest.mark.asyncio
    async def test_persists_entries_and_caches_counts(self, test_client) -> None:
        from rootcoz.main import _persist_test_entries_and_cache_counts
        from rootcoz.models import BaseTestEntry
        from rootcoz.sources.base import CISourceResult

        source_result = CISourceResult(
            failures=[],
            passed_tests=[
                BaseTestEntry(test_name="a.pass", duration=0.1, status="passed")
            ],
            skipped_tests=[
                BaseTestEntry(test_name="b.skip", duration=0.0, status="skipped")
            ],
        )
        child_scopes = [
            (
                "child-job",
                3,
                [{"test_name": "c.fail", "duration": 0.2, "status": "failed"}],
            )
        ]
        result_data: dict[str, Any] = {}

        await _persist_test_entries_and_cache_counts(
            "job-counts-1", source_result, child_scopes, result_data
        )

        assert result_data == {
            "passed_count": 1,
            "skipped_count": 1,
            "failed_count": 1,
        }
        entries = await storage.get_test_entries("job-counts-1")
        assert entries["total"] == 3
        # Child entries are stored with their scope
        child_entries = await storage.get_test_entries(
            "job-counts-1", child_job_name="child-job", child_build_number=3
        )
        assert child_entries["total"] == 1
        assert child_entries["entries"][0]["test_name"] == "c.fail"

    @pytest.mark.asyncio
    async def test_no_counts_cached_when_persist_fails(self, test_client) -> None:
        """Persist failure must not leave counts the DB cannot back."""
        from rootcoz.main import _persist_test_entries_and_cache_counts
        from rootcoz.models import BaseTestEntry
        from rootcoz.sources.base import CISourceResult

        source_result = CISourceResult(
            failures=[],
            passed_tests=[
                BaseTestEntry(test_name="a.pass", duration=0.1, status="passed")
            ],
        )
        result_data: dict[str, Any] = {}

        with patch(
            "rootcoz.main.replace_job_test_entries",
            side_effect=RuntimeError("db locked"),
        ):
            await _persist_test_entries_and_cache_counts(
                "job-counts-2", source_result, None, result_data
            )

        assert "passed_count" not in result_data


class TestResolveFailureReview:
    """Unit tests for the shared review-resolution helper."""

    @pytest.mark.parametrize(
        ("test_name", "child_job", "child_build", "expected_user"),
        [
            ("test_x", "runner", 9, "exact-user"),
            ("test_x", "runner", 12, "wildcard-user"),
            ("test_bare", "", 0, "alice"),
            ("test_bare", "runner", 9, None),
            ("test_x", "", 0, None),
            ("test_unreviewed", "", 0, None),
            ("test_anonymous", "", 0, None),
            ("test_nope", "", 0, None),
        ],
    )
    def test_resolve_failure_review_precedence(
        self,
        test_name: str,
        child_job: str,
        child_build: int,
        expected_user: str | None,
    ) -> None:
        from rootcoz.main import resolve_failure_review

        reviews = {
            "test_bare": {"reviewed": True, "username": "alice"},
            "runner#9::test_x": {"reviewed": True, "username": "exact-user"},
            "runner#0::test_x": {"reviewed": True, "username": "wildcard-user"},
            "test_unreviewed": {"reviewed": False, "username": ""},
            "test_anonymous": {"reviewed": True, "username": ""},
        }
        entry = (
            resolve_failure_review(reviews, test_name, child_job, child_build)
            if child_job
            else resolve_failure_review(reviews, test_name)
        )
        assert (entry["username"] if entry else None) == expected_user


class TestReadLogTail:
    """Bounded backwards log tail reader for /api/admin/logs/stream."""

    def test_returns_last_n_lines(self, tmp_path) -> None:
        from rootcoz.main import _read_log_tail

        path = tmp_path / "app.log"
        path.write_text("\n".join(f"line-{i}" for i in range(20)) + "\n")
        assert _read_log_tail(path, 5) == [f"line-{i}" for i in range(15, 20)]

    def test_respects_max_bytes_budget(self, tmp_path) -> None:
        from rootcoz.main import _read_log_tail

        path = tmp_path / "big.log"
        # 50 lines of 100 bytes each; max_bytes=250 should not return all 50
        path.write_bytes((b"y" * 99 + b"\n") * 50)
        result = _read_log_tail(path, 50, max_bytes=250, chunk_size=100)
        assert 0 < len(result) < 50
        assert all(line.startswith("y") for line in result)


class TestLogStream:
    """SSE log stream: the tail is read only after the queue is subscribed."""

    async def _chunks(
        self,
        monkeypatch,
        tmp_path,
        tail_lines: list[str],
        published: list[str],
        expected: int,
    ) -> list[str]:
        """Stream chunks while ``published`` lines land during the tail read.

        Publishing from inside the patched tail reader models a line logged in
        the window between subscribing to the queue and reading the file.
        """
        from rootcoz import main as main_module

        log_path = tmp_path / "app.log"
        log_path.write_text("INFO old line\n")
        monkeypatch.setattr(main_module, "_LOG_FILE", str(log_path))
        monkeypatch.setattr(main_module, "record_audit", AsyncMock())

        def fake_tail(path, n):
            for line in published:
                main_module._log_broadcast.publish(line)
            return tail_lines

        monkeypatch.setattr(main_module, "_read_log_tail", fake_tail)

        from rootcoz.auth import principal as auth_principal

        request = AsyncMock()
        auth_principal.attach_principal(
            request,
            auth_principal.Principal(
                username="admin", role="admin", is_admin=True, authenticated=True
            ),
        )
        request.is_disconnected = AsyncMock(return_value=False)

        response = await main_module.stream_logs(request, lines=100, level="")
        body = response.body_iterator
        try:
            return [
                await asyncio.wait_for(anext(body), timeout=1) for _ in range(expected)
            ]
        finally:
            await body.aclose()

    async def test_line_logged_during_the_tail_read_is_not_lost(
        self, tmp_path, monkeypatch
    ) -> None:
        """A line logged while the file is being read is delivered exactly once."""
        racy = "INFO line logged mid-tail"

        chunks = await self._chunks(
            monkeypatch, tmp_path, ["INFO old line"], [racy], expected=3
        )

        # Tail line, the connect comment, then the live line.
        assert sum(chunk.count(racy) for chunk in chunks) == 1

    async def test_line_present_in_both_sources_is_delivered_once(
        self, tmp_path, monkeypatch
    ) -> None:
        """The live copy of a line the tail already sent is de-duplicated."""
        racy = "INFO line logged mid-tail"

        chunks = await self._chunks(
            monkeypatch, tmp_path, ["INFO old line", racy], [racy], expected=3
        )

        # Both tail lines plus the connect comment; the queued copy matched the
        # tail line already sent, so it was skipped.
        assert sum(chunk.count(racy) for chunk in chunks) == 1


class TestSubmitIntake:
    def test_submit_raw_does_not_require_ai(self, test_client) -> None:
        data, mock_process = _post_submit_queued(
            test_client,
            {
                "type": "raw",
                "failures": [
                    {"test_name": "test_foo", "error_message": "assert False"},
                ],
            },
        )
        assert "job_id" in data
        assert mock_process.await_args.kwargs["ingest_only"] is True

    def test_submit_sets_submitted_state(self, test_client) -> None:
        data, _ = _post_submit_queued(
            test_client,
            {
                "type": "raw",
                "failures": [{"test_name": "t", "error_message": "e"}],
            },
        )
        stored = test_client.get(f"/results/{data['job_id']}").json()
        assert stored["result"]["analysis_state"] == "submitted"

    def test_submit_does_not_persist_artifact_skip(self, test_client) -> None:
        data, mock_process = _post_submit_queued(
            test_client,
            {
                "type": "jenkins",
                "job_name": "test-job",
                "build_number": 1,
            },
        )
        merged = mock_process.await_args.kwargs["merged"]
        assert merged.get_job_artifacts is False
        stored = test_client.get(f"/results/{data['job_id']}").json()
        params = stored["result"]["request_params"]
        assert params.get("get_job_artifacts") is True

    def test_in_place_analyze_keeps_submitter_and_records_analyzer(
        self, test_client
    ) -> None:
        data, _ = _post_submit_queued(
            test_client,
            {
                "type": "raw",
                "failures": [{"test_name": "t", "error_message": "e"}],
            },
        )
        job_id = data["job_id"]

        async def _set_submitter() -> None:
            stored = await storage.get_result(job_id, strip_sensitive=False)
            result = stored["result"]
            result["request_params"]["submitted_by"] = "alice"
            result["tags"] = ["alice"]
            await storage.update_status(job_id, "completed", result)

        asyncio.run(_set_submitter())
        with patch("rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock):
            response = test_client.post(
                f"/results/{job_id}/analyze",
                json={"ai_provider": "claude", "ai_model": "test-model"},
            )
        assert response.status_code == 202, response.text
        stored = test_client.get(f"/results/{job_id}").json()["result"]
        assert stored["request_params"]["submitted_by"] == "alice"
        assert stored["analyzed_by"] == "admin"
        assert stored.get("analyzed_at")
        assert "alice" in stored["tags"]
        assert "admin" not in stored["tags"]

    def test_in_place_analyze_keeps_stored_artifact_opt_out(self, test_client) -> None:
        data, _ = _post_submit_queued(
            test_client,
            {
                "type": "jenkins",
                "job_name": "test-job",
                "build_number": 1,
            },
        )
        job_id = data["job_id"]

        async def _complete_with_artifacts_off() -> None:
            stored = await storage.get_result(job_id, strip_sensitive=False)
            result = stored["result"]
            result["request_params"]["get_job_artifacts"] = False
            await storage.update_status(job_id, "completed", result)

        asyncio.run(_complete_with_artifacts_off())
        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mock_process:
            response = test_client.post(
                f"/results/{job_id}/analyze",
                json={"ai_provider": "claude", "ai_model": "test-model"},
            )
            assert response.status_code == 202, response.text
            merged = mock_process.await_args.kwargs["merged"]
            assert merged.get_job_artifacts is False

    def test_in_place_analyze_requires_submitted(self, test_client) -> None:
        data, _ = _post_analyze_queued(
            test_client,
            {
                "type": "raw",
                "failures": [{"test_name": "t", "error_message": "e"}],
                "ai_provider": "claude",
                "ai_model": "test-model",
            },
        )
        response = test_client.post(f"/results/{data['job_id']}/analyze")
        assert response.status_code == 409

    def test_in_place_analyze_rejects_second_claim(self, test_client) -> None:
        data, _ = _post_submit_queued(
            test_client,
            {
                "type": "jenkins",
                "job_name": "test-job",
                "build_number": 1,
            },
        )
        job_id = data["job_id"]
        asyncio.run(storage.update_status(job_id, "completed"))
        analyze_body = {"ai_provider": "claude", "ai_model": "test-model"}
        with patch("rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock):
            first = test_client.post(f"/results/{job_id}/analyze", json=analyze_body)
            second = test_client.post(f"/results/{job_id}/analyze", json=analyze_body)
        assert first.status_code == 202, first.text
        assert second.status_code == 409

    @pytest.mark.asyncio
    async def test_re_analyze_verdicts_come_from_the_final_attempt(
        self, test_client
    ) -> None:
        """Both flags are per attempt: ``patch_result_json`` re-runs the callback.

        Attempt one finds the failure still running from an earlier run, attempt two
        finds that run finished and records it running again. Answering 409 from the
        first attempt's flag would leave the failure running with no worker behind
        it.
        """
        from rootcoz import storage

        fa = FailureAnalysis(
            test_name="tests.TestRetry.test_one",
            error="ValueError",
            analysis=AnalysisDetail(classification="CODE ISSUE"),
        )
        await storage.save_result(
            "job-reanalyze-retry",
            "",
            "completed",
            {
                "summary": "1 failure",
                "failures": [fa.model_dump(mode="json")],
                "request_params": encrypt_sensitive_fields(
                    {
                        "ai_provider": "claude",
                        "ai_model": "opus",
                        "submitted_by": "admin",
                    }
                ),
            },
        )

        real_patch = storage.patch_result_json
        attempts: list[str] = []

        async def retried(job_id: str, patch_fn: Any, **kwargs: Any) -> None:
            if attempts:
                # The background re-analysis that the 202 started patches on its own.
                await real_patch(job_id, patch_fn, **kwargs)
                return

            def still_running(data: dict[str, Any]) -> None:
                attempts.append("running")
                data["failures"][0]["reanalysis_status"] = "running"
                patch_fn(data)

            await real_patch(job_id, still_running, **kwargs)

            def finished(data: dict[str, Any]) -> None:
                attempts.append("finished")
                data["failures"][0].pop("reanalysis_status", None)
                patch_fn(data)

            await real_patch(job_id, finished, **kwargs)

        with (
            patch("rootcoz.main.patch_result_json", retried),
            patch(
                "rootcoz.main.analyze_failure_group",
                new_callable=AsyncMock,
                return_value=[fa],
            ),
            patch(
                "rootcoz.main._create_ai_auth_header",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch("rootcoz.main.RepositoryManager"),
        ):
            response = test_client.post(f"/api/failures/{fa.id}/re-analyze")

        assert attempts == ["running", "finished"]
        assert response.status_code == 202, response.text

    @pytest.mark.parametrize("previous_status", ["completed", "failed"])
    def test_in_place_analyze_releases_claim_when_enqueue_fails(
        self, test_client, previous_status: str
    ) -> None:
        from fastapi import HTTPException

        data, _ = _post_submit_queued(
            test_client,
            {
                "type": "jenkins",
                "job_name": "test-job",
                "build_number": 1,
            },
        )
        job_id = data["job_id"]
        asyncio.run(storage.update_status(job_id, previous_status))
        analyze_body = {"ai_provider": "claude", "ai_model": "test-model"}
        with patch(
            "rootcoz.main._enqueue_ci_source_analysis",
            side_effect=HTTPException(status_code=422, detail="enqueue failed"),
        ):
            failed = test_client.post(f"/results/{job_id}/analyze", json=analyze_body)
        assert failed.status_code == 422
        stored = test_client.get(f"/results/{job_id}").json()
        assert stored["status"] == previous_status
        with patch("rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock):
            retry = test_client.post(f"/results/{job_id}/analyze", json=analyze_body)
        assert retry.status_code == 202, retry.text

    def test_dashboard_analysis_state_filter(self, test_client) -> None:
        ok = test_client.get(
            "/api/dashboard/filtered", params={"analysis_state": "submitted"}
        )
        assert ok.status_code == 200
        bad = test_client.get(
            "/api/dashboard/filtered", params={"analysis_state": "nope"}
        )
        assert bad.status_code == 400

    @staticmethod
    def _seed_prior_override_for_failure(
        *,
        job_id: str,
        parent_job_name: str,
        test_name: str,
        error_message: str,
        stack_trace: str = "",
        classification: str = "PRODUCT BUG",
        username: str = "alice",
        child_job_name: str = "",
        child_build_number: int = 0,
    ) -> None:
        from rootcoz.engine.core import get_failure_signature, get_legacy_signature
        from rootcoz.models import FailedTest

        ft = FailedTest(
            test_name=test_name,
            error_message=error_message,
            stack_trace=stack_trace,
        )
        sig_v1 = get_legacy_signature(ft)
        sig_v2 = get_failure_signature(ft)

        async def _seed() -> None:
            async with aiosqlite.connect(storage.DB_PATH) as db:
                await db.execute(
                    "INSERT INTO failure_history "
                    "(job_id, job_name, build_number, test_name, error_message, "
                    "error_signature, error_signature_v2, classification, pattern, "
                    "child_job_name, child_build_number) "
                    "VALUES (?, ?, 1, ?, ?, ?, ?, 'CODE ISSUE', 'NEW', ?, ?)",
                    (
                        job_id,
                        parent_job_name,
                        test_name,
                        error_message,
                        sig_v1,
                        sig_v2,
                        child_job_name,
                        child_build_number,
                    ),
                )
                await db.commit()
            await storage.override_classification(
                job_id=job_id,
                test_name=test_name,
                classification=classification,
                child_job_name=child_job_name,
                child_build_number=child_build_number,
                username=username,
                parent_job_name=parent_job_name,
            )

        asyncio.run(_seed())

    def test_submit_carries_forward_matching_human_override(self, test_client) -> None:
        """Smoke test: /submit carries forward a matching prior human override (full matrix in test_carry_forward_overrides.py)."""
        from rootcoz.main import _process_ci_source_analysis

        suite_name = "submit-cf-suite"
        test_name = "tests.cf.test_match"
        err_msg = "AssertionError: widget exploded"
        self._seed_prior_override_for_failure(
            job_id="prior-job-match",
            parent_job_name=suite_name,
            test_name=test_name,
            error_message=err_msg,
            classification="PRODUCT BUG",
            username="alice",
        )
        xml = (
            f'<testsuite name="{suite_name}" tests="1" failures="1">'
            f'<testcase classname="tests.cf" name="test_match">'
            f'<failure message="{err_msg}"/>'
            f"</testcase></testsuite>"
        )
        data, mock_process = _post_submit_queued(
            test_client, {"type": "file", "raw_xml": xml}
        )
        job_id = data["job_id"]
        asyncio.run(_process_ci_source_analysis(**mock_process.await_args.kwargs))

        stored = test_client.get(f"/results/{job_id}").json()
        assert stored["status"] == "completed"
        assert stored["result"]["analysis_state"] == "submitted"
        cls_resp = test_client.get(
            "/history/classifications", params={"job_id": job_id}
        )
        rows = cls_resp.json()["classifications"]
        assert len(rows) == 1
        assert (
            rows[0]["test_name"],
            rows[0]["classification"],
            rows[0]["created_by"],
            rows[0]["is_carried_forward"],
        ) == (
            test_name,
            "PRODUCT BUG",
            "alice",
            True,
        )


def _post_submit_queued(test_client, payload: dict) -> tuple[dict, AsyncMock]:
    with patch(
        "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
    ) as mock_process:
        response = test_client.post("/submit", json=payload)
        assert response.status_code == 202
        data = response.json()
        assert data["status"] == "queued"
        return data, mock_process


class TestAdminUsersPaging:
    """GET /api/admin/users paging and username search (plan E2E-J11)."""

    @staticmethod
    def _seed(test_client, *usernames: str) -> None:
        for username in usernames:
            response = test_client.post(
                "/api/admin/users/create",
                json={"username": username, "role": "viewer"},
            )
            assert response.status_code == 200

    def test_unpaged_call_keeps_every_user_and_reports_the_totals(
        self, test_client
    ) -> None:
        self._seed(test_client, "alice", "bob")

        body = test_client.get("/api/admin/users").json()

        assert {user["username"] for user in body["users"]} == {"alice", "bob"}
        assert body["total"] == 2
        # No limit asked for means nothing was cut, so the page is the whole set.
        assert body["limit"] == 2
        assert body["offset"] == 0

    def test_limit_and_offset_walk_the_unpaged_order_without_overlap(
        self, test_client
    ) -> None:
        self._seed(test_client, "alice", "bob", "carol", "dana")

        everyone = test_client.get("/api/admin/users").json()
        first = test_client.get(
            "/api/admin/users", params={"limit": 2, "offset": 0}
        ).json()
        second = test_client.get(
            "/api/admin/users", params={"limit": 2, "offset": 2}
        ).json()

        assert len(first["users"]) == len(second["users"]) == 2
        # The total ignores limit/offset; each page reports its own window.
        assert first["total"] == second["total"] == 4
        assert (first["limit"], first["offset"]) == (2, 0)
        assert (second["limit"], second["offset"]) == (2, 2)
        # Paged order is the unpaged order, not a reshuffle.
        assert [user["id"] for user in first["users"] + second["users"]] == [
            user["id"] for user in everyone["users"]
        ]
        assert [user["id"] for user in first["users"]] == [
            user["id"] for user in everyone["users"][:2]
        ]

    def test_query_matches_the_username_case_insensitively(self, test_client) -> None:
        self._seed(test_client, "alice", "bob", "malika")

        body = test_client.get("/api/admin/users", params={"q": "AL"}).json()

        assert sorted(user["username"] for user in body["users"]) == [
            "alice",
            "malika",
        ]
        assert body["total"] == 2
        # q and limit combine: total still ignores the page bound.
        paged = test_client.get(
            "/api/admin/users", params={"q": "AL", "limit": 1, "offset": 0}
        ).json()
        assert len(paged["users"]) == 1
        assert paged["total"] == 2

    @pytest.mark.parametrize(
        "params",
        [{"limit": 0}, {"limit": 501}, {"offset": -1}],
        ids=["limit-below-range", "limit-above-range", "negative-offset"],
    )
    def test_out_of_range_paging_is_rejected(self, test_client, params) -> None:
        assert test_client.get("/api/admin/users", params=params).status_code == 422


# -- A refused analysis keeps its sentence (#423) --------------------------
#
# The analysis path never raises to its caller (the AIResult contract), so a
# refusal has to survive as text: through the retry decision, into the
# placeholder row and out as the job's stored error. These tests drive the same
# functions ``/analyze`` ends in, with the sidecar client refusing.

_LIMITS_LITERAL = (
    "Model metadata missing reliable input/output token limits for unknown model. "
    "Declare the model in the agent-dir models.json with contextWindow and maxTokens "
    "to use it with a session API key."
)
_LIMITS_SENTENCE = f"AI session refused: {_LIMITS_LITERAL}"
_LIBRARY_LIMITS = f"Sidecar session creation failed (HTTP 400): {_LIMITS_LITERAL}"
_HTTPX_KEYLESS = (
    "Client error '400 Bad Request' for url 'http://127.0.0.1:9100/sessions'\n"
    "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/400"
)


def _ai_result(*, success: bool, text: str) -> Any:
    """An AIResult whose usage recording is a no-op (no tracker in a unit test)."""
    from pi_sidecar_client import AIResult

    result = AIResult(success=success, text=text, error=None if success else text)
    result.record_usage = AsyncMock()
    return result


def _refusal(monkeypatch, text: str, *, redact_key=None):
    """Make the engine's AI call reach the real refusal mapping.

    conftest denies the engine's AI call outright, so this installs the one
    production layer that turns a sidecar body into a sentence —
    ``_call_with_safe_error`` — over a fake library call that answers ``text``.
    """
    from rootcoz import ai_client

    refused = AsyncMock(
        side_effect=lambda *a, **k: _ai_result(success=False, text=text)
    )
    monkeypatch.setattr(ai_client, "_call_ai", refused)

    async def mapped(prompt, **kwargs):
        return await ai_client._call_with_safe_error(
            ai_client._call_ai, prompt, redact_key=redact_key, **kwargs
        )

    monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mapped)
    return refused


def _one_group():
    from rootcoz.models import FailedTest

    failures = [
        FailedTest(test_name="test_a", error_message="boom", stack_trace="trace")
    ]
    return {"sig-1": failures}, failures


async def _orchestrated(tmp_path):
    from rootcoz.engine.core import run_orchestrated_analysis

    groups, _ = _one_group()
    return await run_orchestrated_analysis(
        groups=groups,
        console_context="console output",
        repo_path=tmp_path,
        ai_provider="claude",
        ai_model="opus",
    )


async def _stored_error(monkeypatch, tmp_path, job_id: str = "refusal-job"):
    """Run the finalisation ``/analyze`` ends in and return the stored row."""
    from rootcoz import main as rootcoz_main

    groups, failures = _one_group()
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / f"{job_id}.db")
    await storage.init_db()
    await storage.save_result(
        job_id, "", "queued", {"status": "queued", "result": {}, "request_params": {}}
    )
    await rootcoz_main._analyze_failures_or_exit(
        job_id=job_id,
        test_failures=failures,
        console_context="console output",
        artifacts_context="",
        metadata_job_name="job",
        display_name="job",
        repo_path=tmp_path,
        ai_provider="claude",
        ai_model="opus",
        merged=Settings(),
        custom_prompt="",
        server_url="",
        peer_ai_configs=None,
        cloned_repos={},
        auth_header="",
        groups=groups,
        source_result=None,
    )
    return await storage.get_result(job_id)


class TestAnalyzeRefusalReachesTheStoredError:
    """The refusal is a sentence the job records, on both credential sources."""

    async def test_keyless_analysis_maps_the_library_4xx(self, tmp_path, monkeypatch):
        """A keyless refusal maps to the generic sentence and is not retried.

        The text is the genuine two-line httpx message, so the old
        ``$``-anchored ``/sessions'?$`` matcher returned ``False`` here.
        """
        from rootcoz import ai_client

        refused = _refusal(monkeypatch, _HTTPX_KEYLESS)
        analyses, _ = await _orchestrated(tmp_path)
        assert refused.await_count == 1
        expected = ai_client._session_refusal(400, _HTTPX_KEYLESS, "claude", "opus")
        assert analyses[0].analysis.details == expected
        assert "(sidecar HTTP 400)" in analyses[0].analysis.details
        assert "models.json" not in analyses[0].analysis.details
        assert analyses[0].analysis.placeholder is True

    async def test_server_credential_analysis_keeps_the_refusal_sentence(
        self, tmp_path, monkeypatch
    ):
        """A stored server key keeps the sidecar's own limits sentence."""
        refused = _refusal(monkeypatch, _LIBRARY_LIMITS)
        stored = await _stored_error(monkeypatch, tmp_path, "refusal-server")
        assert refused.await_count == 1
        assert stored["result"]["error"] == _LIMITS_SENTENCE
        assert stored["result"]["status"] == "failed"
        assert (
            stored["result"]["failures"][0]["analysis"]["details"] == _LIMITS_SENTENCE
        )
        assert stored["result"]["failures"][0]["analysis"]["placeholder"] is True

    async def test_user_keyed_analysis_keeps_the_refusal_sentence(
        self, tmp_path, monkeypatch
    ):
        """The user-credential path carries the same sentence."""
        from rootcoz import ai_client

        async def refuse_client(*_args, **_kwargs):
            # What _call_user_session returns for a caught SessionCreationRefused.
            return ai_client.AIResult(
                success=False, text=_LIMITS_SENTENCE, error=_LIMITS_SENTENCE
            )

        async def mapped(prompt, **kwargs):
            return await ai_client._call_with_safe_error(
                refuse_client, prompt, redact_key="user-key", **kwargs
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mapped)
        stored = await _stored_error(monkeypatch, tmp_path, "refusal-user")
        assert stored["result"]["error"] == _LIMITS_SENTENCE
        assert (
            stored["result"]["failures"][0]["analysis"]["details"] == _LIMITS_SENTENCE
        )

    async def test_refusal_reaches_the_group_placeholder(self, tmp_path, monkeypatch):
        """One refused group carries the sentence; its sibling keeps the generic."""
        from rootcoz import ai_client
        from rootcoz.engine.core import run_orchestrated_analysis
        from rootcoz.models import FailedTest

        _refusal(monkeypatch, _LIBRARY_LIMITS)
        calls = {"n": 0}

        async def mapped(prompt, **kwargs):
            # One concurrency slot below, so the first call is the first group.
            calls["n"] += 1
            if calls["n"] == 1:
                return await ai_client._call_with_safe_error(
                    ai_client._call_ai, prompt, redact_key=None, **kwargs
                )
            return _ai_result(
                success=True,
                text=json.dumps(
                    {
                        "classification": "CODE ISSUE",
                        "pattern": "NEW",
                        "affected_tests": ["test_b"],
                        "details": "real answer",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mapped)
        groups = {
            "sig-a": [FailedTest(test_name="test_a", error_message="boom")],
            "sig-b": [FailedTest(test_name="test_b", error_message="bang")],
        }
        analyses, _ = await run_orchestrated_analysis(
            groups=groups,
            console_context="console",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            max_concurrent_ai_calls=1,
        )
        refused = next(a for a in analyses if a.test_name == "test_a")
        answered = next(a for a in analyses if a.test_name == "test_b")
        assert refused.analysis.details == _LIMITS_SENTENCE
        assert refused.analysis.placeholder is True
        assert answered.analysis.details == "real answer"
        assert answered.analysis.placeholder is False

    async def test_fully_refused_job_is_still_failed(self, tmp_path, monkeypatch):
        """Every group refused is a failed job, not a completed one.

        ``is_failed_analysis`` reads the typed flag, so a refusal placeholder is
        never mistaken for an analysis; the classified-marker case pins the early
        return that keeps a real analysis out of that set.
        """
        from rootcoz.models import (
            AnalysisDetail,
            FailureAnalysis,
            is_failed_analysis,
        )

        _refusal(monkeypatch, _LIBRARY_LIMITS)
        stored = await _stored_error(monkeypatch, tmp_path, "refusal-all")
        assert stored["result"]["status"] == "failed"
        assert stored["result"]["error"] == _LIMITS_SENTENCE
        assert stored["result"]["failed_analysis_groups"] >= 1
        assert stored["result"]["failures"][0]["analysis"]["placeholder"] is True

        classified = FailureAnalysis(
            test_name="t",
            error="boom",
            analysis=AnalysisDetail(
                classification="CODE ISSUE", details=_LIMITS_SENTENCE
            ),
        )
        assert not is_failed_analysis(classified)
        assert classified.analysis.placeholder is False

    async def test_child_build_refusal_is_not_generic(self, tmp_path, monkeypatch):
        """All three child placeholders carry the sentence, not "check server logs"."""
        from rootcoz.models import FailedTest
        from rootcoz.sources import jenkins_source
        from rootcoz.sources.base import run_console_only_analysis

        failure = FailedTest(test_name="test_a", error_message="boom")

        async def refuse(*_args, **_kwargs):
            raise RuntimeError(_LIMITS_SENTENCE)

        # The jenkins module holds its own reference to the analyzer.
        monkeypatch.setattr(jenkins_source, "analyze_failure_group", refuse)
        monkeypatch.setattr("rootcoz.engine.core.analyze_failure_group", refuse)
        analyses, _unique, _failed = await jenkins_source._analyze_grouped_failures(
            [failure],
            console_context="console",
            repo_path=tmp_path,
            artifacts_context="",
        )
        assert analyses[0].analysis.details == _LIMITS_SENTENCE
        assert analyses[0].analysis.placeholder is True

        bundles = jenkins_source._normalize_child_results(
            [("child", 1)], [RuntimeError(_LIMITS_SENTENCE)]
        )
        assert bundles[0].analysis.note == _LIMITS_SENTENCE

        success, rows, error_text = await run_console_only_analysis(
            test_name="child#1",
            console_context="console",
            artifacts_context="",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            server_url="",
            job_id="job",
            additional_repos=None,
            auth_header="",
        )
        assert success is False
        assert error_text == _LIMITS_SENTENCE
        assert rows[0].analysis.details == _LIMITS_SENTENCE

    async def test_refusal_is_identical_when_stored_and_returned(
        self, tmp_path, monkeypatch
    ):
        """One 401 cause: the stored error, the group detail and the chat 422 agree."""
        from rootcoz import ai_client

        body = "upstream rejected the key"
        _refusal(monkeypatch, f"Sidecar session creation failed (HTTP 401): {body}")
        stored = await _stored_error(monkeypatch, tmp_path, "refusal-401")
        sentence = stored["result"]["error"]
        assert sentence == stored["result"]["failures"][0]["analysis"]["details"]
        assert sentence == ai_client._session_refusal(401, body, "claude", "opus")
        assert (
            ai_client.format_chat_ai_user_error(
                f"Sidecar session creation failed (HTTP 401): {body}",
                ai_provider="claude",
                ai_model="opus",
            )
            == sentence
        )
        for word in ("your", "re-enter", "rotate", "the server's"):
            assert word not in sentence


class TestAnalyzeSubmittedJobClaim:
    """The claim's restore half, through the endpoint that calls it (#464)."""

    async def test_a_failed_analyze_enqueue_restores_the_claimed_row(
        self, test_client, temp_db_path: Path
    ) -> None:
        """A failed enqueue must put the ingest window back, not just the status.

        The call site unpacks the claim's four fields and passes all four to the
        release; a signature mismatch there would be a ``TypeError`` on this path
        instead of a restore, and the row would stay ``pending`` (active) forever.
        """
        from rootcoz import main as main_module

        ingest_start = "2026-01-01 10:00:00"
        ingest_end = "2026-01-01 11:00:00"
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.save_result(
                "job-claim",
                "http://jenkins",
                "completed",
                {
                    "job_name": "nightly",
                    "build_number": 7,
                    "analysis_state": "submitted",
                    "request_params": {
                        "analysis_type": "jenkins",
                        "job_name": "nightly",
                        "build_number": 7,
                    },
                },
            )
            async with aiosqlite.connect(temp_db_path) as db:
                await db.execute(
                    "UPDATE results SET analysis_started_at = ?, completed_at = ? "
                    "WHERE job_id = 'job-claim'",
                    (ingest_start, ingest_end),
                )
                await db.commit()

            async def _enqueue_boom(**_kwargs: Any) -> dict:
                raise RuntimeError("enqueue failed")

            # The body carries an AI pair: without one the endpoint fails the
            # config check before it ever claims the row.
            with (
                patch.object(main_module, "_enqueue_ci_source_analysis", _enqueue_boom),
                pytest.raises(RuntimeError, match="enqueue failed"),
            ):
                test_client.post(
                    "/results/job-claim/analyze",
                    json={"ai_provider": "claude", "ai_model": "test-model"},
                )

            stored = await storage.get_result("job-claim")

        assert stored["status"] == "completed"
        assert stored["analysis_started_at"] == ingest_start
        assert stored["completed_at"] == ingest_end


# --- the enriched_xml omission audit (#456) ---------------------------------


async def test_the_enriched_xml_omission_sink_is_registered(temp_db_path: Path) -> None:
    """Import wires the sink, and one omission writes exactly one audit row.

    Without this the guard would drop documents silently: the registration is the
    only thing standing between ``storage``'s verdict and the audit trail.
    """
    from rootcoz import main

    assert storage._enriched_xml_omission_sink is main._audit_enriched_xml_omission

    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        await storage._audit_enriched_xml_omission(
            "job-omitted", {"characters": 4_000_000, "limit": 1_048_576}
        )
        events = (
            await storage.list_audit_events(action="result.enriched_xml_omitted")
        )["events"]

    assert len(events) == 1
    event = events[0]
    assert event["actor"] == "rootcoz"
    assert event["actor_role"] == "system"
    assert event["target_type"] == "job"
    assert event["target_id"] == "job-omitted"
    assert event["details"] == {"characters": 4_000_000, "limit": 1_048_576}


# --- Issue #501: tracker duplicate search recorded on the result -----------


def _deployment_settings(**env: Any) -> Settings:
    """Build deployment Settings from an explicit env (no ambient config)."""
    jira_auth_mode = env.pop("jira_auth_mode", None)
    base = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "testuser",
        "JENKINS_PASSWORD": FAKE_JENKINS_PASSWORD,
    }
    with patch.dict(os.environ, {**base, **env}, clear=True):
        return Settings(_env_file=None, jira_auth_mode=jira_auth_mode)


def _product_bug_failure(keywords: list[str] | None = None) -> FailureAnalysis:
    """A PRODUCT BUG failure carrying the AI search keywords."""
    from rootcoz.models import ProductBugReport

    return FailureAnalysis(
        test_name="test_login",
        error="HTTP 500",
        analysis=AnalysisDetail(
            classification="PRODUCT BUG",
            details="Login service returns 500",
            product_bug_report=ProductBugReport(
                title="Login fails",
                description="The login endpoint returns 500",
                jira_search_keywords=["login 500"] if keywords is None else keywords,
            ),
        ),
    )


async def _run_issue501_pipeline(
    *,
    job_id: str,
    temp_db_path: Path,
    tmp_path: Path,
    analyses: list[FailureAnalysis] | None = None,
    children: list[Any] | None = None,
    body: Any = None,
    merged: Settings | None = None,
    deployment: Settings | None = None,
) -> dict[str, Any]:
    """Run ``_process_ci_source_analysis`` end to end with the minimal stack."""
    from rootcoz.main import _process_ci_source_analysis
    from rootcoz.models import (
        BaseTestEntry,
        ChildJobAnalysis,
        FailedTest,
        UnifiedAnalyzeRequest,
    )
    from rootcoz.sources.base import CISourceResult, WorkspaceSetupResult

    children = children or []
    if body is None:
        body = UnifiedAnalyzeRequest(
            type="raw", failures=[FailedTest(test_name="test", error_message="err")]
        )
    source_result = CISourceResult(
        failures=[] if children else body.failures,
        passed_tests=[BaseTestEntry(test_name="passed", status="passed")],
        child_job_infos=[
            (child.job_name, child.build_number)
            for child in children
            if isinstance(child, ChildJobAnalysis)
        ],
    )
    with (
        patch.object(storage, "DB_PATH", temp_db_path),
        patch("rootcoz.main.get_settings", return_value=deployment or Settings()),
        patch("rootcoz.main.create_source_from_request") as source,
        patch(
            "rootcoz.main.setup_analysis_workspace",
            new_callable=AsyncMock,
            return_value=(WorkspaceSetupResult(tmp_path), ""),
        ),
        patch(
            "rootcoz.main._preflight_sidecar_check",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "rootcoz.main._validate_catalog_pair",
            new_callable=AsyncMock,
            return_value=("claude", "model"),
        ),
        patch(
            "rootcoz.main._create_ai_auth_header",
            new_callable=AsyncMock,
            return_value="",
        ),
        patch(
            "rootcoz.main.run_orchestrated_analysis",
            new_callable=AsyncMock,
            return_value=(analyses or [], []),
        ),
        patch(
            "rootcoz.main.clone_additional_repos",
            new_callable=AsyncMock,
            return_value=({}, None),
        ),
        patch("rootcoz.main.populate_failure_history", new_callable=AsyncMock),
        patch("rootcoz.main._auto_review_matching_failures", new_callable=AsyncMock),
        patch("rootcoz.main._auto_assign_metadata", new_callable=AsyncMock),
        patch(
            "rootcoz.main.storage.make_classifications_visible", new_callable=AsyncMock
        ),
    ):
        source.return_value.raw_xml = None
        source.return_value.requires_pre_fetch.return_value = False
        source.return_value.prepare_workspace = AsyncMock(return_value=[])
        source.return_value.fetch = AsyncMock(return_value=source_result)
        source.return_value.analyze_children = AsyncMock(return_value=(children, []))
        source.return_value.persist_fetch_metadata = AsyncMock()
        await storage.init_db()
        await storage.save_result(job_id, status="pending", result={})
        await _process_ci_source_analysis(
            job_id=job_id,
            body=body,
            merged=merged or Settings(),
            display_name="test",
            ai_provider="claude",
            ai_model="model",
            peer_ai_configs=None,
            tests_repo_url=str((merged or Settings()).tests_repo_url or ""),
            tests_repo_ref="",
            resolved_tests_repo_token="",
            additional_repos_list=[],
            base_url="",
        )
        row = await storage.get_result(job_id)
    return row["result"]


@pytest.mark.asyncio
async def test_tracker_search_stamped_on_result(
    temp_db_path: Path, tmp_path: Path
) -> None:
    """Both trackers record why nothing was searched — never silence (D6, T15)."""
    result = await _run_issue501_pipeline(
        job_id="tracker-search-none",
        temp_db_path=temp_db_path,
        tmp_path=tmp_path,
        analyses=[_product_bug_failure()],
        deployment=_deployment_settings(),
    )

    tracker = result["tracker_search"]
    assert tracker["jira"]["searched"] is False
    assert tracker["jira"]["reason"]
    assert tracker["github"]["searched"] is False
    assert tracker["github"]["reason"]


@pytest.mark.asyncio
async def test_request_disabled_jira_records_its_own_reason(
    temp_db_path: Path, tmp_path: Path
) -> None:
    """A per-request refusal is distinguishable from an unconfigured deployment (T11b)."""
    from rootcoz.models import FailedTest, UnifiedAnalyzeRequest

    body = UnifiedAnalyzeRequest(
        type="raw",
        failures=[FailedTest(test_name="test", error_message="err")],
        enable_jira=False,
    )
    deployment = _deployment_settings(
        jira_auth_mode="pat",
        JIRA_URL="https://jira.example.com",
        JIRA_PAT="pat-token",  # pragma: allowlist secret
        JIRA_PROJECT_KEY="PROJ",
    )
    result = await _run_issue501_pipeline(
        job_id="tracker-jira-request-disabled",
        temp_db_path=temp_db_path,
        tmp_path=tmp_path,
        analyses=[_product_bug_failure()],
        body=body,
        merged=_deployment_settings(
            jira_auth_mode="pat",
            JIRA_URL="https://jira.example.com",
            JIRA_PAT="pat-token",  # pragma: allowlist secret
            JIRA_PROJECT_KEY="PROJ",
        ),
        deployment=deployment,
    )

    jira_record = result["tracker_search"]["jira"]
    assert jira_record["searched"] is False
    assert "enable_jira" in jira_record["reason"]


@pytest.mark.asyncio
async def test_request_jira_project_key_still_searches(
    temp_db_path: Path, tmp_path: Path
) -> None:
    """A request-supplied project key keeps the search alive (T11c)."""
    from rootcoz.models import FailedTest, UnifiedAnalyzeRequest

    body = UnifiedAnalyzeRequest(
        type="raw",
        failures=[FailedTest(test_name="test", error_message="err")],
        jira_project_key="REQ",
    )
    merged = _deployment_settings(
        jira_auth_mode="pat",
        JIRA_URL="https://jira.example.com",
        JIRA_PAT="pat-token",  # pragma: allowlist secret
        JIRA_PROJECT_KEY="REQ",
    )
    deployment = _deployment_settings(
        jira_auth_mode="pat",
        JIRA_URL="https://jira.example.com",
        JIRA_PAT="pat-token",  # pragma: allowlist secret
    )
    with patch("rootcoz.jira.JiraClient") as client_cls:
        client = AsyncMock()
        client.search = AsyncMock(return_value=[])
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client_cls.return_value = client
        result = await _run_issue501_pipeline(
            job_id="tracker-jira-request-key",
            temp_db_path=temp_db_path,
            tmp_path=tmp_path,
            analyses=[_product_bug_failure()],
            body=body,
            merged=merged,
            deployment=deployment,
        )

    jira_record = result["tracker_search"]["jira"]
    assert jira_record["searched"] is True
    assert jira_record["scope"] == ["REQ"]


@pytest.mark.asyncio
async def test_github_duplicate_search_runs_without_a_user(
    temp_db_path: Path, tmp_path: Path
) -> None:
    """No user, no session, no body credential — the deployment token still searches (T16)."""
    token = "deployment-token"  # pragma: allowlist secret
    candidates = [
        {
            "key": "42",
            "title": "Login 500",
            "summary": "Login 500",
            "description": "same bug",
            "status": "open",
            "url": "https://github.com/org/product/issues/42",
            "number": 42,
        }
    ]
    with (
        patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=candidates,
        ) as search_mock,
        patch(
            "rootcoz.github_issues.filter_issue_matches_with_ai",
            new_callable=AsyncMock,
            return_value=[{"key": "org/product#42", "relevant": True, "score": 0.9}],
        ),
    ):
        result = await _run_issue501_pipeline(
            job_id="dup-no-user",
            temp_db_path=temp_db_path,
            tmp_path=tmp_path,
            analyses=[_product_bug_failure()],
            merged=_deployment_settings(
                TESTS_REPO_URL="https://github.com/org/product",
                GITHUB_TOKEN=token,
            ),
            deployment=_deployment_settings(
                TESTS_REPO_URL="https://github.com/org/product",
                GITHUB_TOKEN=token,
            ),
        )

    assert result["tracker_search"]["github"]["searched"] is True
    assert search_mock.call_args.args[2] == token
    report = result["failures"][0]["analysis"]["product_bug_report"]
    assert report["github_matches"][0]["number"] == 42


@pytest.mark.asyncio
async def test_github_duplicate_search_uses_the_deployment_token_on_replay(
    temp_db_path: Path, tmp_path: Path
) -> None:
    """A replayed blank body token must not read as "no credential" (T16b)."""
    from rootcoz.models import FailedTest, UnifiedAnalyzeRequest

    token = "deployment-token"  # pragma: allowlist secret
    body = UnifiedAnalyzeRequest(
        type="raw",
        failures=[FailedTest(test_name="test", error_message="err")],
        github_token="",
    )
    with (
        patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=[],
        ) as search_mock,
        patch(
            "rootcoz.github_issues.filter_issue_matches_with_ai",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        result = await _run_issue501_pipeline(
            job_id="dup-replay",
            temp_db_path=temp_db_path,
            tmp_path=tmp_path,
            analyses=[_product_bug_failure()],
            body=body,
            merged=_deployment_settings(
                TESTS_REPO_URL="https://github.com/org/product",
                GITHUB_TOKEN="",
            ),
            deployment=_deployment_settings(
                TESTS_REPO_URL="https://github.com/org/product",
                GITHUB_TOKEN=token,
            ),
        )

    assert result["tracker_search"]["github"]["searched"] is True
    assert search_mock.call_args.args[2] == token


@pytest.mark.asyncio
async def test_user_supplied_github_token_is_not_used_for_the_duplicate_search(
    temp_db_path: Path, tmp_path: Path
) -> None:
    """A body token belongs to the clone, never to this server-side search (T16c)."""
    from rootcoz.models import FailedTest, UnifiedAnalyzeRequest

    deployment_token = "deployment-token"  # pragma: allowlist secret
    user_token = "user-supplied-token"  # pragma: allowlist secret
    body = UnifiedAnalyzeRequest(
        type="raw",
        failures=[FailedTest(test_name="test", error_message="err")],
        github_token=user_token,
    )
    with (
        patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=[],
        ) as search_mock,
        patch(
            "rootcoz.github_issues.filter_issue_matches_with_ai",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        await _run_issue501_pipeline(
            job_id="dup-user-token",
            temp_db_path=temp_db_path,
            tmp_path=tmp_path,
            analyses=[_product_bug_failure()],
            body=body,
            merged=_deployment_settings(
                TESTS_REPO_URL="https://github.com/org/product",
                GITHUB_TOKEN=user_token,
            ),
            deployment=_deployment_settings(
                TESTS_REPO_URL="https://github.com/org/product",
                GITHUB_TOKEN=deployment_token,
            ),
        )

    assert search_mock.call_args.args[2] == deployment_token


@pytest.mark.asyncio
async def test_tracker_search_and_github_matches_reach_nested_child_failures(
    temp_db_path: Path, tmp_path: Path
) -> None:
    """The child-jobs branch stamps both keys and fills nested failures (T17)."""
    from rootcoz.models import ChildJobAnalysis

    token = "deployment-token"  # pragma: allowlist secret
    child = ChildJobAnalysis(
        job_name="leaf",
        build_number=7,
        failures=[_product_bug_failure()],
    )
    candidates = [
        {
            "key": "42",
            "title": "Login 500",
            "summary": "Login 500",
            "description": "same bug",
            "status": "open",
            "url": "https://github.com/org/product/issues/42",
            "number": 42,
        }
    ]
    with (
        patch(
            "rootcoz.github_issues.search_github_issues",
            new_callable=AsyncMock,
            return_value=candidates,
        ),
        patch(
            "rootcoz.github_issues.filter_issue_matches_with_ai",
            new_callable=AsyncMock,
            return_value=[{"key": "org/product#42", "relevant": True, "score": 0.9}],
        ),
    ):
        result = await _run_issue501_pipeline(
            job_id="dup-child",
            temp_db_path=temp_db_path,
            tmp_path=tmp_path,
            analyses=[],
            children=[child],
            merged=_deployment_settings(
                TESTS_REPO_URL="https://github.com/org/product",
                GITHUB_TOKEN=token,
            ),
            deployment=_deployment_settings(
                TESTS_REPO_URL="https://github.com/org/product",
                GITHUB_TOKEN=token,
            ),
        )

    assert set(result["tracker_search"]) == {"jira", "github"}
    assert result["tracker_search"]["github"]["searched"] is True
    nested = result["child_job_analyses"][0]["failures"][0]["analysis"][
        "product_bug_report"
    ]
    assert nested["github_matches"][0]["number"] == 42


# ---------------------------------------------------------------------------
# #562 — request-boundary URL validation (Rule 1) and stored-value degradation
# ---------------------------------------------------------------------------


def _raw_body(**extra: Any) -> dict[str, Any]:
    """A minimal valid type=file payload, so only the field under test fails."""
    return {
        "type": "file",
        "raw_xml": "<testsuite/>",
        "job_name": "j",
        "ai_provider": "claude",
        "ai_model": "test-model",
        **extra,
    }


_MALFORMED_BY_FIELD = {
    "tests_repo_url": "https://[bad/repo",
    "jenkins_url": "https://jenkins.example.com:badport",
    "jira_site_url": "https://site.atlassian.net\x00",
    "prow_url": "https://prow.example.com:badport",
    "additional_repos": [{"name": "extra", "url": "https://[bad/repo"}],
}


class TestRequestBoundaryUrlValidation:
    @pytest.mark.parametrize("field", list(_MALFORMED_BY_FIELD))
    def test_analyze_answers_422_naming_the_field(
        self, test_client, field: str
    ) -> None:
        before = len(test_client.get("/results").json())
        response = test_client.post(
            "/analyze", json=_raw_body(**{field: _MALFORMED_BY_FIELD[field]})
        )
        assert response.status_code == 422, response.text
        assert field in response.text
        assert "Traceback" not in response.text
        assert "src/rootcoz" not in response.text
        assert "Invalid IPv6 URL" not in response.text
        after = len(test_client.get("/results").json())
        assert after == before, "a rejected payload created a job row"

    @pytest.mark.parametrize("field", list(_MALFORMED_BY_FIELD))
    def test_submit_answers_422_naming_the_field(self, test_client, field: str) -> None:
        response = test_client.post(
            "/submit", json=_raw_body(**{field: _MALFORMED_BY_FIELD[field]})
        )
        assert response.status_code == 422, response.text
        assert field in response.text

    @pytest.mark.parametrize("path", ["/analyze", "/submit"])
    def test_tests_repo_ref_with_a_space_is_refused_with_no_job_row(
        self, test_client, path: str
    ) -> None:
        """Only ``validate_tests_repo_url`` refuses this value: it parses fine.

        Rule 1 of #562: the ref reaches ``git clone --branch``, so the request
        boundary is the only thing standing between it and git.
        """
        before = len(test_client.get("/results").json())
        # A ref with a space parses fine; only the boundary check refuses it.
        value = (
            "https://user:pw@github.com/org/repo:bad ref"  # pragma: allowlist secret
        )
        response = test_client.post(path, json=_raw_body(tests_repo_url=value))
        assert response.status_code == 422, response.text
        assert "tests_repo_url" in response.text
        assert "pw" not in response.text, "the rejected value echoed its userinfo"
        assert len(test_client.get("/results").json()) == before, (
            "a rejected tests_repo_url created a job row"
        )

    @pytest.mark.parametrize(
        "field", ["tests_repo_url", "jenkins_url", "jira_site_url", "additional_repos"]
    )
    def test_re_analyze_and_analyze_in_place_answer_422(
        self, test_client, field: str
    ) -> None:
        for path in ("/re-analyze/job-562", "/results/job-562/analyze"):
            response = test_client.post(path, json={field: _MALFORMED_BY_FIELD[field]})
            assert response.status_code == 422, (path, response.text)
            assert field in response.text, (path, response.text)

    @pytest.mark.asyncio
    async def test_failure_re_analyze_answers_422_and_audits(self, test_client) -> None:
        from rootcoz import storage

        fa = FailureAnalysis(
            test_name="tests.Test562.test_one",
            error="ValueError",
            analysis=AnalysisDetail(classification="CODE ISSUE"),
        )
        await storage.save_result(
            "job-562-f",
            "",
            "completed",
            {
                "summary": "1 failure",
                "failures": [fa.model_dump(mode="json")],
                "request_params": encrypt_sensitive_fields(
                    {"ai_provider": "claude", "ai_model": "opus"}
                ),
            },
        )
        for field in ("tests_repo_url", "additional_repos"):
            response = test_client.post(
                f"/api/failures/{fa.id}/re-analyze",
                json={field: _MALFORMED_BY_FIELD[field]},
            )
            assert response.status_code == 422, response.text
            assert field in response.text
        audits = await storage.list_audit_events(action="analysis.rerun", limit=10)
        assert any(
            row.get("outcome") == "failure"
            and row.get("details", {}).get("reason") == "invalid_payload"
            for row in audits["events"]
        )
        stored = await storage.get_result("job-562-f")
        assert "reanalysis_status" not in (stored["result"]["failures"][0])


class TestStoredUrlDegradation:
    def test_default_server_settings_and_analyze_survive_a_malformed_setting(
        self, mock_settings, temp_db_path: Path
    ) -> None:
        """Rule 2: a stored malformed setting degrades, it does not 500 anything."""
        from starlette.testclient import TestClient

        from rootcoz.main import app

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            TestClient(app, headers=_ADMIN_AUTH_HEADERS) as client,
        ):
            saved = client.put(
                "/api/admin/settings",
                json={
                    "tests_repo_url": "https://user:pass@[broken"  # pragma: allowlist secret
                },
            )
            assert saved.status_code in (200, 400), saved.text
            defaults = client.get("/api/default-server-settings")
            assert defaults.status_code == 200
            assert defaults.json()["tests_repo_url"] == ""
            response = client.post("/analyze", json=_raw_body())
            assert response.status_code == 202, response.text

    @pytest.mark.asyncio
    async def test_re_analyze_replays_a_malformed_stored_url(self, test_client) -> None:
        await storage.save_result(
            "job-562-replay",
            "",
            "completed",
            {
                "summary": "",
                "failures": [],
                "request_params": encrypt_sensitive_fields(
                    {
                        "analysis_type": "file",
                        "job_name": "j",
                        "build_number": 1,
                        "raw_xml": "<testsuite/>",
                        "ai_provider": "claude",
                        "ai_model": "test-model",
                        "tests_repo_url": "https://[bad/x",
                    }
                ),
            },
        )
        response = test_client.post("/re-analyze/job-562-replay", json={})
        assert response.status_code == 202, response.text

    def test_tests_repo_token_is_not_borrowed_when_both_urls_are_empty(
        self, mock_settings
    ) -> None:
        from rootcoz.config import get_settings
        from rootcoz.main import _resolve_analyzed_repo

        settings = get_settings().model_copy(
            update={
                "tests_repo_url": "https://[bad/x",
                "tests_repo_token": SecretStr("server-token"),
            }
        )
        url, _ref, token = _resolve_analyzed_repo(settings, {})
        assert url == ""
        assert token == ""

    @pytest.mark.asyncio
    async def test_failure_reanalyze_background_settings_step_survives_bad_db_value(
        self, test_client, mock_settings, caplog
    ) -> None:
        """The stored DB setting is guarded where all three callers inherit it.

        This is the settings step ``_reanalyze_failure_background`` runs with no
        cloned repo, i.e. the path that used to raise ``ValueError`` out of the
        background task after the route had answered 202.
        """
        from rootcoz.config import get_settings
        from rootcoz.main import resolve_repo_analysis_settings
        from rootcoz.models import BaseAnalysisRequest

        shim = BaseAnalysisRequest.model_validate(
            {"tests_repo_url": "https://[bad/x"}, context={"stored_replay": True}
        )
        loggers = ["rootcoz.rootcoz_repo_settings", "rootcoz.models"]
        # A structurally malformed stored setting: the parse refuses it.
        settings = get_settings().model_copy(update={"additional_repos": "bad"})
        with capture_main_logs(caplog, logging.WARNING, loggers):
            effective = await resolve_repo_analysis_settings(
                "job-562-bg", None, shim, settings
            )
        assert effective.additional_repos == []
        assert "Ignoring malformed stored additional_repos setting" in caplog.text

        # A stored entry whose URL ``AdditionalRepo`` refuses: skipped, masked.
        caplog.clear()
        settings = get_settings().model_copy(
            update={
                "additional_repos": (
                    "extra:ftp://user:secret@host/repo"  # pragma: allowlist secret
                )
            }
        )
        with capture_main_logs(caplog, logging.WARNING, loggers):
            effective = await resolve_repo_analysis_settings(
                "job-562-bg", None, shim, settings
            )
        assert effective.additional_repos == []
        assert "Ignoring malformed stored additional repo extra" in caplog.text
        assert "secret" not in caplog.text
        assert not [
            record for record in caplog.records if record.levelno >= logging.ERROR
        ]


class TestCoerceStoredAdditionalRepos:
    def test_labels_are_path_safe_and_printable(self) -> None:
        from rootcoz.models import coerce_stored_additional_repos

        failed: list[str] = []
        repos = coerce_stored_additional_repos(
            [
                {"name": "../outside", "url": "https://[bad/y"},
                {"name": "/etc/hosts", "url": "https://[bad/z"},
                {"name": "", "url": "https://[bad/w"},
                {"name": "tests\u200b-repo", "url": "https://[bad/v"},
                {"name": "build-artifacts", "url": "https://[bad/u"},
                {"name": "ok", "url": "https://github.com/org/repo"},
                {"name": "ok", "url": "https://github.com/org/second"},
            ],
            failed=failed,
        )
        assert [repo.name for repo in repos] == ["ok"]
        assert failed == [
            "additional-repo-1",
            "additional-repo-2",
            "additional-repo-3",
            "additional-repo-4",
            "build-artifacts",
            "ok",
        ]
        for label in failed:
            assert "/" not in label
            assert ".." not in label
            assert label.isprintable()

    def test_valid_entries_are_kept_verbatim(self) -> None:
        from rootcoz.models import coerce_stored_additional_repos

        repos = coerce_stored_additional_repos(
            [
                {
                    "name": "keep",
                    "url": "https://github.com/org/repo",
                    "ref": "main",
                    "token": "tok",  # pragma: allowlist secret
                }
            ]
        )
        assert [(r.name, r.ref, r.token) for r in repos] == [("keep", "main", "tok")]


class TestUserLifecycleAndAdminSseRevocation:
    """Regression tests for #603 (delete cleanup), #619 (disabled admin), #605 (SSE revocation)."""

    @staticmethod
    def _make_sse_request(
        *,
        username: str,
        is_admin: bool = True,
        session_token: str = "",
        bearer_token: str = "",
    ) -> Any:
        cookies = {"rootcoz_session": session_token} if session_token else {}
        headers = {"authorization": f"Bearer {bearer_token}"} if bearer_token else {}
        state = principal_state(
            username=username,
            is_admin=is_admin,
            role="admin" if is_admin else "reviewer",
            auth_session_token=session_token,
        )
        return SimpleNamespace(
            state=state,
            cookies=cookies,
            headers=headers,
            client=None,
            is_disconnected=AsyncMock(return_value=False),
        )

    async def test_delete_user_endpoint_cleans_admin_artifacts_and_prevents_reuse_leakage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DELETE /api/admin/users/{username} purges admin artifacts with owner scope id (#603)."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "delete_artifacts.db")
        monkeypatch.setattr(
            main_module, "_ADMIN_ARTIFACTS_BASE", tmp_path / "artifacts"
        )
        monkeypatch.setattr(main_module, "record_audit", AsyncMock())
        monkeypatch.setattr(main_module, "_cleanup_revoked_ai_sessions", AsyncMock())
        await storage.init_db()

        await storage.create_admin_user("alice")
        user_row = await storage.get_user_by_username("alice")
        assert user_row is not None
        owner_id = int(user_row["id"])

        artifact_dir = main_module._get_admin_artifacts_dir("alice", owner_id=owner_id)
        artifact_dir.mkdir(parents=True, exist_ok=True)
        artifact_file = artifact_dir / "report.html"
        artifact_file.write_text("<h1>secret</h1>", encoding="utf-8")
        await storage.add_chat_message(
            "job-1", "user", "ALICE_PRIVATE", username="alice"
        )
        await storage.create_filter_preset(
            "alice", "dashboard", "user", "AlicePreset", {"q": "1"}
        )
        await storage.create_filter_preset(
            "alice", "dashboard", "server", "SharedPreset", {"q": "2"}
        )

        # A separate user named `user-<owner_id>` cannot collide with alice's
        # `.by-id/<owner_id>` directory when deleted.
        colliding_name = f"user-{owner_id}"
        await storage.create_user(colliding_name, role="reviewer")
        request = SimpleNamespace(
            state=principal_state(username="admin", role="admin", is_admin=True)
        )
        await main_module.delete_user_endpoint(request, colliding_name)
        assert artifact_file.exists()

        cleanup_scopes: list[str] = []
        orig_cleanup = main_module.cleanup_off_loop

        async def _spy_cleanup(what: str, *steps: Any, **kwargs: Any) -> Any:
            cleanup_scopes.append(what)
            return await orig_cleanup(what, *steps, **kwargs)

        monkeypatch.setattr(main_module, "cleanup_off_loop", _spy_cleanup)

        # A failed delete must not destroy the user's artifacts prematurely.
        orig_delete_user = storage.delete_user
        monkeypatch.setattr(
            storage,
            "delete_user",
            AsyncMock(side_effect=ValueError("cannot delete")),
        )
        with pytest.raises(HTTPException) as failed_del:
            await main_module.delete_user_endpoint(request, "alice")
        assert failed_del.value.status_code == 400
        assert artifact_file.exists()
        monkeypatch.setattr(storage, "delete_user", orig_delete_user)

        result = await main_module.delete_user_endpoint(request, "alice")
        assert result["deleted"] == "alice"
        assert not artifact_dir.exists()
        assert f"owner:{owner_id}" in cleanup_scopes

        # Re-creating alice (even as admin) gets a new owner_id and cannot reach
        # any surviving old artifact or collide with the prior owner's path.
        await storage.create_admin_user("alice")
        new_alice = await storage.get_user_by_username("alice")
        assert new_alice is not None
        new_owner_id = int(new_alice["id"])
        assert new_owner_id != owner_id

        # Simulate a surviving file in the old owner_id directory: new alice
        # must get 404 when trying to download it.
        surviving_id = "11111111-1111-4111-8111-111111111111"
        artifact_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / f"{surviving_id}.html").write_text(
            "<h1>old-secret</h1>", encoding="utf-8"
        )
        alice_req = SimpleNamespace(
            state=principal_state(username="alice", role="admin", is_admin=True)
        )
        with pytest.raises(HTTPException) as exc_info:
            await main_module.get_admin_chat_artifact(surviving_id, alice_req)
        assert exc_info.value.status_code == 404

        # New alice's saved artifact lands under user-<new_owner_id>, isolated
        # from any delayed cleanup of the old owner_id.
        saved = await main_module.save_admin_chat_artifact(
            main_module.SaveArtifactRequest(
                html_content="<h1>new-alice</h1>", filename="fresh.html"
            ),
            alice_req,
        )
        main_module._cleanup_admin_artifacts("alice", owner_id=owner_id)
        resp = await main_module.get_admin_chat_artifact(
            saved["artifact_id"], alice_req
        )
        assert resp.body == (
            main_module._ADMIN_ARTIFACT_CSP_META_TAG + "<h1>new-alice</h1>"
        ).encode("utf-8")

        assert await storage.get_chat_messages("job-1", username="alice") == []
        presets = await storage.list_filter_presets("alice", "dashboard")
        assert [(p["scope"], p["name"]) for p in presets] == [
            ("server", "SharedPreset")
        ]

    async def test_ai_admin_role_current_rejects_disabled_and_deleted_db_admin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_ai_admin_role_current returns False for disabled/deleted DB admins, True for bootstrap (#619)."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "admin_role.db")
        await storage.init_db()
        await storage.create_admin_user("boss")
        await storage.create_admin_user("backup-admin")

        assert await main_module._ai_admin_role_current("boss") is True
        assert await main_module._ai_admin_role_current("admin") is True

        res = await storage.set_user_disabled("boss", True)
        assert res is not None and res["refused"] is None
        assert await main_module._ai_admin_role_current("boss") is False
        assert await main_module._create_ai_auth_header("boss", is_admin=True) == ""

        # _PendingFeed also unregisters a disabled admin immediately.
        ev = asyncio.Event()
        main_module._pending_count_listeners.add(ev)
        feed = main_module._PendingFeed(ev, "boss", "navbar:pending-count")
        try:
            assert await feed.step() == "event: navbar:pending-count\ndata: 0\n\n"
            assert ev not in main_module._pending_count_listeners
            assert feed.event is None
        finally:
            main_module._pending_count_listeners.discard(ev)

        await storage.set_user_disabled("boss", False)
        assert await main_module._ai_admin_role_current("boss") is True

        await storage.delete_user("boss")
        assert await main_module._ai_admin_role_current("boss") is False
        assert await main_module._ai_admin_role_current("admin") is True

    async def test_stream_audit_events_closes_after_disable_without_emitting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """/api/admin/audit/stream stops without emitting post-disable events (#605)."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "sse_audit.db")
        await storage.init_db()
        await storage.create_admin_user("admin2")
        await storage.create_admin_user("backup-admin")
        token = await storage.create_session("admin2", is_admin=True, role="admin")
        request = self._make_sse_request(username="admin2", session_token=token)

        response = await main_module.stream_audit_events(request)
        body = response.body_iterator
        try:
            assert await asyncio.wait_for(anext(body), timeout=1) == ": connected\n\n"
            pending = asyncio.create_task(anext(body))
            await asyncio.sleep(0)

            res = await storage.set_user_disabled("admin2", True)
            assert res is not None and res["refused"] is None
            main_module.notify_audit_event(
                {"action": "secret.after_disable", "actor": "admin"}
            )
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, timeout=1)
        finally:
            await body.aclose()

    async def test_stream_logs_closes_after_demotion_without_emitting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """/api/admin/logs/stream stops without emitting post-demotion log lines (#605)."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "sse_logs.db")
        monkeypatch.setattr(main_module, "_LOG_FILE", "")
        monkeypatch.setattr(main_module, "record_audit", AsyncMock())
        await storage.init_db()
        await storage.create_admin_user("admin3")
        token = await storage.create_session("admin3", is_admin=True, role="admin")
        request = self._make_sse_request(username="admin3", session_token=token)

        response = await main_module.stream_logs(request, lines=10, level="")
        body = response.body_iterator
        try:
            assert await asyncio.wait_for(anext(body), timeout=1) == ": connected\n\n"
            pending = asyncio.create_task(anext(body))
            await asyncio.sleep(0)

            await storage.change_user_role("admin3", "reviewer")
            main_module._log_broadcast.publish(
                "INFO sensitive-internal-log-after-demotion"
            )
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, timeout=1)
        finally:
            await body.aclose()

    async def test_settings_and_token_usage_streams_close_on_delete_and_key_rotation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """settings/stream and token-usage/stream close on delete and API key rotation (#605)."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "sse_settings.db")
        await storage.init_db()
        _, raw_key = await storage.create_admin_user("admin4")
        _, raw_key_rot = await storage.create_admin_user("admin5")

        # 1. settings_stream terminated when admin4 is deleted
        req_settings = self._make_sse_request(username="admin4", bearer_token=raw_key)
        resp_settings = await main_module.settings_stream(req_settings)
        body_settings = resp_settings.body_iterator
        pending = asyncio.create_task(anext(body_settings))
        try:
            await asyncio.sleep(0)
            await storage.delete_user("admin4")
            main_module._broadcast_settings_change()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, timeout=1)
        finally:
            if not pending.done():
                pending.cancel()
                with suppress(BaseException):
                    await pending
            await body_settings.aclose()

        # 2. stream_token_usage terminated when admin5 rotates API key
        req_usage = self._make_sse_request(username="admin5", bearer_token=raw_key_rot)
        resp_usage = await main_module.stream_token_usage(req_usage)
        body_usage = resp_usage.body_iterator
        pending = asyncio.create_task(anext(body_usage))
        try:
            await asyncio.sleep(0)
            await storage.rotate_own_key("admin5")
            main_module.notify_token_usage_changed()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, timeout=1)
        finally:
            if not pending.done():
                pending.cancel()
                with suppress(BaseException):
                    await pending
            await body_usage.aclose()

    async def test_admin_chat_and_multiplexed_admin_streams_close_on_revocation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """/api/admin/chat/stream and /api/stream admin topics close on disable/keepalive (#605)."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "sse_mux.db")
        await storage.init_db()
        await storage.create_admin_user("admin6")
        await storage.create_admin_user("backup-admin")
        tok = await storage.create_session("admin6", is_admin=True, role="admin")

        # 1. admin_chat_stream closes before emitting post-disable delta
        req_chat = self._make_sse_request(username="admin6", session_token=tok)
        resp_chat = await main_module.admin_chat_stream(req_chat)
        body_chat = resp_chat.body_iterator
        try:
            assert (
                await asyncio.wait_for(anext(body_chat), timeout=1) == ": connected\n\n"
            )
            pending = asyncio.create_task(anext(body_chat))
            await asyncio.sleep(0)
            res = await storage.set_user_disabled("admin6", True)
            assert res is not None and res["refused"] is None
            main_module.publish_chat_delta(
                main_module._chat_channel_key(main_module.ADMIN_CHAT_JOB_ID, "admin6"),
                {"id": 99, "delta": "SECRET_AFTER_DISABLE"},
            )
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, timeout=1)
        finally:
            await body_chat.aclose()

        # 2. stream_multiplexed with admin topics closes without emitting post-disable event
        await storage.set_user_disabled("admin6", False)
        tok2 = await storage.create_session("admin6", is_admin=True, role="admin")
        req_mux = self._make_sse_request(username="admin6", session_token=tok2)
        resp_mux = await main_module.stream_multiplexed(
            req_mux, topics="settings,token-usage"
        )
        body_mux = resp_mux.body_iterator
        pending = asyncio.create_task(anext(body_mux))
        try:
            await asyncio.sleep(0)
            res = await storage.set_user_disabled("admin6", True)
            assert res is not None and res["refused"] is None
            main_module._broadcast_settings_change()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, timeout=1)
        finally:
            if not pending.done():
                pending.cancel()
                with suppress(BaseException):
                    await pending
            await body_mux.aclose()

        # 3. Quiet stream closes on heartbeat tick after disable (no keepalive leaked)
        await storage.set_user_disabled("admin6", False)
        tok3 = await storage.create_session("admin6", is_admin=True, role="admin")
        req_quiet = self._make_sse_request(username="admin6", session_token=tok3)
        with monkeypatch.context() as mp:
            mp.setattr(main_module, "_SSE_KEEPALIVE_SECONDS", 0.05)
            resp_quiet = await main_module.settings_stream(req_quiet)
            body_quiet = resp_quiet.body_iterator
            pending = asyncio.create_task(anext(body_quiet))
            try:
                await asyncio.sleep(0)
                res = await storage.set_user_disabled("admin6", True)
                assert res is not None and res["refused"] is None
                # Under heavy parallel test load a pre-disable keepalive tick can
                # finish while set_user_disabled is awaiting SQLite; at most that
                # one pre-disable keepalive may arrive before the stream closes.
                try:
                    first_chunk = await asyncio.wait_for(pending, timeout=1)
                except StopAsyncIteration:
                    pass
                else:
                    assert first_chunk == ": keepalive\n\n"
                    with pytest.raises(StopAsyncIteration):
                        await asyncio.wait_for(anext(body_quiet), timeout=1)
            finally:
                if not pending.done():
                    pending.cancel()
                    with suppress(BaseException):
                        await pending
                await body_quiet.aclose()

        # 4. Bootstrap admin stays valid and continues receiving events
        monkeypatch.setenv("ADMIN_KEY", "bootstrap-sse-test-key")
        from rootcoz.config import clear_settings_cache

        clear_settings_cache()
        try:
            req_boot = self._make_sse_request(
                username="admin", bearer_token="bootstrap-sse-test-key"
            )
            resp_boot = await main_module.settings_stream(req_boot)
            body_boot = resp_boot.body_iterator
            pending = asyncio.create_task(anext(body_boot))
            try:
                await asyncio.sleep(0)
                main_module._broadcast_settings_change()
                chunk = await asyncio.wait_for(pending, timeout=1)
                assert chunk == "event: settings-changed\ndata: refresh\n\n"
            finally:
                if not pending.done():
                    pending.cancel()
                    with suppress(BaseException):
                        await pending
                await body_boot.aclose()
        finally:
            clear_settings_cache()

    async def test_bearer_admin_with_starlette_state_ignores_stale_session_cookie(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Starlette State stores attributes in _state; Bearer admin must not fail against stale cookie."""
        from starlette.datastructures import State

        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "starlette_state.db")
        await storage.init_db()
        _, raw_key = await storage.create_admin_user("bearer-adm")

        from rootcoz.auth import principal as auth_principal

        state = State()
        req = SimpleNamespace(
            state=state,
            cookies={"rootcoz_session": "expired-or-non-admin-cookie"},
            headers={"authorization": f"Bearer {raw_key}"},
            client=None,
            is_disconnected=AsyncMock(return_value=False),
        )
        auth_principal.attach_principal(
            req,
            auth_principal.Principal(
                username="bearer-adm",
                role="admin",
                is_admin=True,
                authenticated=True,
                auth_session_token="",
                auth_strategy="api_key",
            ),
        )
        assert await main_module._is_admin_sse_authorized(req) is True

    async def test_multiplexed_admin_stream_and_log_tail_block_revoked_initial_chunks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Revoked admins receive zero initial navbar counts and zero remaining log tail lines."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "sse_initial.db")
        monkeypatch.setattr(main_module, "record_audit", AsyncMock())
        await storage.init_db()
        await storage.create_admin_user("adm-init")
        await storage.create_admin_user("backup-admin")
        tok = await storage.create_session("adm-init", is_admin=True, role="admin")

        # 1. Multiplexed navbar+settings stream revoked before first chunk yields nothing.
        req_mux = self._make_sse_request(username="adm-init", session_token=tok)
        resp_mux = await main_module.stream_multiplexed(
            req_mux, topics="navbar,settings"
        )
        body_mux = resp_mux.body_iterator
        try:
            res = await storage.set_user_disabled("adm-init", True)
            assert res is not None and res["refused"] is None
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(body_mux), timeout=1)
        finally:
            await body_mux.aclose()

        # 2. Log tail re-checks per line so mid-tail disable stops remaining tail lines.
        await storage.set_user_disabled("adm-init", False)
        tok2 = await storage.create_session("adm-init", is_admin=True, role="admin")
        log_file = tmp_path / "server.log"
        log_file.write_text(
            "INFO line-1\nINFO line-2-secret\nINFO line-3-secret\n", encoding="utf-8"
        )
        monkeypatch.setattr(main_module, "_LOG_FILE", str(log_file))
        req_log = self._make_sse_request(username="adm-init", session_token=tok2)
        resp_log = await main_module.stream_logs(req_log, lines=10, level="")
        body_log = resp_log.body_iterator
        try:
            first = await asyncio.wait_for(anext(body_log), timeout=1)
            assert "line-1" in first
            res = await storage.set_user_disabled("adm-init", True)
            assert res is not None and res["refused"] is None
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(body_log), timeout=1)
        finally:
            await body_log.aclose()

    async def test_admin_sse_auth_check_caches_burst_and_invalidates_on_revocation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bursts reuse cached auth result until revocation version bumps or TTL elapses."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "sse_burst.db")
        await storage.init_db()
        await storage.create_admin_user("burst-adm")
        await storage.create_admin_user("backup-admin")
        tok = await storage.create_session("burst-adm", is_admin=True, role="admin")
        req = self._make_sse_request(username="burst-adm", session_token=tok)

        calls = 0
        orig_check = main_module._is_admin_sse_authorized

        async def _counting_check(r: Any) -> bool:
            nonlocal calls
            calls += 1
            return await orig_check(r)

        monkeypatch.setattr(main_module, "_is_admin_sse_authorized", _counting_check)

        guard = main_module._make_admin_sse_auth_check(req, recheck_interval=60.0)
        for _ in range(10):
            assert await guard() is True
        assert calls == 1

        # Disabling bumps revocation version -> immediate re-check returns False.
        res = await storage.set_user_disabled("burst-adm", True)
        assert res is not None and res["refused"] is None
        assert await guard() is False
        assert calls == 2

    async def test_migrate_legacy_admin_artifacts_preserves_active_and_purges_orphans(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Startup migration moves active DB admin reports into .by-id/<id> and drops orphans."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "migrate_artifacts.db")
        monkeypatch.setattr(
            main_module, "_ADMIN_ARTIFACTS_BASE", tmp_path / "artifacts"
        )
        await storage.init_db()
        await storage.create_admin_user("existing-adm")
        await storage.create_user("demoted-adm", role="reviewer")
        await storage.create_admin_user("symlink-adm")
        # Seed a legacy pre-#607 user with consecutive dots directly in SQLite:
        # new creation rejects '..', but upgraded DBs may still contain one.
        async with storage._connect_db() as db:
            await db.execute(
                "INSERT INTO users (username, role) VALUES (?, ?)",
                ("a..b", "admin"),
            )
            await db.commit()
        await storage.create_user("a_b", role="reviewer")
        row = await storage.get_user_by_username("existing-adm")
        assert row is not None

        legacy_id = "22222222-2222-4222-8222-222222222222"
        demoted_id = "33333333-3333-4333-8333-333333333333"
        colliding_id = "44444444-4444-4444-8444-444444444444"
        active_legacy = main_module._ADMIN_ARTIFACTS_BASE / "existing-adm"
        active_legacy.mkdir(parents=True, exist_ok=True)
        (active_legacy / f"{legacy_id}.html").write_text(
            "<h1>migrated</h1>", encoding="utf-8"
        )
        demoted_legacy = main_module._ADMIN_ARTIFACTS_BASE / "demoted-adm"
        demoted_legacy.mkdir(parents=True, exist_ok=True)
        (demoted_legacy / f"{demoted_id}.html").write_text(
            "<h1>demoted-report</h1>", encoding="utf-8"
        )
        orphan_legacy = main_module._ADMIN_ARTIFACTS_BASE / "deleted-adm"
        orphan_legacy.mkdir(parents=True, exist_ok=True)
        (orphan_legacy / "old.html").write_text("<h1>orphan</h1>", encoding="utf-8")
        colliding_legacy = main_module._ADMIN_ARTIFACTS_BASE / "a_b"
        colliding_legacy.mkdir(parents=True, exist_ok=True)
        (colliding_legacy / f"{colliding_id}.html").write_text(
            "<h1>ambiguous</h1>", encoding="utf-8"
        )

        outside_dir = tmp_path / "outside-secret"
        outside_dir.mkdir()
        outside_file = outside_dir / "keep.html"
        outside_file.write_text("<h1>outside</h1>", encoding="utf-8")
        symlink_legacy = main_module._ADMIN_ARTIFACTS_BASE / "symlink-adm"
        symlink_legacy.symlink_to(outside_dir)

        await main_module._migrate_legacy_admin_artifacts()

        assert not active_legacy.exists()
        assert not demoted_legacy.exists()
        assert not orphan_legacy.exists()
        assert not colliding_legacy.exists()
        # Symlink target must never be moved or touched.
        assert outside_file.exists()

        # Ambiguous sanitized dir (`a..b` vs `a_b`) must never be assigned to a_b.
        await storage.change_user_role("a_b", "admin")
        ab_req = SimpleNamespace(
            state=principal_state(username="a_b", role="admin", is_admin=True)
        )
        with pytest.raises(HTTPException) as ab_exc:
            await main_module.get_admin_chat_artifact(colliding_id, ab_req)
        assert ab_exc.value.status_code == 404

        adm_req = SimpleNamespace(
            state=principal_state(username="existing-adm", role="admin", is_admin=True)
        )
        resp = await main_module.get_admin_chat_artifact(legacy_id, adm_req)
        assert resp.body == b"<h1>migrated</h1>"

        # Demoted admin keeps migrated report when promoted back to admin.
        await storage.change_user_role("demoted-adm", "admin")
        demoted_req = SimpleNamespace(
            state=principal_state(username="demoted-adm", role="admin", is_admin=True)
        )
        demoted_resp = await main_module.get_admin_chat_artifact(
            demoted_id, demoted_req
        )
        assert demoted_resp.body == b"<h1>demoted-report</h1>"

    async def test_navbar_only_admin_stream_clears_pending_count_on_logout_and_key_rotation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """navbar-only SSE clears pending-count on session logout and API key rotation (#605)."""
        from rootcoz import main as main_module
        from rootcoz import storage

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "navbar_revoke.db")
        await storage.init_db()
        _, raw_key = await storage.create_admin_user("nav-adm")
        await storage.create_user("pending-u1", status="pending", role="reviewer")
        tok = await storage.create_session("nav-adm", is_admin=True, role="admin")

        # 1. Multiplexed navbar-only stream clears pending count after session logout.
        req_mux = self._make_sse_request(username="nav-adm", session_token=tok)
        resp_mux = await main_module.stream_multiplexed(req_mux, topics="navbar")
        body_mux = resp_mux.body_iterator
        try:
            initial = [
                await asyncio.wait_for(anext(body_mux), timeout=1) for _ in range(3)
            ]
            assert initial[2] == "event: navbar:pending-count\ndata: 1\n\n"
            pending = asyncio.create_task(anext(body_mux))
            await asyncio.sleep(0)
            await storage.delete_session(tok)
            await storage.create_user("pending-u2", status="pending", role="reviewer")
            main_module.notify_pending_count_changed()
            cleared = await asyncio.wait_for(pending, timeout=1)
            assert cleared == "event: navbar:pending-count\ndata: 0\n\n"
        finally:
            await body_mux.aclose()

        # 2. Standalone navbar stream clears pending count after Bearer API key rotation.
        req_nav = self._make_sse_request(username="nav-adm", bearer_token=raw_key)
        resp_nav = await main_module.stream_navbar_counts(req_nav)
        body_nav = resp_nav.body_iterator
        try:
            initial = [
                await asyncio.wait_for(anext(body_nav), timeout=1) for _ in range(3)
            ]
            assert initial[2] == "event: pending-count\ndata: 2\n\n"
            pending = asyncio.create_task(anext(body_nav))
            await asyncio.sleep(0)
            await storage.rotate_own_key("nav-adm")
            await storage.create_user("pending-u3", status="pending", role="reviewer")
            main_module.notify_pending_count_changed()
            cleared = await asyncio.wait_for(pending, timeout=1)
            assert cleared == "event: pending-count\ndata: 0\n\n"
        finally:
            await body_nav.aclose()


#: An HTTPS deployment at a known public origin — what the same-origin proof on
#: the SSO write routes is measured against, and a configured IdP so the routes
#: get past "unknown provider" and reach that proof.
_SSO_HTTPS_ENV = {
    "SSO_GOOGLE_CLIENT_ID": "test-client-id",
    "SSO_GOOGLE_CLIENT_SECRET": "test-client-secret",  # pragma: allowlist secret
    "PUBLIC_BASE_URL": "https://rootcoz.example.com",
}

#: The refusal the check already produces for a request that proves no origin.
_APPROVE_CROSS_ORIGIN_DETAIL = "Approval must come from this server's own approval page"


def _start_device_code(client: Any) -> dict[str, str]:
    """Start a device flow and return the server's answer."""
    response = client.post("/api/auth/sso/device/start", json={})
    assert response.status_code == 200, response.text
    return response.json()


async def _sign_in_as(client: Any, username: str, *, role: str = "reviewer") -> None:
    """Create *username* with *role* and put its session cookie on *client*."""
    await storage.create_user(username)
    session = await storage.create_session(username, is_admin=False, role=role)
    client.cookies.set("rootcoz_session", session)


async def _sign_in_a_reviewer(client: Any) -> None:
    """Create a reviewer account and put its session cookie on *client*."""
    await _sign_in_as(client, "ruthn")


async def test_a_viewer_reads_their_own_sign_in_methods(temp_db_path: Path) -> None:
    """Reading your own linked providers is a read, not a role-gated write.

    The list route deliberately does not call ``_require_reviewer``: the
    settings card renders this for every role, and the caller's own rows are
    all it can reach.
    """
    for client in make_app_client(temp_db_path):
        await _sign_in_as(client, "vicky", role="viewer")
        await storage.add_user_identity(
            "vicky",
            "google",
            "sub-v",
            email="vicky@example.com",
            eligibility_check=_default_eligibility_check,
        )

        response = client.get("/api/user/identities")

        assert response.status_code == 200
        assert [
            (identity["provider"], identity["email"])
            for identity in response.json()["identities"]
        ] == [("google", "vicky@example.com")]


async def test_an_anonymous_caller_cannot_list_sign_in_methods(
    temp_db_path: Path,
) -> None:
    """No session, no account to scope the read to."""
    for client in make_app_client(temp_db_path):
        assert client.get("/api/user/identities").status_code == 401


async def test_only_a_reviewer_can_unlink_a_sign_in_method(
    temp_db_path: Path,
) -> None:
    """The writes stay reviewer-level: a viewer is refused, a reviewer proceeds."""
    for client in make_app_client(temp_db_path):
        await _sign_in_as(client, "vicky", role="viewer")
        await storage.add_user_identity(
            "vicky", "google", "sub-v", eligibility_check=_default_eligibility_check
        )
        await storage.add_user_identity(
            "vicky", "github", "gh-v", eligibility_check=_default_eligibility_check
        )

        assert client.delete("/api/user/identities/github").status_code == 403
        assert len(await storage.list_user_identities("vicky")) == 2

        await _sign_in_as(client, "ruthn")
        await storage.add_user_identity(
            "ruthn", "google", "sub-r", eligibility_check=_default_eligibility_check
        )
        await storage.add_user_identity(
            "ruthn", "github", "gh-r", eligibility_check=_default_eligibility_check
        )

        assert client.delete("/api/user/identities/github").status_code == 200
        assert [
            identity["provider"]
            for identity in await storage.list_user_identities("ruthn")
        ] == ["google"]


async def _sso_ticket(client: Any, provider: str = "google") -> str:
    """Mint a first-login ticket and attach the browser-binding cookie."""
    from rootcoz.auth.sso import state as sso_state

    binding = sso_state.new_ticket_binding()
    ticket = await storage.create_sso_ticket(
        provider=provider,
        subject="sub-1",
        email="alice@example.com",
        suggested_username="alice",
        binding=binding,
    )
    client.cookies.set(sso_state.TICKET_COOKIE, binding)
    return ticket


def _remove_the_google_provider() -> None:
    """Clear Google's credentials, as an operator editing the deployment would."""
    os.environ.pop("SSO_GOOGLE_CLIENT_ID")
    os.environ.pop("SSO_GOOGLE_CLIENT_SECRET")
    clear_settings_cache()


async def test_a_ticket_for_a_removed_provider_creates_no_account(
    temp_db_path: Path,
) -> None:
    """Redeeming asks the *current* configuration, not the ticket's provider."""
    for client in make_app_client(temp_db_path, _SSO_HTTPS_ENV):
        ticket = await _sso_ticket(client)
        _remove_the_google_provider()

        response = client.post(
            "/api/auth/sso/create", json={"ticket": ticket, "username": "alice"}
        )

        # The answer a dead ticket gets: the caller learns nothing about which
        # of the two it was, and the provider name never reaches the browser.
        assert response.status_code == 404
        assert response.json()["detail"] == "This sign-in link has expired"
        assert await storage.get_user_by_username("alice") is None
        refusal = (await storage.list_audit_events(limit=5))["events"][0]
        assert refusal["action"] == "auth.sso_login_failed"
        assert refusal["details"]["reason"] == "unknown_provider"

        # Refused without spending the ticket: restoring the provider lets the
        # same link finish, so the refusal consumed nothing.
        os.environ.update(
            {
                "SSO_GOOGLE_CLIENT_ID": _SSO_HTTPS_ENV["SSO_GOOGLE_CLIENT_ID"],
                "SSO_GOOGLE_CLIENT_SECRET": _SSO_HTTPS_ENV["SSO_GOOGLE_CLIENT_SECRET"],
            }
        )
        clear_settings_cache()
        retried = client.post(
            "/api/auth/sso/create", json={"ticket": ticket, "username": "alice"}
        )
        assert retried.status_code == 200, retried.text


async def test_a_ticket_for_a_removed_provider_links_nothing(
    temp_db_path: Path,
) -> None:
    """The same rule on the other redemption: no identity is attached."""
    for client in make_app_client(temp_db_path, _SSO_HTTPS_ENV):
        _, api_key = await storage.create_user("bob", role="reviewer")
        ticket = await _sso_ticket(client)
        _remove_the_google_provider()

        response = client.post(
            "/api/auth/sso/link",
            json={"ticket": ticket, "username": "bob", "api_key": api_key},
        )

        assert response.status_code == 404
        assert response.json()["detail"] == "This sign-in link has expired"
        assert await storage.list_user_identities("bob") == []


async def test_the_last_method_refusal_names_remedies_that_work(
    temp_db_path: Path,
) -> None:
    """A keyless account cannot remove its sole SSO identity; remedies stay accurate."""
    for client in make_app_client(temp_db_path):
        await storage.create_keyless_user("alice", status="active", created_via="proxy")
        await storage.add_user_identity(
            "alice", "google", "sub-a", eligibility_check=_default_eligibility_check
        )
        session = await storage.create_session("alice", role="reviewer")
        client.cookies.set("rootcoz_session", session)

        response = client.delete("/api/user/identities/google")

        assert response.status_code == 409
        detail = response.json()["detail"]
        assert "Connect another sign-in method" in detail
        assert "generate an API key" in detail
        assert "administrator to disable the account" in detail

        # The admin route shares the sentence, so both name the same remedies.
        await storage.create_keyless_user("bob", status="active", created_via="proxy")
        await storage.add_user_identity(
            "bob", "google", "sub-b", eligibility_check=_default_eligibility_check
        )
        admin_login(client)
        admin = client.delete("/api/admin/users/bob/identities/google")

        assert admin.status_code == 409
        assert admin.json()["detail"] == detail


async def test_one_account_never_sees_anothers_sign_in_methods(
    temp_db_path: Path,
) -> None:
    """The read is the caller's own rows; a second account sees none of them."""
    for client in make_app_client(temp_db_path):
        await _sign_in_as(client, "alice")
        await storage.add_user_identity(
            "alice",
            "google",
            "sub-a",
            email="alice@example.com",
            eligibility_check=_default_eligibility_check,
        )
        assert [
            identity["email"]
            for identity in client.get("/api/user/identities").json()["identities"]
        ] == ["alice@example.com"]

        await _sign_in_as(client, "bob")
        assert client.get("/api/user/identities").json() == {
            "identities": [],
            "unlinkable": False,
            "has_api_key": True,
        }


@pytest.mark.parametrize(
    "headers",
    [
        # Plaintext page on the deployment's own host: scheme is part of the
        # origin, and a proxy that authenticates the request cannot see it.
        {"origin": "http://rootcoz.example.com"},
        {"referer": "http://rootcoz.example.com/settings"},
        # Same scheme and host, different port: an origin of its own.
        {"origin": "https://rootcoz.example.com:8443"},
        # Values that name no origin at all prove nothing.
        {"origin": "null"},
        {"origin": "/settings"},
        {"origin": "//rootcoz.example.com"},
        {"origin": "https://rootcoz.example.com:not-a-port"},
    ],
)
async def test_device_approval_refuses_an_http_page_on_the_same_host(
    temp_db_path: Path, headers: dict[str, str]
) -> None:
    """Only the deployment's own scheme/host/port may approve a code.

    A trusted proxy authenticates the request itself, so nothing but the origin
    distinguishes the plaintext page on that host from the HTTPS one — the
    authority alone used to be enough, and it is not.
    """
    for client in make_app_client(temp_db_path, _SSO_HTTPS_ENV):
        started = _start_device_code(client)
        await _sign_in_a_reviewer(client)

        response = client.post(
            "/api/auth/sso/device/approve",
            json={"user_code": started["user_code"]},
            headers=headers,
        )

        assert response.status_code == 403
        assert response.json()["detail"] == _APPROVE_CROSS_ORIGIN_DETAIL
        # Refused before the code was read: it is still there to approve.
        assert await storage.get_device_code(started["device_code"]) is not None


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://rootcoz.example.com"},
        # The default port for the scheme is the same origin.
        {"origin": "https://rootcoz.example.com:443"},
        {"referer": "https://rootcoz.example.com/settings"},
    ],
)
async def test_device_approval_accepts_the_deployments_own_origin(
    temp_db_path: Path, headers: dict[str, str]
) -> None:
    """An HTTPS origin naming this host (and port) still approves."""
    for client in make_app_client(temp_db_path, _SSO_HTTPS_ENV):
        started = _start_device_code(client)
        await _sign_in_a_reviewer(client)

        response = client.post(
            "/api/auth/sso/device/approve",
            json={"user_code": started["user_code"]},
            headers=headers,
        )

        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True


async def _approve_a_device_code(client: Any, username: str = "alice") -> str:
    """Create *username*, approve a fresh device code from its session, return it."""
    started = _start_device_code(client)
    await storage.create_user(username)
    session = await storage.create_session(username, is_admin=False, role="reviewer")
    client.cookies.set("rootcoz_session", session)
    approved = client.post(
        "/api/auth/sso/device/approve",
        json={"user_code": started["user_code"]},
        headers={"origin": _SSO_HTTPS_ENV["PUBLIC_BASE_URL"]},
    )
    assert approved.status_code == 200, approved.text
    client.cookies.clear()
    return started["device_code"]


async def _session_count(username: str) -> int:
    """How many sessions *username* holds — a poll must not add a second one."""
    async with storage._connect_db() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE username = ?", (username,)
        )
        return int((await cursor.fetchone())["n"])


async def _wait_out_the_poll_interval() -> None:
    """Rewind the code's poll clock so the throttle lets the next poll through."""
    async with storage._connect_db() as db:
        await db.execute(
            "UPDATE sso_device_codes SET last_polled_at = '2000-01-01 00:00:00'"
        )
        await db.commit()


async def test_a_fault_after_the_claim_leaves_the_code_redeemable(
    temp_db_path: Path,
) -> None:
    """A code claimed by a poll that then faulted must not read as spent.

    The claim is a committed write made before the account lookup; a fault in
    that lookup would strand the terminal unless the claim is released.
    """
    real_lookup = storage.get_user_by_username
    claimed_when_it_failed: list[bool] = []

    async def lookup_failing_once(username: str) -> dict[str, Any] | None:
        if not claimed_when_it_failed:
            async with storage._connect_db() as db:
                cursor = await db.execute(
                    "SELECT COUNT(*) AS n FROM sso_device_codes"
                    " WHERE redeemed_at IS NOT NULL"
                )
                claimed_when_it_failed.append((await cursor.fetchone())["n"] == 1)
            raise RuntimeError("storage down")
        return await real_lookup(username)

    for client in make_app_client(temp_db_path, _SSO_HTTPS_ENV):
        device_code = await _approve_a_device_code(client)

        # The test client re-raises the server error: the terminal sees a 500
        # after its code was already claimed.
        with (
            patch.object(storage, "get_user_by_username", lookup_failing_once),
            pytest.raises(RuntimeError),
        ):
            client.post("/api/auth/sso/device/poll", json={"device_code": device_code})

        # The fault hit after the claim (the window this covers), no session was
        # minted, and the release let the same terminal redeem the code.
        assert claimed_when_it_failed == [True]
        assert await _session_count("alice") == 1
        await _wait_out_the_poll_interval()
        retried = client.post(
            "/api/auth/sso/device/poll", json={"device_code": device_code}
        ).json()
        assert retried["status"] == "approved"
        assert await storage.get_session(retried["token"]) is not None


async def test_a_blocked_account_keeps_its_claimed_code_spent(
    temp_db_path: Path,
) -> None:
    """A denial is deliberate: releasing the claim would let a blocked account in.

    The code stays claimed, so a later poll gets nothing — only an unexpected
    fault releases it.
    """
    for client in make_app_client(temp_db_path, _SSO_HTTPS_ENV):
        device_code = await _approve_a_device_code(client)
        async with storage._connect_db() as db:
            await db.execute("UPDATE users SET disabled = 1 WHERE username = 'alice'")
            await db.commit()

        denied = client.post(
            "/api/auth/sso/device/poll", json={"device_code": device_code}
        )
        assert denied.json() == {"status": "denied"}
        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT details FROM audit_events"
                " WHERE action = 'auth.sso_login_failed' ORDER BY id DESC LIMIT 1"
            )
            refusal = json.loads((await cursor.fetchone())["details"])
        assert refusal["reason"] == "account_disabled"

        await _wait_out_the_poll_interval()
        again = client.post(
            "/api/auth/sso/device/poll", json={"device_code": device_code}
        )
        assert again.json() == {"status": "expired"}
        assert await _session_count("alice") == 1


async def test_the_approved_code_hands_out_one_session_and_then_expires(
    temp_db_path: Path,
) -> None:
    """Redemption consumes the code: the same code yields one session, ever."""
    for client in make_app_client(temp_db_path, _SSO_HTTPS_ENV):
        device_code = await _approve_a_device_code(client)

        approved = client.post(
            "/api/auth/sso/device/poll", json={"device_code": device_code}
        ).json()
        assert approved["status"] == "approved"
        assert approved["username"] == "alice"
        assert await storage.get_session(approved["token"]) is not None
        assert await _session_count("alice") == 2

        again = client.post(
            "/api/auth/sso/device/poll", json={"device_code": device_code}
        )
        assert again.json() == {"status": "expired"}
        assert await _session_count("alice") == 2


async def test_link_start_refuses_an_http_page_on_the_same_host(
    temp_db_path: Path,
) -> None:
    """The link start is a write too, so the scheme counts there as well."""
    for client in make_app_client(temp_db_path, _SSO_HTTPS_ENV):
        await _sign_in_a_reviewer(client)

        response = client.post(
            "/api/auth/sso/google/login?mode=link&next=/settings",
            headers={"origin": "http://rootcoz.example.com"},
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/settings?sso_error=link_cross_site"


class TestSparseResultFields:
    """Tests for sparse result field filtering and GET /api/results/fields (#198)."""

    @pytest.mark.parametrize(
        ("data", "fields", "expected"),
        [
            (
                {
                    "job_id": "j1",
                    "status": "completed",
                    "error": "",
                    "result": {
                        "summary": "ok",
                        "ai_provider": "claude",
                        "failures": [
                            {
                                "id": "f1",
                                "test_name": "t1",
                                "error": "boom",
                                "analysis": {
                                    "classification": "PRODUCT BUG",
                                    "details": "long",
                                },
                            }
                        ],
                    },
                    "tracked_in": {},
                },
                ["status", "result.summary", "result.failures.test_name"],
                {
                    "status": "completed",
                    "result": {"summary": "ok", "failures": [{"test_name": "t1"}]},
                },
            ),
            (
                {
                    "result": {
                        "failures": [{"id": "f1", "test_name": "t1", "error": "e"}]
                    }
                },
                ["result.failures", "result.failures.id"],
                {
                    "result": {
                        "failures": [{"id": "f1", "test_name": "t1", "error": "e"}]
                    }
                },
            ),
            (
                {"result": {"summary": None, "ai_provider": "claude"}},
                ["result.summary", "result.ai_provider"],
                {"result": {"summary": None, "ai_provider": "claude"}},
            ),
            (
                {"result": {"passed_count": 10, "skipped_count": 2, "failed_count": 1}},
                ["result.passed_count", "result.skipped_count", "result.failed_count"],
                {"result": {"passed_count": 10, "skipped_count": 2, "failed_count": 1}},
            ),
            (
                {
                    "result": {
                        "tracker_search": {
                            "jira": {
                                "searched": False,
                                "reason": "off",
                                "scope": [],
                                "keyword_sets": 0,
                                "candidates": 0,
                                "matches": 0,
                            },
                            "github": {
                                "searched": True,
                                "reason": "",
                                "scope": ["https://github.com/org/repo"],
                                "keyword_sets": 1,
                                "candidates": 0,
                                "matches": 0,
                            },
                        }
                    }
                },
                ["result.tracker_search"],
                {
                    "result": {
                        "tracker_search": {
                            "jira": {
                                "searched": False,
                                "reason": "off",
                                "scope": [],
                                "keyword_sets": 0,
                                "candidates": 0,
                                "matches": 0,
                            },
                            "github": {
                                "searched": True,
                                "reason": "",
                                "scope": ["https://github.com/org/repo"],
                                "keyword_sets": 1,
                                "candidates": 0,
                                "matches": 0,
                            },
                        }
                    }
                },
            ),
            (
                {
                    "result": {
                        "failures": [
                            {"id": "f1", "analysis": {"classification": "PRODUCT BUG"}}
                        ]
                    }
                },
                ["result.failures.classification"],
                {"result": {"failures": [{"classification": "PRODUCT BUG"}]}},
            ),
        ],
    )
    def test_result_fields_helper(
        self, data: dict[str, Any], fields: list[str], expected: dict[str, Any]
    ) -> None:
        from rootcoz.result_fields import (
            RESULT_FIELD_PATHS,
            filter_result_fields,
            parse_fields_param,
        )

        assert set(fields) <= set(RESULT_FIELD_PATHS)
        # #183: the per-job waiver is a sparse field; the raw greenwave tag-vars
        # dict is derived, never selectable.
        assert "waiver" in RESULT_FIELD_PATHS
        assert "greenwave_tag_vars" not in RESULT_FIELD_PATHS
        assert filter_result_fields(data, fields) == expected
        with pytest.raises(ValueError, match="Unknown field"):
            parse_fields_param("status,not_a_real_field")

    @pytest.mark.asyncio
    async def test_sparse_result_fields_endpoint(self, test_client) -> None:
        from rootcoz.result_fields import RESULT_FIELD_PATHS

        await storage.save_result(
            job_id="sparse-1",
            jenkins_url="https://jenkins.example.com/job/t/1/",
            status="completed",
            result={
                "summary": "Done",
                "ai_provider": "claude",
                "failures": [
                    {
                        "id": "fail-1",
                        "test_name": "test_a",
                        "error": "AssertionError",
                        "analysis": {
                            "classification": "CODE ISSUE",
                            "details": "fix it",
                        },
                    }
                ],
            },
        )
        list_resp = test_client.get("/api/results/fields")
        assert list_resp.status_code == 200
        assert set(list_resp.json()["fields"]) == set(RESULT_FIELD_PATHS)

        bad = test_client.get("/results/sparse-1", params={"fields": "nope"})
        assert bad.status_code == 400 and "Unknown field" in bad.json()["detail"]

        sparse = test_client.get(
            "/results/sparse-1",
            params={"fields": "status,result.summary,result.failures.test_name"},
        )
        assert sparse.status_code == 200
        assert sparse.json() == {
            "status": "completed",
            "result": {"summary": "Done", "failures": [{"test_name": "test_a"}]},
        }

        alias = test_client.get(
            "/results/sparse-1", params={"fields": "result.failures.classification"}
        )
        assert alias.status_code == 200
        assert alias.json()["result"]["failures"] == [{"classification": "CODE ISSUE"}]

        await storage.update_status("sparse-1", "running")
        await storage.mark_jobs_failed_for_restart(["sparse-1"])
        restart = test_client.get(
            "/results/sparse-1", params={"fields": "failure_reason"}
        )
        assert restart.status_code == 200
        assert restart.json()["failure_reason"] == "server_restart"


class TestCanViewReports:
    """Tests for can_view_reports storage preservation, live reload, and admin create (#199)."""

    @pytest.mark.asyncio
    async def test_storage_default_set_and_key_rotation_preserves_flag(
        self, temp_db_path: Path
    ) -> None:
        """Default is False; rotation preserves can_view_reports; re-registering existing row refuses."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.create_user("reporter", status="active", role="reviewer")
            assert (await storage.get_user_by_username("reporter"))[
                "can_view_reports"
            ] is False
            assert await storage.set_user_can_view_reports("reporter", True) is True
            assert (await storage.get_user_by_username("reporter"))[
                "can_view_reports"
            ] is True
            assert (
                next(
                    u for u in await storage.list_users() if u["username"] == "reporter"
                )["can_view_reports"]
                is True
            )

            await storage.track_user("tracked_flag")
            await storage.set_user_can_view_reports("tracked_flag", True)
            assert not await storage.user_has_key("tracked_flag")
            with pytest.raises(ValueError, match="already exists"):
                await storage.create_user("tracked_flag")
            assert not await storage.user_has_key("tracked_flag")
            api_key = await storage.rotate_user_key("tracked_flag")
            assert api_key.startswith("rootcoz_")
            assert (await storage.get_user_by_username("tracked_flag"))[
                "can_view_reports"
            ] is True

    def test_can_view_reports_live_reload_login_and_admin_create(
        self, test_client
    ) -> None:
        """Session middleware live-reloads can_view_reports; admin create returns effective vs stored flag and rejects string 'false'."""
        # Register + login -> initially denied
        reg = test_client.post(
            "/api/auth/register",
            json={"username": "reportuser"},
            headers={"Authorization": ""},
        )
        assert reg.status_code == 200
        api_key = reg.json()["api_key"]
        login = test_client.post(
            "/api/auth/login",
            json={"username": "reportuser", "api_key": api_key},
            headers={"Authorization": ""},
        )
        assert login.status_code == 200 and login.json()["can_view_reports"] is False
        cookies = {"rootcoz_session": login.cookies["rootcoz_session"]}
        unauth = {"Authorization": ""}

        assert (
            test_client.get("/api/auth/me", cookies=cookies, headers=unauth).json()[
                "can_view_reports"
            ]
            is False
        )
        assert (
            test_client.get(
                "/api/reports/totals", cookies=cookies, headers=unauth
            ).status_code
            == 403
        )

        # Grant -> same session cookies immediately reflect True (live reload without re-login)
        assert (
            test_client.put(
                "/api/admin/users/reportuser/can-view-reports",
                json={"can_view_reports": True},
            ).json()["can_view_reports"]
            is True
        )
        assert (
            test_client.get("/api/auth/me", cookies=cookies, headers=unauth).json()[
                "can_view_reports"
            ]
            is True
        )
        assert (
            test_client.get(
                "/api/reports/totals", cookies=cookies, headers=unauth
            ).status_code
            == 200
        )
        assert (
            test_client.post(
                "/api/auth/login",
                json={"username": "reportuser", "api_key": api_key},
                headers=unauth,
            ).json()["can_view_reports"]
            is True
        )

        # Revoke -> same session cookies immediately return 403
        assert (
            test_client.put(
                "/api/admin/users/reportuser/can-view-reports",
                json={"can_view_reports": False},
            ).json()["can_view_reports"]
            is False
        )
        assert (
            test_client.get(
                "/api/reports/totals", cookies=cookies, headers=unauth
            ).status_code
            == 403
        )
        assert (
            test_client.get("/api/auth/me", cookies=cookies, headers=unauth).json()[
                "can_view_reports"
            ]
            is False
        )

        # Admin create with role=reviewer, can_view_reports=True -> response, list, login, and /api/reports/totals all reflect grant
        rev = test_client.post(
            "/api/admin/users/create",
            json={
                "username": "withreports",
                "role": "reviewer",
                "can_view_reports": True,
            },
        )
        assert rev.status_code == 200 and rev.json()["can_view_reports"] is True
        listed_rev = test_client.get("/api/admin/users").json()["users"]
        assert (
            next(u for u in listed_rev if u["username"] == "withreports")[
                "can_view_reports"
            ]
            is True
        )
        rev_login = test_client.post(
            "/api/auth/login",
            json={"username": "withreports", "api_key": rev.json()["api_key"]},
            headers=unauth,
        )
        assert rev_login.status_code == 200
        assert rev_login.json()["can_view_reports"] is True
        assert (
            test_client.get(
                "/api/reports/totals",
                cookies={"rootcoz_session": rev_login.cookies["rootcoz_session"]},
                headers=unauth,
            ).status_code
            == 200
        )

        # Admin create with role=admin, can_view_reports=False -> effective True in response & /me, stored False in DB
        adm = test_client.post(
            "/api/admin/users/create",
            json={"username": "adminflag", "role": "admin", "can_view_reports": False},
        )
        assert adm.status_code == 200 and adm.json()["can_view_reports"] is True
        listed = test_client.get("/api/admin/users").json()["users"]
        assert (
            next(u for u in listed if u["username"] == "adminflag")["can_view_reports"]
            is False
        )
        assert (
            test_client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {adm.json()['api_key']}"},
            ).json()["can_view_reports"]
            is True
        )

        # Rejects string "false" (422)
        assert (
            test_client.post(
                "/api/admin/users/create",
                json={
                    "username": "strfalse",
                    "role": "reviewer",
                    "can_view_reports": "false",
                },
            ).status_code
            == 422
        )


class TestAutoPushAutoReviewSettingValidation:
    """Auto-push requires auto-review — enforced on the write path (#183).

    The Settings model only warns about the inert combination (raising
    there would wipe DB overrides via the get_settings() fallback), so
    _validate_settings_updates — shared by PUT and settings import —
    rejects it against the EFFECTIVE proposed values.
    """

    @staticmethod
    async def _validate(env: dict[str, str], updates: dict[str, Any]) -> list[str]:
        from rootcoz.settings_registry import (
            validate_settings_updates as _validate_settings_updates,
        )

        with patch.dict(os.environ, env, clear=True):
            return await _validate_settings_updates(updates)

    async def test_rejects_turning_auto_review_off_while_auto_push_configured(
        self,
    ) -> None:
        """Disabling auto-review while auto-push is configured is rejected."""
        errors = await self._validate(
            build_test_env(AUTO_PUSH_EXPORTERS="reportportal"),
            {"enable_auto_review": "false"},
        )
        assert any(
            "auto_push_exporters requires enable_auto_review" in e for e in errors
        )

    async def test_rejects_saving_auto_push_while_auto_review_off(self) -> None:
        """Configuring auto-push while auto-review is off is rejected."""
        errors = await self._validate(
            build_test_env(ENABLE_AUTO_REVIEW="false"),
            {"auto_push_exporters": "reportportal"},
        )
        assert any(
            "auto_push_exporters requires enable_auto_review" in e for e in errors
        )

    async def test_uses_effective_settings_not_raw_env(self) -> None:
        """A DB-configured auto-push is caught even when env has neither key."""
        from rootcoz.config import update_db_settings_cache

        update_db_settings_cache({"auto_push_exporters": "reportportal"})
        try:
            errors = await self._validate(
                build_test_env(), {"enable_auto_review": "false"}
            )
        finally:
            from rootcoz.config import remove_from_db_settings_cache

            remove_from_db_settings_cache(["auto_push_exporters"])
        assert any(
            "auto_push_exporters requires enable_auto_review" in e for e in errors
        )

    async def test_unrelated_update_passes_on_invalid_preexisting_combination(
        self,
    ) -> None:
        """A server already carrying the inert combination can still save.

        The cross-field rule is scoped to updates that touch one of the
        two keys — otherwise every unrelated batch (a Jenkins URL, a
        token) would be rejected for a combination the admin is not
        touching.
        """
        errors = await self._validate(
            build_test_env(
                AUTO_PUSH_EXPORTERS="reportportal", ENABLE_AUTO_REVIEW="false"
            ),
            {"jenkins_url": "https://jenkins.example.com"},
        )
        assert not errors

    async def test_accepts_valid_combinations(self) -> None:
        """Enabling auto-review, clearing auto-push, or neither — all fine."""
        # Turning auto-review ON while auto-push is configured
        errors = await self._validate(
            build_test_env(AUTO_PUSH_EXPORTERS="reportportal"),
            {"enable_auto_review": "true"},
        )
        assert not errors
        # Clearing auto-push while auto-review is off
        errors = await self._validate(
            build_test_env(ENABLE_AUTO_REVIEW="false"),
            {"auto_push_exporters": ""},
        )
        assert not errors
        # Both keys in one update, resolving to a valid combination
        errors = await self._validate(
            build_test_env(),
            {"auto_push_exporters": "reportportal", "enable_auto_review": "true"},
        )
        assert not errors


# Greenwave 'sso' mode: the caller's browser Red Hat SSO session (#183)
# ---------------------------------------------------------------------------

_SSO_GREENWAVE_ENV = {
    "ENABLE_GREENWAVE": "true",
    "SSO_REDHAT_ISSUER": "https://sso.redhat.com/auth/realms/redhat-external",
    "SSO_REDHAT_CLIENT_ID": "redhat-client",
    "SSO_REDHAT_CLIENT_SECRET": "redhat-secret",  # pragma: allowlist secret
    "GREENWAVE_URL": "https://waiverdb.example.com",
}


def _greenwave_sso_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "enable_greenwave": True,
        "greenwave_url": "https://waiverdb.example.com",
        "greenwave_auth_mode": "sso",
        "sso_redhat_issuer": _SSO_GREENWAVE_ENV["SSO_REDHAT_ISSUER"],
        "sso_redhat_client_id": "redhat-client",
        "sso_redhat_client_secret": SecretStr(
            "redhat-secret"
        ),  # pragma: allowlist secret
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


#: Default-argument sentinel: a computed default (``time.time() + 300``) in the
#: signature would be frozen at import, so a long full-suite run could hand this
#: "live" fixture something that expired mid-session. Evaluated per call instead.
_UNSET: Any = object()


def _session_token_bundle(
    access_token: str = "redhat-session-access",
    *,
    refresh_token: str | None = "redhat-session-refresh",
    # A genuinely LIVE expiry: a bundle with ``expires_at=None`` AND a refresh
    # token is now refreshed before use (Qodo #15), so the default here must
    # model a session that does not need one. ``None`` stays an explicit
    # unknown expiry.
    expires_at: float | None = _UNSET,
) -> OAuthTokenBundle:
    if expires_at is _UNSET:
        expires_at = time.time() + 300
    return OAuthTokenBundle(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        provider="redhat",
    )


class TestGreenwaveSsoModePush:
    """POST /push/greenwave authenticates as the calling human, never the server."""

    @pytest.fixture(autouse=True)
    def _init_db(self, temp_db_path: Path):
        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(storage.init_db())
            yield

    @staticmethod
    def _set_sso_mode(client) -> None:
        response = client.put(
            "/api/admin/settings",
            headers=_ADMIN_AUTH_HEADERS,
            json={"settings": {"greenwave_auth_mode": "sso"}},
        )
        assert response.status_code == 200, response.text

    @staticmethod
    def _operator_session(bundle: OAuthTokenBundle | None) -> str:
        """Create an operator account and a browser Red Hat SSO session."""

        async def _create() -> str:
            await storage.create_user("operator", role="operator")
            return await storage.create_session(
                "operator",
                role="operator",
                auth_provider="redhat",
                sso_tokens_enc=(
                    encrypt_oauth_tokens(bundle) if bundle is not None else None
                ),
            )

        return asyncio.run(_create())

    @staticmethod
    def _export_context() -> Any:
        from rootcoz.exporters.base import ExportContext

        return ExportContext(
            job_id="job-1",
            job_name="test-job",
            build_number="1",
            jenkins_url="https://jenkins.example.com/job/test-job/1/",
            failures=[
                {
                    "test_name": "t",
                    "error": "boom",
                    "analysis": {"classification": "PRODUCT BUG", "details": ""},
                }
            ],
            report_url="https://rootcoz.example.com/results/job-1",
            pushed_by="operator",
            waiver={
                "subject_type": "product-build",
                "subject_identifier": "pkg-1.0-1.el10",
                "product_version": "my-product-4.18",
                "testcases": ["ci-team.product-build.tier-2.gating"],
            },
            waiver_comment="Known flake tracked in PROJ-12345",
            reviewed_by={"t": "alice"},
        )

    @staticmethod
    def _exporter() -> Any:
        from rootcoz.exporters.base import ExporterResult

        exporter = MagicMock()
        exporter.push = AsyncMock(
            return_value=ExporterResult(
                success=True,
                message="Submitted waiver to Greenwave (id=101)",
                details={
                    "pushed": 0,
                    "skipped": 0,
                    "waived": 1,
                    "errors": [],
                    "details": {
                        "waiver_ids": [101],
                        "product_version": "my-product-4.18",
                        "testcase": "ci-team.product-build.tier-2.gating",
                        "waiver_attempted": True,
                    },
                },
            )
        )
        exporter.__enter__ = MagicMock(return_value=exporter)
        exporter.__exit__ = MagicMock(return_value=False)
        return exporter

    @staticmethod
    def _audit_rows() -> list[dict[str, Any]]:
        async def _read() -> list[dict[str, Any]]:
            page = await storage.list_audit_events(limit=50)
            return page["events"] if isinstance(page, dict) else page

        return asyncio.run(_read())

    def _push(self, client, headers: dict[str, str] | None = None):
        with (
            patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
            patch(
                "rootcoz.main._unreviewed_failure_count",
                new_callable=AsyncMock,
                return_value=0,
            ),
            patch(
                "rootcoz.main._build_export_context",
                new_callable=AsyncMock,
                return_value=self._export_context(),
            ),
            patch("rootcoz.main._create_exporter") as create,
        ):
            mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
            exporter = self._exporter()
            create.return_value = exporter
            response = client.post(
                "/results/job-1/push/greenwave", headers=headers or {}
            )
        return response, create

    def test_a_browser_session_pushes_with_the_callers_token(
        self, temp_db_path: Path
    ) -> None:
        import rootcoz.main as main_module

        real_create = main_module._create_exporter
        real_client = httpx.AsyncClient
        created: dict[str, Any] = {}
        seen_requests: list[tuple[str, str, dict[str, Any]]] = []

        def capture(plugin_name: str, settings: Settings, **kwargs: Any) -> Any:
            created["tokens"] = kwargs.get("user_sso_tokens")
            return real_create(plugin_name, settings, **kwargs)

        def waiverdb_handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(
                (
                    str(request.url),
                    request.headers.get("Authorization", ""),
                    json.loads(request.content.decode()),
                )
            )
            return httpx.Response(201, json={"id": 101})

        def client_factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(waiverdb_handler)
            return real_client(**kwargs)

        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            session = self._operator_session(_session_token_bundle())
            client.cookies.set("rootcoz_session", session)

            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch(
                    "rootcoz.main._build_export_context",
                    new_callable=AsyncMock,
                    return_value=self._export_context(),
                ),
                patch("rootcoz.main._create_exporter", side_effect=capture),
                patch(
                    "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient",
                    client_factory,
                ),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post("/results/job-1/push/greenwave")

            assert response.status_code == 200, response.text
            tokens = created["tokens"]
            assert tokens is not None
            assert tokens.access_token == "redhat-session-access"
            # The real exporter sent the caller's Bearer on the single WaiverDB write.
            assert len(seen_requests) == 1
            url, auth_header, payload = seen_requests[0]
            assert url == "https://waiverdb.example.com/api/v1.0/waivers/"
            assert auth_header == "Bearer redhat-session-access"
            assert payload["waived"] is True
            assert payload["subject_identifier"] == "pkg-1.0-1.el10"
            # The push is audited under the human, with gating identifiers and
            # never the free-text waiver_comment.
            rows = [row for row in self._audit_rows() if row["action"] == "export.push"]
            assert rows
            assert rows[0]["actor"] == "operator"
            assert rows[0]["outcome"] == "success"
            details = rows[0]["details"]
            assert details["subject_identifier"] == "pkg-1.0-1.el10"
            assert details["testcase"] == "ci-team.product-build.tier-2.gating"
            assert details["product_version"] == "my-product-4.18"
            assert details["waived"] == 1
            assert details["waiver_ids"] == [101]
            assert "waiver_comment" not in details
            assert "PROJ-12345" not in json.dumps(rows[0])

    @pytest.mark.parametrize("caller", ["admin_key", "user_api_key"])
    def test_an_api_key_caller_is_refused_with_no_server_fallback(
        self, temp_db_path: Path, caller: str
    ) -> None:
        """An API key has no delegated Red Hat token, so the push fails closed."""
        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            if caller == "admin_key":
                headers = _ADMIN_AUTH_HEADERS
            else:

                async def _operator_key() -> str:
                    _, key = await storage.create_user("apiuser", role="operator")
                    return key

                headers = {"Authorization": f"Bearer {asyncio.run(_operator_key())}"}

            response, create = self._push(client, headers)

            assert response.status_code == 400, response.text
            assert "Red Hat SSO browser session" in response.json()["detail"]
            create.assert_not_called()
            rows = [row for row in self._audit_rows() if row["action"] == "export.push"]
            assert rows
            assert rows[0]["outcome"] == "failure"
            assert rows[0]["details"]["reason"] == "invalid_request"

    def test_a_disabled_integration_refuses_before_resolving_sso(
        self, temp_db_path: Path
    ) -> None:
        """Greenwave off is a configuration refusal, not an SSO-session one.

        With the integration disabled the push must not touch the caller's
        Red Hat SSO session at all: an expired session used to answer 401 (or
        a wrong "sign in via SSO" 400) for a deployment that simply turned
        Greenwave off. The job has unreviewed failures, so this also pins
        the ordering: disabled beats the unreviewed gate (400, not 409).
        """
        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            response = client.put(
                "/api/admin/settings",
                headers=_ADMIN_AUTH_HEADERS,
                json={
                    "settings": {
                        "greenwave_auth_mode": "sso",
                        "enable_greenwave": False,
                    }
                },
            )
            assert response.status_code == 200, response.text
            session = self._operator_session(
                _session_token_bundle(refresh_token=None, expires_at=time.time() - 3600)
            )
            client.cookies.set("rootcoz_session", session)

            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=2,
                ),
                patch(
                    "rootcoz.main._build_export_context",
                    new_callable=AsyncMock,
                    return_value=self._export_context(),
                ),
                patch(
                    "rootcoz.main.auth_sso_tokens.resolve_redhat_sso_tokens",
                    new_callable=AsyncMock,
                ) as resolve,
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post("/results/job-1/push/greenwave")

            assert response.status_code == 400, response.text
            assert "Greenwave integration is disabled" in response.json()["detail"]
            resolve.assert_not_awaited()

    def test_missing_waiver_metadata_returns_422_before_resolving_sso(
        self, temp_db_path: Path
    ) -> None:
        """Missing job waiver metadata returns HTTP 422 before SSO token exchange."""
        from dataclasses import replace

        ctx = replace(self._export_context(), waiver=None)

        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            session = self._operator_session(_session_token_bundle())
            client.cookies.set("rootcoz_session", session)

            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch(
                    "rootcoz.main._build_export_context",
                    new_callable=AsyncMock,
                    return_value=ctx,
                ),
                patch(
                    "rootcoz.main.auth_sso_tokens.resolve_redhat_sso_tokens",
                    new_callable=AsyncMock,
                ) as mock_resolve,
                patch("rootcoz.main._create_exporter") as mock_create,
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post("/results/job-1/push/greenwave")

            assert response.status_code == 422, response.text
            assert "This job has no waiver metadata" in response.json()["detail"]
            mock_resolve.assert_not_awaited()
            mock_create.assert_not_called()

    def test_unknown_testcase_returns_422_before_resolving_sso(
        self, temp_db_path: Path
    ) -> None:
        """Unknown push testcase not in job.waiver.testcases returns HTTP 422 before SSO."""
        from dataclasses import replace

        ctx = replace(
            self._export_context(),
            testcase="suite.not-allowed",
            testcases=["suite.not-allowed"],
        )

        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            session = self._operator_session(_session_token_bundle())
            client.cookies.set("rootcoz_session", session)

            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch(
                    "rootcoz.main._build_export_context",
                    new_callable=AsyncMock,
                    return_value=ctx,
                ),
                patch(
                    "rootcoz.main.auth_sso_tokens.resolve_redhat_sso_tokens",
                    new_callable=AsyncMock,
                ) as mock_resolve,
                patch("rootcoz.main._create_exporter") as mock_create,
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params={"testcase": "suite.not-allowed"},
                )

            assert response.status_code == 422, response.text
            assert "suite.not-allowed" in response.json()["detail"]
            mock_resolve.assert_not_awaited()
            mock_create.assert_not_called()

    def test_an_expired_unrefreshable_session_is_refused_with_401(
        self, temp_db_path: Path
    ) -> None:
        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            expired = _session_token_bundle(
                refresh_token=None, expires_at=time.time() - 3600
            )
            session = self._operator_session(expired)
            client.cookies.set("rootcoz_session", session)

            response, create = self._push(client)

            assert response.status_code == 401, response.text
            assert "expired" in response.json()["detail"]
            create.assert_not_called()
            rows = [row for row in self._audit_rows() if row["action"] == "export.push"]
            assert rows
            assert rows[0]["outcome"] == "denied"
            assert rows[0]["details"]["reason"] == "unauthenticated"

    def test_a_refreshed_session_token_is_recorded_in_the_push_audit(
        self, temp_db_path: Path
    ) -> None:
        """An expired bundle is refreshed once and the audit says so.

        Only the fact of the rotation is recorded — never the tokens.
        """
        provider = MagicMock()
        provider.refresh_access_token = AsyncMock(
            return_value=_session_token_bundle(
                access_token="refreshed-access", expires_at=time.time() + 3600
            )
        )
        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            session = self._operator_session(
                _session_token_bundle(expires_at=time.time() - 3600)
            )
            client.cookies.set("rootcoz_session", session)

            with patch(
                "rootcoz.auth.sso.tokens.RedHatSSOProvider.from_settings",
                return_value=provider,
            ):
                response, _ = self._push(client)

            assert response.status_code == 200, response.text
            provider.refresh_access_token.assert_awaited_once_with(
                "redhat-session-refresh"
            )
            # The rotated bundle replaces the session's, so the browser session
            # (and the next push) keeps working.
            stored = decrypt_oauth_tokens(
                asyncio.run(storage.get_session_sso_tokens(session))
            )
            assert stored is not None
            assert stored.access_token == "refreshed-access"
            rows = [row for row in self._audit_rows() if row["action"] == "export.push"]
            assert rows
            assert rows[0]["details"]["sso_token_refreshed"] is True
            assert "refreshed-access" not in json.dumps(rows[0])

    def test_multi_testcase_query_params_submits_all_and_audits(
        self, temp_db_path: Path
    ) -> None:
        """Repeated ?testcase= params submit 3 waivers over 1 client and audit all 3."""
        real_client = httpx.AsyncClient
        client_creations = 0
        seen_payloads: list[dict[str, Any]] = []
        ids = iter([101, 102, 103])

        def waiverdb_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode())
            seen_payloads.append(payload)
            return httpx.Response(201, json={"id": next(ids)})

        def client_factory(**kwargs: Any) -> httpx.AsyncClient:
            nonlocal client_creations
            client_creations += 1
            kwargs["transport"] = httpx.MockTransport(waiverdb_handler)
            return real_client(**kwargs)

        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            session = self._operator_session(_session_token_bundle())
            client.cookies.set("rootcoz_session", session)

            async def _build_ctx(**kwargs: Any):
                from rootcoz.exporters.base import ExportContext

                return ExportContext(
                    job_id="job-1",
                    job_name="ci-tier2",
                    build_number="42",
                    jenkins_url="https://jenkins.example.com/job/ci-tier2/42",
                    failures=[
                        {
                            "test_name": "test_a",
                            "error": "boom",
                            "analysis": {
                                "classification": "INFRASTRUCTURE",
                                "details": "flake",
                            },
                        }
                    ],
                    report_url="https://rootcoz.example.com/results/job-1",
                    pushed_by="operator",
                    reviewed_by={"test_a": "operator"},
                    waiver={
                        "subject_type": "product-build",
                        "subject_identifier": "pkg-1.0-1.el10",
                        "product_version": "prod-1.0",
                        "testcases": ["suite.tc-1", "suite.tc-2", "suite.tc-3"],
                    },
                    waiver_comment=kwargs.get("waiver_comment"),
                    testcase=kwargs.get("testcase"),
                    testcases=kwargs.get("testcases"),
                )

            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch("rootcoz.main._build_export_context", side_effect=_build_ctx),
                patch(
                    "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient",
                    client_factory,
                ),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params=[
                        ("testcase", "suite.tc-1"),
                        ("testcase", "suite.tc-2"),
                        ("testcase", "suite.tc-3"),
                        ("waiver_comment", "known flake"),
                    ],
                )

            assert response.status_code == 200, response.text
            body = response.json()
            assert body["success"] is True
            assert body["waived"] == 3
            assert body["pushed"] == 3
            assert body["details"]["waiver_ids"] == [101, 102, 103]
            assert body["details"]["waived_testcases"] == [
                "suite.tc-1",
                "suite.tc-2",
                "suite.tc-3",
            ]
            assert body["details"]["failed_testcases"] == []
            assert client_creations == 1
            assert [p["testcase"] for p in seen_payloads] == [
                "suite.tc-1",
                "suite.tc-2",
                "suite.tc-3",
            ]
            rows = [row for row in self._audit_rows() if row["action"] == "export.push"]
            assert rows
            details = rows[0]["details"]
            assert details["testcases"] == ["suite.tc-1", "suite.tc-2", "suite.tc-3"]
            assert details["waived_testcases"] == [
                "suite.tc-1",
                "suite.tc-2",
                "suite.tc-3",
            ]
            assert "failed_testcases" not in details
            assert details["waiver_ids"] == [101, 102, 103]
            assert details["waived"] == 3
            assert "waiver_comment" not in details

    def test_multi_testcase_partial_failure_audits_waived_and_failed_testcases(
        self, temp_db_path: Path
    ) -> None:
        """Partial multi-testcase push records waived_testcases and failed_testcases in audit."""
        real_client = httpx.AsyncClient

        def waiverdb_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode())
            if payload["testcase"] == "suite.tc-2":
                return httpx.Response(500, json={"message": "waiverdb error"})
            return httpx.Response(201, json={"id": 201})

        def client_factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(waiverdb_handler)
            return real_client(**kwargs)

        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            session = self._operator_session(_session_token_bundle())
            client.cookies.set("rootcoz_session", session)

            async def _build_ctx(**kwargs: Any):
                from rootcoz.exporters.base import ExportContext

                return ExportContext(
                    job_id="job-1",
                    job_name="ci-tier2",
                    build_number="42",
                    jenkins_url="https://jenkins.example.com/job/ci-tier2/42",
                    failures=[
                        {
                            "test_name": "test_a",
                            "error": "boom",
                            "analysis": {
                                "classification": "INFRASTRUCTURE",
                                "details": "flake",
                            },
                        }
                    ],
                    report_url="https://rootcoz.example.com/results/job-1",
                    pushed_by="operator",
                    reviewed_by={"test_a": "operator"},
                    waiver={
                        "subject_type": "product-build",
                        "subject_identifier": "pkg-1.0-1.el10",
                        "product_version": "prod-1.0",
                        "testcases": ["suite.tc-1", "suite.tc-2"],
                    },
                    waiver_comment=kwargs.get("waiver_comment"),
                    testcase=kwargs.get("testcase"),
                    testcases=kwargs.get("testcases"),
                )

            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch("rootcoz.main._build_export_context", side_effect=_build_ctx),
                patch(
                    "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient",
                    client_factory,
                ),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params=[
                        ("testcase", "suite.tc-1"),
                        ("testcase", "suite.tc-2"),
                    ],
                )

            assert response.status_code == 200, response.text
            body = response.json()
            assert body["success"] is False
            assert body["waived"] == 1
            rows = [row for row in self._audit_rows() if row["action"] == "export.push"]
            assert rows
            assert rows[0]["outcome"] == "failure"
            details = rows[0]["details"]
            assert details["testcases"] == ["suite.tc-1", "suite.tc-2"]
            assert details["waived_testcases"] == ["suite.tc-1"]
            assert details["failed_testcases"] == ["suite.tc-2"]
            assert details["waiver_ids"] == [201]

    @pytest.mark.parametrize(
        ("testcase_params", "expected_snippet", "expected_audited_testcases"),
        [
            (["suite.tc-1", ""], "testcase", ["suite.tc-1"]),
            (
                ["suite.tc-1", "suite.unknown"],
                "suite.unknown",
                ["suite.tc-1", "suite.unknown"],
            ),
            (
                [f"suite.tc-{i}" for i in range(51)],
                "50",
                [f"suite.tc-{i}" for i in range(50)],
            ),
            (["same"] * 51, "50", ["same"]),
        ],
    )
    def test_multi_testcase_invalid_query_returns_422_before_sso(
        self,
        temp_db_path: Path,
        testcase_params: list[str],
        expected_snippet: str,
        expected_audited_testcases: list[str],
    ) -> None:
        """Blank entry, unknown testcase, or >50 raw/duplicate testcases fail 422 before SSO with bounded audit."""
        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            session = self._operator_session(_session_token_bundle())
            client.cookies.set("rootcoz_session", session)

            async def _build_ctx(**kwargs: Any):
                from rootcoz.exporters.base import ExportContext

                return ExportContext(
                    job_id="job-1",
                    job_name="ci-tier2",
                    build_number="42",
                    jenkins_url="https://jenkins.example.com/job/ci-tier2/42",
                    failures=[{"test_name": "test_a", "error": "boom"}],
                    report_url="https://rootcoz.example.com/results/job-1",
                    pushed_by="operator",
                    reviewed_by={"test_a": "operator"},
                    waiver={
                        "subject_type": "product-build",
                        "subject_identifier": "pkg-1.0-1.el10",
                        "product_version": "prod-1.0",
                        "testcases": ["suite.tc-1"],
                    },
                    testcase=kwargs.get("testcase"),
                    testcases=kwargs.get("testcases"),
                )

            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch("rootcoz.main._build_export_context", side_effect=_build_ctx),
                patch(
                    "rootcoz.main.auth_sso_tokens.resolve_redhat_sso_tokens",
                    new_callable=AsyncMock,
                ) as mock_resolve,
                patch("rootcoz.main._create_exporter") as mock_create,
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params=[("testcase", tc) for tc in testcase_params],
                )

            assert response.status_code == 422, response.text
            assert expected_snippet in response.json()["detail"]
            mock_resolve.assert_not_awaited()
            mock_create.assert_not_called()
            rows = [row for row in self._audit_rows() if row["action"] == "export.push"]
            assert rows
            assert rows[0]["details"]["testcases"] == expected_audited_testcases
            assert len(rows[0]["details"]["testcases"]) <= 50

    def test_single_testcase_query_param_backward_compatible(
        self, temp_db_path: Path
    ) -> None:
        """Single ?testcase=foo preserves testcase and testcases in response and audit."""
        real_client = httpx.AsyncClient

        def waiverdb_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(201, json={"id": 202})

        def client_factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(waiverdb_handler)
            return real_client(**kwargs)

        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):
            self._set_sso_mode(client)
            session = self._operator_session(_session_token_bundle())
            client.cookies.set("rootcoz_session", session)

            async def _build_ctx(**kwargs: Any):
                from rootcoz.exporters.base import ExportContext

                return ExportContext(
                    job_id="job-1",
                    job_name="job",
                    build_number="1",
                    jenkins_url="https://jenkins.example.com/job/1",
                    failures=[
                        {
                            "test_name": "test_a",
                            "error": "boom",
                            "analysis": {
                                "classification": "INFRASTRUCTURE",
                                "details": "flake",
                            },
                        }
                    ],
                    report_url="https://rootcoz.example.com/results/job-1",
                    pushed_by="operator",
                    reviewed_by={"test_a": "operator"},
                    waiver={
                        "subject_type": "product-build",
                        "subject_identifier": "pkg-1.0-1.el10",
                        "product_version": "prod-1.0",
                        "testcases": ["foo"],
                    },
                    testcase=kwargs.get("testcase"),
                    testcases=kwargs.get("testcases"),
                )

            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch("rootcoz.main._build_export_context", side_effect=_build_ctx),
                patch(
                    "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient",
                    client_factory,
                ),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params={"testcase": "foo"},
                )

            assert response.status_code == 200, response.text
            body = response.json()
            assert body["success"] is True
            assert body["waived"] == 1
            assert body["details"]["testcase"] == "foo"
            assert body["details"]["testcases"] == ["foo"]
            rows = [row for row in self._audit_rows() if row["action"] == "export.push"]
            assert rows[0]["details"]["testcase"] == "foo"
            assert rows[0]["details"]["testcases"] == ["foo"]


class TestGreenwaveSsoModeConnectionTest:
    """The admin test button probes as the calling admin in sso mode."""

    def test_admin_key_gets_a_clear_sso_refusal(self, test_client) -> None:
        settings = _greenwave_sso_settings()
        with patch("rootcoz.main.get_settings", return_value=settings):
            response = test_client.post("/api/admin/settings/test/greenwave")

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is False
        assert data["details"]["auth_mode"] == "sso"
        assert "Red Hat SSO browser session" in data["message"]

    def test_configured_audience_exercises_waiverdb_token_exchange(
        self, temp_db_path: Path
    ) -> None:
        """With GREENWAVE_SSO_AUDIENCE set, the probe exercises the exchange."""
        from rootcoz.auth.sso import AuthError

        exchange = AsyncMock(side_effect=AuthError("token_exchange_failed"))
        settings = _greenwave_sso_settings(greenwave_sso_audience="waiverdb")
        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):

            async def _create_admin_session() -> str:
                await storage.create_admin_user("boss")
                return await storage.create_session(
                    "boss",
                    is_admin=True,
                    role="admin",
                    auth_provider="redhat",
                    sso_tokens_enc=encrypt_oauth_tokens(_session_token_bundle()),
                )

            session = asyncio.run(_create_admin_session())
            client.cookies.set("rootcoz_session", session)

            with (
                patch("rootcoz.main.get_settings", return_value=settings),
                patch(
                    "rootcoz.auth.sso.tokens.RedHatSSOProvider"
                    ".exchange_token_for_audience",
                    exchange,
                ),
                TestIntegrationConnectionEndpoints._greenwave_transport_client(
                    lambda request: httpx.Response(200, json={"data": []})
                ),
            ):
                response = client.post("/api/admin/settings/test/greenwave")

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is False
        assert data["details"]["auth_mode"] == "sso"
        assert "WaiverDB" in data["message"]
        assert [call.kwargs["audience"] for call in exchange.await_args_list] == [
            "waiverdb"
        ]

    def test_a_redhat_browser_session_probes_with_the_admins_token(
        self, temp_db_path: Path
    ) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["authorization"] = request.headers.get("Authorization", "")
            return httpx.Response(200, json={"data": []})

        for client in make_app_client(temp_db_path, _SSO_GREENWAVE_ENV):

            async def _create_admin_session() -> str:
                await storage.create_admin_user("boss")
                return await storage.create_session(
                    "boss",
                    is_admin=True,
                    role="admin",
                    auth_provider="redhat",
                    sso_tokens_enc=encrypt_oauth_tokens(_session_token_bundle()),
                )

            session = asyncio.run(_create_admin_session())
            client.cookies.set("rootcoz_session", session)

            with (
                patch(
                    "rootcoz.main.get_settings",
                    return_value=_greenwave_sso_settings(),
                ),
                TestIntegrationConnectionEndpoints._greenwave_transport_client(handler),
            ):
                response = client.post("/api/admin/settings/test/greenwave")

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is True
        assert data["details"]["auth_mode"] == "sso"
        assert seen["url"] == "https://waiverdb.example.com/api/v1.0/waivers/?limit=1"
        assert seen["authorization"] == "Bearer redhat-session-access"
        assert "redhat-session-access" not in json.dumps(data)


class TestGreenwaveConnectionWaiverProbe:
    """Greenwave connection test probes WaiverDB read-only (``/api/v1.0/waivers/?limit=1``)."""

    @staticmethod
    def _settings() -> Settings:
        return Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_api_token=SecretStr("wdb-token"),  # pragma: allowlist secret
            greenwave_auth_mode="bearer",
        )

    def _post(self, test_client, handler, settings: Settings | None = None) -> Any:
        with (
            patch(
                "rootcoz.main.get_settings",
                return_value=settings if settings is not None else self._settings(),
            ),
            TestIntegrationConnectionEndpoints._greenwave_transport_client(handler),
        ):
            return test_client.post("/api/admin/settings/test/greenwave")

    def test_probes_waiverdb_with_configured_credential(self, test_client) -> None:
        seen: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("Authorization", "")))
            return httpx.Response(200, json={"data": []})

        response = self._post(test_client, handler)

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is True
        assert seen == [
            (
                "https://waiverdb.example.com/api/v1.0/waivers/?limit=1",
                "Bearer wdb-token",
            ),
        ]
        assert "WaiverDB at https://waiverdb.example.com/api/v1.0" in data["message"]
        assert "authenticated via bearer" in data["message"]
        assert "wdb-token" not in json.dumps(data)

    def test_none_mode_waiver_probe_does_not_claim_credentials(
        self, test_client
    ) -> None:
        """'none' sends no credential, so the message must not say one was."""
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_auth_mode="none",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        response = self._post(test_client, handler, settings)

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is True
        assert "no authentication configured" in data["message"]
        assert "authenticated via" not in data["message"]

    def test_kerberos_waiver_probe_without_negotiate_does_not_claim_credentials(
        self, test_client
    ) -> None:
        """A 200 with no 401 challenge never exercised the keytab."""
        settings = Settings(
            greenwave_url="https://waiverdb.example.com",
            greenwave_auth_mode="kerberos",
            greenwave_keytab_path="/secrets/rootcoz.keytab",
            greenwave_keytab_principal="rootcoz@EXAMPLE.COM",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        fake = fake_spnego_module(fresh_spnego_record())
        with patch.dict(sys.modules, {"spnego": fake}):
            response = self._post(test_client, handler, settings)

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is True
        assert "did not request Negotiate" in data["message"]
        assert "keytab was not exercised" in data["message"]

    @pytest.mark.parametrize(
        ("failure", "fragment"),
        [
            ("http-401", "HTTP 401"),
            ("http-500", "HTTP 500"),
            # httpx.HTTPError → the shared transport's _IntegrationTestError.
            ("connect-error", "ConnectError"),
            # An unreadable CA/cert file escapes the transport as an OSError.
            ("oserror", "PermissionError"),
        ],
    )
    def test_a_failing_waiverdb_probe_is_never_success(
        self, test_client, failure: str, fragment: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if failure == "connect-error":
                raise httpx.ConnectError("nodename nor servname provided")
            if failure == "oserror":
                raise PermissionError(13, "Permission denied")
            return httpx.Response(int(failure.removeprefix("http-")), json={})

        response = self._post(test_client, handler)

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is False
        assert data["details"]["auth_mode"] == "bearer"
        assert "WaiverDB connection failed" in data["message"]
        assert fragment in data["message"]
        assert "unexpected" not in data["message"]


class TestGetResultChildMetadata:
    """Tests for child_metadata attachment on GET /results/{job_id}."""

    def test_get_result_child_metadata_declared_nested_and_omits_labels_only(
        self, temp_db_path: Path
    ) -> None:
        async def _seed() -> None:
            await storage.set_job_metadata(
                "parent-pipeline", version="4.20", team="core"
            )
            await storage.set_job_metadata(
                "child-storage", version="4.21", team="storage"
            )
            await storage.set_job_metadata("child-labels-only", labels=["smoke"])
            await storage.set_job_metadata(
                "child-whitespace", team="   ", tier=None, version=None
            )
            await storage.set_job_metadata(
                "child-invisible", team="\u200b\t", tier=None, version=None
            )
            await storage.set_job_metadata("nested-net", version="4.22", team="net")
            await storage.save_result(
                job_id="job-child-meta",
                jenkins_url="https://jenkins.example.com/job/parent-pipeline/10/",
                status="completed",
                result={
                    "job_name": "parent-pipeline",
                    "build_number": 10,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-storage",
                            "build_number": 5,
                            "failures": [],
                            "failed_children": [
                                {
                                    "job_name": "nested-net",
                                    "build_number": 8,
                                    "failures": [],
                                }
                            ],
                        },
                        {
                            "job_name": "child-labels-only",
                            "build_number": 6,
                            "failures": [],
                        },
                        {
                            "job_name": "child-whitespace",
                            "build_number": 7,
                            "failures": [],
                        },
                        {
                            "job_name": "child-invisible",
                            "build_number": 9,
                            "failures": [],
                        },
                        {
                            "job_name": "parent-pipeline",
                            "build_number": 11,
                            "failures": [],
                        },
                    ],
                },
            )

        for client in make_app_client(temp_db_path):
            admin_login(client)
            asyncio.run(_seed())
            with (
                patch(
                    "rootcoz.main.storage.get_job_metadata_bulk",
                    wraps=storage.get_job_metadata_bulk,
                ) as spy_bulk,
                patch(
                    "rootcoz.main.storage.get_effective_result_metadata",
                    wraps=storage.get_effective_result_metadata,
                ) as spy_effective,
                patch(
                    "rootcoz.main.storage.get_job_metadata",
                    wraps=storage.get_job_metadata,
                ) as spy_single,
            ):
                resp = client.get("/results/job-child-meta")
            assert resp.status_code == 200
            spy_bulk.assert_awaited_once_with(
                [
                    "child-storage",
                    "nested-net",
                    "child-labels-only",
                    "child-whitespace",
                    "child-invisible",
                ]
            )
            # Effective per-analysis lookup is only used for the parent job, never N+1 for children.
            spy_effective.assert_awaited_once_with("job-child-meta", "parent-pipeline")
            spy_single.assert_not_awaited()

            body = resp.json()
            assert body["metadata"]["version"] == "4.20"
            assert body["metadata"]["team"] == "core"
            assert set(body["child_metadata"].keys()) == {"child-storage", "nested-net"}
            assert body["child_metadata"]["child-storage"]["version"] == "4.21"
            assert body["child_metadata"]["child-storage"]["team"] == "storage"
            assert body["child_metadata"]["nested-net"]["version"] == "4.22"
            assert body["child_metadata"]["nested-net"]["team"] == "net"
            assert "child-labels-only" not in body["child_metadata"]
            assert "child-whitespace" not in body["child_metadata"]
            assert "child-invisible" not in body["child_metadata"]
            assert "parent-pipeline" not in body["child_metadata"]

            with patch(
                "rootcoz.main.storage.get_job_metadata_bulk",
                wraps=storage.get_job_metadata_bulk,
            ) as spy_sparse_include:
                sparse = client.get(
                    "/results/job-child-meta",
                    params={"fields": "metadata,child_metadata"},
                )
            assert sparse.status_code == 200
            spy_sparse_include.assert_awaited_once()
            sparse_body = sparse.json()
            assert set(sparse_body.keys()) == {"metadata", "child_metadata"}
            assert sparse_body["child_metadata"] == body["child_metadata"]

            # Sparse request excluding child_metadata skips the bulk query entirely.
            with patch(
                "rootcoz.main.storage.get_job_metadata_bulk",
                wraps=storage.get_job_metadata_bulk,
            ) as spy_sparse_exclude:
                sparse_status = client.get(
                    "/results/job-child-meta",
                    params={"fields": "status"},
                )
            assert sparse_status.status_code == 200
            assert sparse_status.json() == {"status": "completed"}
            spy_sparse_exclude.assert_not_awaited()

    def test_get_result_child_metadata_handles_storage_error_and_no_children(
        self, temp_db_path: Path
    ) -> None:
        async def _seed() -> None:
            await storage.save_result(
                job_id="job-no-children",
                jenkins_url="https://jenkins.example.com/job/solo/1/",
                status="completed",
                result={"job_name": "solo", "build_number": 1, "failures": []},
            )
            await storage.save_result(
                job_id="job-child-err",
                jenkins_url="https://jenkins.example.com/job/pipe/2/",
                status="completed",
                result={
                    "job_name": "pipe",
                    "build_number": 2,
                    "failures": [],
                    "child_job_analyses": [
                        {"job_name": "child-boom", "build_number": 1, "failures": []},
                        {"job_name": "child-ok", "build_number": 2, "failures": []},
                    ],
                },
            )

        for client in make_app_client(temp_db_path):
            admin_login(client)
            asyncio.run(_seed())

            with patch(
                "rootcoz.main.storage.get_job_metadata_bulk",
                wraps=storage.get_job_metadata_bulk,
            ) as spy_no_children:
                solo_resp = client.get("/results/job-no-children")
            assert solo_resp.status_code == 200
            assert solo_resp.json()["child_metadata"] == {}
            spy_no_children.assert_not_awaited()

            with patch(
                "rootcoz.main.storage.get_job_metadata_bulk",
                new=AsyncMock(side_effect=RuntimeError("transient db error")),
            ) as mock_bulk_err:
                err_resp = client.get("/results/job-child-err")
            assert err_resp.status_code == 200
            assert err_resp.json()["child_metadata"] == {}
            mock_bulk_err.assert_awaited_once_with(["child-boom", "child-ok"])

    def test_whitespace_child_metadata_falls_back_to_parent(
        self, temp_db_path: Path
    ) -> None:
        from rootcoz.main import _resolve_effective_job_metadata

        async def _run() -> dict[str, Any]:
            await storage.set_job_metadata(
                "parent-pipeline", team="core", version="4.20"
            )
            await storage.set_job_metadata(
                "child-whitespace", team="   ", tier=None, version=None
            )
            return await _resolve_effective_job_metadata(
                "child-whitespace", "parent-pipeline"
            )

        for _client in make_app_client(temp_db_path):
            effective = asyncio.run(_run())
            assert effective["job_name"] == "parent-pipeline"
            assert effective["team"] == "core"
            assert effective["version"] == "4.20"

    def test_collect_child_job_names_iterative_deep_and_cyclic(self) -> None:
        from rootcoz.main import _collect_child_job_names

        depth = sys.getrecursionlimit() + 200
        root: dict[str, Any] = {"job_name": "child-0", "failed_children": []}
        curr = root
        for idx in range(1, depth):
            nxt: dict[str, Any] = {"job_name": f"child-{idx}", "failed_children": []}
            curr["failed_children"].append(nxt)
            curr = nxt
        # Close a cycle back to the root node and add a sibling branch.
        curr["failed_children"].append(root)
        sibling = {"job_name": "sibling-child", "failed_children": []}

        names = _collect_child_job_names([root, sibling])
        assert len(names) == depth + 1
        assert names[0] == "child-0"
        assert names[depth - 1] == f"child-{depth - 1}"
        assert names[-1] == "sibling-child"

    def test_get_result_waiver_and_sparse_fields(self, temp_db_path: Path) -> None:
        """GET /results/{job_id} returns persisted waiver metadata and supports ?fields=waiver."""
        waiver_data = {
            "subject_type": "koji_build",
            "subject_identifier": "pkg-1.2.3-1.el9",
            "product_version": "rhel-9",
            "testcases": ["suite.tc-a", "suite.tc-b"],
        }

        async def _seed() -> None:
            await storage.save_result(
                job_id="job-with-waiver",
                jenkins_url="https://jenkins.example.com/job/ci-pipe/1/",
                status="completed",
                result={
                    "job_name": "ci-pipe",
                    "build_number": 1,
                    "failures": [],
                },
                waiver=waiver_data,
            )

        for client in make_app_client(temp_db_path):
            admin_login(client)
            asyncio.run(_seed())

            resp = client.get("/results/job-with-waiver")
            assert resp.status_code == 200
            body = resp.json()
            assert body["waiver"] == waiver_data
            assert "greenwave_tag_vars" not in body

            sparse_inc = client.get(
                "/results/job-with-waiver",
                params={"fields": "status,waiver"},
            )
            assert sparse_inc.status_code == 200
            assert sparse_inc.json() == {
                "status": "completed",
                "waiver": waiver_data,
            }

            sparse_exc = client.get(
                "/results/job-with-waiver", params={"fields": "status"}
            )
            assert sparse_exc.status_code == 200
            assert sparse_exc.json() == {"status": "completed"}

            bad_field = client.get(
                "/results/job-with-waiver", params={"fields": "greenwave_tag_vars"}
            )
            assert bad_field.status_code == 400

    def test_child_metadata_falls_back_to_metadata_rules_in_get_result_and_export_context(
        self, temp_db_path: Path, tmp_path: Path
    ) -> None:
        """Children without a declared DB row fall back to metadata-rules.yaml; DB row still wins."""
        from rootcoz.main import _build_export_context

        rules_file = tmp_path / "metadata-rules.yaml"
        rules_file.write_text(
            "metadata_rules:\n"
            "  - pattern: '*storage-tier1*'\n"
            "    team: storage-platform\n"
            "    tier: '1'\n"
            "    version: '4.22'\n"
            "  - pattern: '*db-override*'\n"
            "    team: rule-team\n"
            "    tier: '9'\n"
            "  - pattern: '*labels-only-rule*'\n"
            "    labels:\n"
            "      - smoke\n",
            encoding="utf-8",
        )
        result_payload: dict[str, Any] = {
            "job_name": "parent-ci-pipeline",
            "build_number": 42,
            "tags": ["maya", "v4.22.14.rhel9-1"],
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "child-storage-tier1",
                    "build_number": 7,
                    "failures": [],
                },
                {
                    "job_name": "child-db-override",
                    "build_number": 8,
                    "failures": [],
                },
                {
                    "job_name": "child-labels-only-rule",
                    "build_number": 9,
                    "failures": [],
                },
            ],
        }

        async def _seed() -> None:
            await storage.set_job_metadata(
                "parent-ci-pipeline", team="core-parent", tier="0", version="4.22"
            )
            await storage.set_job_metadata(
                "child-db-override", team="db-team", tier="2", version="4.23"
            )
            await storage.save_result(
                job_id="job-rules-child",
                jenkins_url="https://jenkins.example.com/job/parent-ci-pipeline/42/",
                status="completed",
                result=result_payload,
            )

        env = {"METADATA_RULES_FILE": str(rules_file)}
        for client in make_app_client(temp_db_path, env):
            admin_login(client)
            asyncio.run(_seed())

            resp = client.get("/results/job-rules-child")
            assert resp.status_code == 200
            cm = resp.json()["child_metadata"]
            # Rule fallback for child with no DB row
            assert cm["child-storage-tier1"]["job_name"] == "child-storage-tier1"
            assert cm["child-storage-tier1"]["team"] == "storage-platform"
            assert cm["child-storage-tier1"]["tier"] == "1"
            assert cm["child-storage-tier1"]["version"] == "4.22"
            # Declared DB row takes precedence over metadata rules
            assert cm["child-db-override"]["team"] == "db-team"
            assert cm["child-db-override"]["tier"] == "2"
            # Labels-only rule (no team/tier/version) is omitted
            assert "child-labels-only-rule" not in cm

            # _build_export_context resolves rule-backed child metadata AND preserves root tags
            settings = get_settings()
            child_ctx = asyncio.run(
                _build_export_context(
                    job_id="job-rules-child",
                    result_data=result_payload,
                    settings=settings,
                    child_job_name="child-storage-tier1",
                    child_build_number=7,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                    fetch_effective_classifications=False,
                )
            )
            assert child_ctx.job_metadata["team"] == "storage-platform"
            assert child_ctx.job_metadata["tier"] == "1"
            assert child_ctx.tags == ["maya", "v4.22.14.rhel9-1"]

            # Declared DB row still wins over rules in _build_export_context
            override_ctx = asyncio.run(
                _build_export_context(
                    job_id="job-rules-child",
                    result_data=result_payload,
                    settings=settings,
                    child_job_name="child-db-override",
                    child_build_number=8,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                    fetch_effective_classifications=False,
                )
            )
            assert override_ctx.job_metadata["team"] == "db-team"

            # Unmatched / labels-only child falls back to parent metadata
            parent_fallback_ctx = asyncio.run(
                _build_export_context(
                    job_id="job-rules-child",
                    result_data=result_payload,
                    settings=settings,
                    child_job_name="child-labels-only-rule",
                    child_build_number=9,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                    fetch_effective_classifications=False,
                )
            )
            assert parent_fallback_ctx.job_metadata["team"] == "core-parent"

    def test_get_result_child_metadata_falls_back_to_rules_on_db_error_and_parent_stays_db_only(
        self, temp_db_path: Path, tmp_path: Path
    ) -> None:
        """Transient DB error still falls back to metadata-rules.yaml for children; parent uses DB only."""
        from rootcoz.main import _build_export_context, _resolve_effective_job_metadata

        rules_file = tmp_path / "metadata-rules.yaml"
        rules_file.write_text(
            "metadata_rules:\n"
            "  - pattern: '*storage-tier1*'\n"
            "    team: storage-platform\n"
            "    tier: '1'\n"
            "    version: '4.22'\n"
            "  - pattern: '*root-only-rule*'\n"
            "    team: rule-parent-team\n"
            "    tier: '2'\n"
            "    version: '4.22'\n",
            encoding="utf-8",
        )
        result_payload: dict[str, Any] = {
            "job_name": "parent-root-only-rule",
            "build_number": 10,
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "child-storage-tier1",
                    "build_number": 3,
                    "failures": [],
                }
            ],
        }

        async def _seed() -> None:
            await storage.save_result(
                job_id="job-db-err-rules",
                jenkins_url="https://jenkins.example.com/job/parent-root-only-rule/10/",
                status="completed",
                result=result_payload,
            )

        env = {"METADATA_RULES_FILE": str(rules_file)}
        for client in make_app_client(temp_db_path, env):
            admin_login(client)
            asyncio.run(_seed())

            # Transient DB failure during child metadata bulk lookup still resolves via metadata-rules.yaml.
            with patch(
                "rootcoz.main.storage.get_job_metadata_bulk",
                new=AsyncMock(side_effect=RuntimeError("transient db error")),
            ) as mock_bulk_err:
                resp = client.get("/results/job-db-err-rules")
            assert resp.status_code == 200
            body = resp.json()
            mock_bulk_err.assert_awaited_once_with(["child-storage-tier1"])
            assert body["metadata"] is None
            assert body["child_metadata"]["child-storage-tier1"]["team"] == (
                "storage-platform"
            )
            assert body["child_metadata"]["child-storage-tier1"]["tier"] == "1"
            assert body["child_metadata"]["child-storage-tier1"]["version"] == "4.22"

            # Parent job stays DB-only in _resolve_effective_job_metadata and _build_export_context
            # (1:1 aligned with GET /results/{job_id} metadata=None).
            settings = get_settings()
            assert (
                asyncio.run(
                    _resolve_effective_job_metadata(
                        None, "parent-root-only-rule", settings=settings
                    )
                )
                == {}
            )
            root_ctx = asyncio.run(
                _build_export_context(
                    job_id="job-db-err-rules",
                    result_data=result_payload,
                    settings=settings,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                    fetch_effective_classifications=False,
                )
            )
            assert root_ctx.job_metadata == {}

            # Child push still resolves from metadata-rules.yaml when DB lookup raises.
            with patch(
                "rootcoz.main.storage.get_job_metadata",
                new=AsyncMock(side_effect=RuntimeError("transient db error")),
            ):
                child_ctx = asyncio.run(
                    _build_export_context(
                        job_id="job-db-err-rules",
                        result_data=result_payload,
                        settings=settings,
                        child_job_name="child-storage-tier1",
                        child_build_number=3,
                        fetch_history=False,
                        fetch_tracked_in_links=False,
                        fetch_effective_classifications=False,
                    )
                )
            assert child_ctx.job_metadata["team"] == "storage-platform"
            assert child_ctx.job_metadata["tier"] == "1"

    def test_waiver_config_end_to_end_analyze_submit_capabilities_and_push(
        self, temp_db_path: Path
    ) -> None:
        """End-to-end WaiverConfig persistence on /analyze & /submit, capabilities, and WaiverDB push."""
        from rootcoz.config import DEFAULT_GREENWAVE_WAIVER_COMMENT
        from rootcoz.storage import AI_SYSTEM_USERNAME

        waiver_input = {
            "subject_type": "  koji_build  ",
            "subject_identifier": "  pkg-2.0-1.el9 ",
            "product_version": "rhel-9",
            "testcases": ["suite.tc-1", "suite.tc-2", "suite.tc-1"],
        }
        expected_waiver = {
            "subject_type": "koji_build",
            "subject_identifier": "pkg-2.0-1.el9",
            "product_version": "rhel-9",
            "testcases": ["suite.tc-1", "suite.tc-2"],
        }
        env = {
            "AI_PROVIDER": "claude",
            "AI_MODEL": "claude-sonnet-4-6",
            "GREENWAVE_URL": "https://waiverdb.example.com",
            "GREENWAVE_API_TOKEN": "gw-tok",  # pragma: allowlist secret
        }

        for client in make_app_client(temp_db_path, env):
            admin_login(client)

            # 1. Capabilities exposes greenwave_default_waiver_comment and omits removed fields
            caps = client.get("/api/capabilities").json()
            assert (
                caps["greenwave_default_waiver_comment"]
                == DEFAULT_GREENWAVE_WAIVER_COMMENT
            )
            assert caps["ai_system_username"] == AI_SYSTEM_USERNAME
            assert "greenwave_policy_configured" not in caps
            assert "greenwave_defaults" not in caps

            # Removed policy & suggestion endpoints are gone (404)
            assert client.get("/api/admin/greenwave/policies").status_code == 404
            assert (
                client.get("/api/results/any-job/greenwave-suggestions").status_code
                == 404
            )

            # 2. Invalid / incomplete waiver payloads rejected with HTTP 422
            raw_failures = [{"test_name": "test_a", "error": "boom"}]
            for bad_waiver in (
                {
                    "subject_type": "",
                    "subject_identifier": "s",
                    "product_version": "p",
                    "testcases": ["t"],
                },
                {
                    "subject_type": "koji",
                    "subject_identifier": "s",
                    "product_version": "p",
                    "testcases": [],
                },
                {
                    "subject_type": "koji",
                    "subject_identifier": "s",
                    "product_version": "p",
                    "testcases": ["ok", "  "],
                },
                {
                    "subject_type": "koji",
                    "subject_identifier": "s",
                    "product_version": "p",
                    "testcases": [f"t-{i}" for i in range(51)],
                },
                {
                    "subject_type": "koji",
                    "subject_identifier": "s",
                    "product_version": "p",
                    "testcases": ["x" * 513],
                },
                {
                    "subject_type": "a" * 257,
                    "subject_identifier": "s",
                    "product_version": "p",
                    "testcases": ["t"],
                },
                {
                    "subject_type": "koji",
                    "subject_identifier": "a" * 513,
                    "product_version": "p",
                    "testcases": ["t"],
                },
                {
                    "subject_type": "koji",
                    "subject_identifier": "s",
                    "product_version": "a" * 257,
                    "testcases": ["t"],
                },
            ):
                bad_resp = client.post(
                    "/analyze",
                    json={
                        "type": "raw",
                        "failures": raw_failures,
                        "waiver": bad_waiver,
                    },
                )
                assert bad_resp.status_code == 422, bad_waiver

            # 3. POST /analyze and POST /submit accept waiver, persist in SQLite, return on GET /results/{job_id}
            with (
                patch(
                    "rootcoz.main._resolve_ai_config_allow_defer",
                    new_callable=AsyncMock,
                    return_value=("claude", "claude-sonnet-4-6"),
                ),
                patch(
                    "rootcoz.main._spawn_background",
                    side_effect=lambda coro: (coro.close(), MagicMock())[1],
                ),
            ):
                analyze_resp = client.post(
                    "/analyze",
                    json={
                        "type": "raw",
                        "failures": raw_failures,
                        "waiver": waiver_input,
                    },
                )
                assert analyze_resp.status_code == 202, analyze_resp.text
                analyze_job_id = analyze_resp.json()["job_id"]

                submit_resp = client.post(
                    "/submit",
                    json={
                        "type": "raw",
                        "failures": raw_failures,
                        "waiver": waiver_input,
                    },
                )
                assert submit_resp.status_code == 202, submit_resp.text
                submit_job_id = submit_resp.json()["job_id"]

            assert (
                client.get(f"/results/{analyze_job_id}").json()["waiver"]
                == expected_waiver
            )
            assert (
                client.get(f"/results/{submit_job_id}").json()["waiver"]
                == expected_waiver
            )

            # 4. In-place analyze of submitted job preserves waiver
            async def _finish_submit(
                submit_job_id=submit_job_id, raw_failures=raw_failures
            ) -> None:
                await storage.save_result(
                    submit_job_id,
                    "",
                    "completed",
                    {
                        "job_name": "raw-job",
                        "analysis_state": "submitted",
                        "request_params": {
                            "analysis_type": "raw",
                            "failures": raw_failures,
                        },
                        "failures": [],
                    },
                )

            asyncio.run(_finish_submit())
            with (
                patch(
                    "rootcoz.main._resolve_ai_config_allow_defer",
                    new_callable=AsyncMock,
                    return_value=("claude", "claude-sonnet-4-6"),
                ),
                patch(
                    "rootcoz.main._spawn_background",
                    side_effect=lambda coro: (coro.close(), MagicMock())[1],
                ),
            ):
                inplace_resp = client.post(f"/results/{submit_job_id}/analyze")
            assert inplace_resp.status_code == 202, inplace_resp.text
            assert (
                client.get(f"/results/{submit_job_id}").json()["waiver"]
                == expected_waiver
            )

            # 4b. Background save_result omitting waiver preserves stored waiver_json,
            # while explicit waiver=None clears it; explicit waiver: null on in-place
            # analyze and /re-analyze clears waiver_json while omitting preserves it.
            async def _test_storage_waiver_sentinel(
                submit_job_id=submit_job_id, raw_failures=raw_failures
            ) -> None:
                await storage.save_result(
                    submit_job_id,
                    "",
                    "completed",
                    {
                        "job_name": "raw-job",
                        "analysis_state": "submitted",
                        "request_params": {
                            "analysis_type": "raw",
                            "failures": raw_failures,
                        },
                        "failures": [],
                    },
                )
                kept = await storage.get_result(submit_job_id)
                assert kept is not None and kept["waiver"] == expected_waiver

                await storage.save_result(
                    submit_job_id,
                    "",
                    "completed",
                    {
                        "job_name": "raw-job",
                        "analysis_state": "submitted",
                        "request_params": {
                            "analysis_type": "raw",
                            "failures": raw_failures,
                        },
                        "failures": [],
                    },
                    waiver=None,
                )
                cleared = await storage.get_result(submit_job_id)
                assert cleared is not None and cleared["waiver"] is None

                # Restore waiver so we can test explicit waiver: null via API
                await storage.save_result(
                    submit_job_id,
                    "",
                    "completed",
                    {
                        "job_name": "raw-job",
                        "analysis_state": "submitted",
                        "request_params": {
                            "analysis_type": "raw",
                            "failures": raw_failures,
                        },
                        "failures": [],
                    },
                    waiver=expected_waiver,
                )

            asyncio.run(_test_storage_waiver_sentinel())
            with (
                patch(
                    "rootcoz.main._resolve_ai_config_allow_defer",
                    new_callable=AsyncMock,
                    return_value=("claude", "claude-sonnet-4-6"),
                ),
                patch(
                    "rootcoz.main._spawn_background",
                    side_effect=lambda coro: (coro.close(), MagicMock())[1],
                ),
            ):
                clear_resp = client.post(
                    f"/results/{submit_job_id}/analyze",
                    json={"waiver": None},
                )
                reanalyze_keep = client.post(f"/re-analyze/{analyze_job_id}", json={})
                reanalyze_clear = client.post(
                    f"/re-analyze/{analyze_job_id}", json={"waiver": None}
                )
            assert clear_resp.status_code == 202, clear_resp.text
            assert client.get(f"/results/{submit_job_id}").json().get("waiver") is None
            assert reanalyze_keep.status_code == 202, reanalyze_keep.text
            assert (
                client.get(f"/results/{reanalyze_keep.json()['job_id']}").json()[
                    "waiver"
                ]
                == expected_waiver
            )
            assert reanalyze_clear.status_code == 202, reanalyze_clear.text
            assert (
                client.get(f"/results/{reanalyze_clear.json()['job_id']}")
                .json()
                .get("waiver")
                is None
            )

            # 5. Seed a reviewed completed job WITH waiver and one WITHOUT waiver for live push tests
            async def _seed_push_jobs() -> None:
                result_payload = {
                    "job_name": "gating-job",
                    "build_number": 9,
                    "failures": [
                        {
                            "test_name": "test_x",
                            "error": "boom",
                            "analysis": {
                                "classification": "INFRASTRUCTURE",
                                "details": "flake",
                            },
                        }
                    ],
                }
                await storage.save_result(
                    "job-push-waiver",
                    "https://jenkins.example.com/job/gating-job/9/",
                    "completed",
                    result_payload,
                    waiver=expected_waiver,
                )
                await storage.set_reviewed(
                    "job-push-waiver", "test_x", True, username="alice"
                )
                await storage.save_result(
                    "job-push-no-waiver",
                    "https://jenkins.example.com/job/gating-job/10/",
                    "completed",
                    result_payload,
                )
                await storage.set_reviewed(
                    "job-push-no-waiver", "test_x", True, username="alice"
                )

            asyncio.run(_seed_push_jobs())

            # Configure auth_mode=bearer WITHOUT enabling enable_greenwave -> 400!
            assert (
                client.put(
                    "/api/admin/settings",
                    json={"settings": {"greenwave_auth_mode": "bearer"}},
                ).status_code
                == 200
            )
            disabled_push = client.post("/results/job-push-waiver/push/greenwave")
            assert disabled_push.status_code == 400
            assert "disabled" in disabled_push.json()["detail"].lower()

            # Enable enable_greenwave=true
            assert (
                client.put(
                    "/api/admin/settings",
                    json={"settings": {"enable_greenwave": True}},
                ).status_code
                == 200
            )

            # Job with no waiver -> 422
            no_waiver_push = client.post("/results/job-push-no-waiver/push/greenwave")
            assert no_waiver_push.status_code == 422
            assert "This job has no waiver metadata" in no_waiver_push.json()["detail"]

            # Unknown testcase -> 422
            bad_tc_push = client.post(
                "/results/job-push-waiver/push/greenwave",
                params={"testcase": "suite.nonexistent"},
            )
            assert bad_tc_push.status_code == 422
            assert "suite.nonexistent" in bad_tc_push.json()["detail"]

            # Default comment + all waiver testcases submitted when params omitted
            seen_payloads: list[dict[str, Any]] = []
            next_id = iter([501, 502, 503, 504, 505])
            real_client = httpx.AsyncClient

            def _handler(
                request: httpx.Request,
                seen_payloads=seen_payloads,
                next_id=next_id,
            ) -> httpx.Response:
                body = json.loads(request.content.decode())
                seen_payloads.append(body)
                if body["testcase"] == "suite.tc-2" and body["comment"].endswith(
                    "\npartial-fail"
                ):
                    return httpx.Response(500, text="boom", request=request)
                return httpx.Response(201, json={"id": next(next_id)})

            def _factory(
                *, real_client=real_client, **kwargs: Any
            ) -> httpx.AsyncClient:
                kwargs["transport"] = httpx.MockTransport(_handler)
                return real_client(**kwargs)

            with patch(
                "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", _factory
            ):
                ok_default = client.post("/results/job-push-waiver/push/greenwave")
                assert ok_default.status_code == 200, ok_default.text
                assert ok_default.json()["success"] is True
                assert ok_default.json()["waived"] == 2
                assert [p["testcase"] for p in seen_payloads] == [
                    "suite.tc-1",
                    "suite.tc-2",
                ]
                assert (
                    seen_payloads[0]["comment"]
                    == "Reviewed by: alice.\nWaived by: admin.\nGenerated by RootCoz (AI)."
                )
                assert seen_payloads[0]["subject_type"] == "koji_build"
                assert seen_payloads[0]["subject_identifier"] == "pkg-2.0-1.el9"
                assert seen_payloads[0]["product_version"] == "rhel-9"

                # User waiver_comment is appended on a new line after the admin comment
                seen_payloads.clear()
                ok_custom = client.post(
                    "/results/job-push-waiver/push/greenwave",
                    params={
                        "testcase": "suite.tc-1",
                        "waiver_comment": "Tracked in PROJ-123",
                    },
                )
                assert ok_custom.status_code == 200
                assert len(seen_payloads) == 1
                assert seen_payloads[0]["testcase"] == "suite.tc-1"
                assert seen_payloads[0]["comment"] == (
                    "Reviewed by: alice.\nWaived by: admin.\n"
                    "Generated by RootCoz (AI).\nTracked in PROJ-123"
                )

                # Custom admin template + user waiver_comment renders template and appends note
                assert (
                    client.put(
                        "/api/admin/settings",
                        json={
                            "settings": {
                                "greenwave_default_waiver_comment": (
                                    "Admin reviewed by {reviewed_by}; waived by {waived_by}."
                                )
                            }
                        },
                    ).status_code
                    == 200
                )
                seen_payloads.clear()
                ok_custom_tpl = client.post(
                    "/results/job-push-waiver/push/greenwave",
                    params={
                        "testcase": "suite.tc-1",
                        "waiver_comment": "Tracked in PROJ-123",
                    },
                )
                assert ok_custom_tpl.status_code == 200
                assert len(seen_payloads) == 1
                assert seen_payloads[0]["comment"] == (
                    "Admin reviewed by alice; waived by admin.\nTracked in PROJ-123"
                )

                # Multi-testcase partial failure
                seen_payloads.clear()
                partial = client.post(
                    "/results/job-push-waiver/push/greenwave",
                    params={"waiver_comment": "partial-fail"},
                )
                assert partial.status_code == 200
                p_body = partial.json()
                assert p_body["success"] is False
                assert p_body["waived"] == 1
                assert p_body["details"]["waived_testcases"] == ["suite.tc-1"]
                assert p_body["details"]["failed_testcases"] == ["suite.tc-2"]


class TestGreenwaveStatusEndpoint:
    """Tests for GET /api/results/{job_id}/greenwave-status."""

    def test_greenwave_status_full_lifecycle(self, temp_db_path) -> None:
        from rootcoz import storage

        waiver = {
            "subject_type": "koji_build",
            "subject_identifier": "pkg-2.0-1.el9",
            "product_version": "rhel-9",
            "testcases": [
                "suite.tc-waived",
                "suite.tc-unwaived",
                "suite.tc-un_waived",
                "suite.tc-page2",
            ],
        }
        env = {
            "GREENWAVE_URL": "https://waiverdb.example.com",
            "GREENWAVE_API_TOKEN": "gw-status-tok",  # pragma: allowlist secret
            "SSO_REDHAT_ISSUER": "https://sso.redhat.example.com/auth/realms/redhat",
            "SSO_REDHAT_CLIENT_ID": "rootcoz-sso",
            "SSO_REDHAT_CLIENT_SECRET": "sso-secret",  # pragma: allowlist secret
        }
        seen_urls: list[str] = []
        sso_auth_headers: list[str] = []
        real_client = httpx.AsyncClient
        leaked_pw = "gw-secret-pass"
        bad_url = "https://" + "u:" + leaked_pw + "@waiverdb.example.com/api"

        def _paginated_handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            if len(seen_urls) == 1:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": 101,
                                "testcase": "suite.tc-waived",
                                "subject_type": "koji_build",
                                "subject_identifier": "pkg-2.0-1.el9",
                                "product_version": "rhel-9",
                                "waived": True,
                                "username": "alice",
                                "timestamp": "2026-04-10T10:00:00",
                                "comment": "Approved flake",
                            },
                            {
                                "id": 201,
                                "testcase": "suite.tc-un_waived",
                                "subject_type": "koji_build",
                                "subject_identifier": "pkg-2.0-1.el9",
                                "product_version": "rhel-9",
                                "waived": True,
                                "username": "alice",
                                "timestamp": "2026-04-10T10:00:00",
                                "comment": "Initial waive",
                            },
                            {
                                "id": 202,
                                "testcase": "suite.tc-un_waived",
                                "subject_type": "koji_build",
                                "subject_identifier": "pkg-2.0-1.el9",
                                "product_version": "rhel-9",
                                "waived": False,
                                "username": "bob",
                                "timestamp": "2026-04-10T11:00:00",
                                "comment": "Un-waived",
                            },
                        ],
                        "next": "https://waiverdb.example.com/api/v1.0/waivers/?page=2&limit=100",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": 301,
                            "testcase": "suite.tc-page2",
                            "subject_type": "koji_build",
                            "subject_identifier": "pkg-2.0-1.el9",
                            "product_version": "rhel-9",
                            "waived": True,
                            "username": "carol",
                            "timestamp": "2026-04-10T12:00:00",
                            "comment": "Page 2 waiver",
                        }
                    ],
                    # Cross-origin next must be ignored
                    "next": "https://attacker.invalid/api/v1.0/waivers/?page=3",
                },
            )

        def _factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(_paginated_handler)
            return real_client(**kwargs)

        def _fail_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(
                f"connect error {bad_url}",
                request=request,
            )

        def _fail_factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(_fail_handler)
            return real_client(**kwargs)

        def _sso_handler(request: httpx.Request) -> httpx.Response:
            sso_auth_headers.append(request.headers.get("Authorization", ""))
            return httpx.Response(200, json={"data": [], "next": None})

        def _sso_factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(_sso_handler)
            return real_client(**kwargs)

        for client in make_app_client(temp_db_path, env):
            # Anonymous caller is rejected
            assert client.get("/api/results/job-w/greenwave-status").status_code == 401

            admin_login(client)

            async def _seed() -> None:
                await storage.save_result(
                    "job-w",
                    "https://jenkins.example.com/job/gating/1/",
                    "completed",
                    {"job_name": "gating", "failures": []},
                    waiver=waiver,
                )
                await storage.save_result(
                    "job-no-w",
                    "https://jenkins.example.com/job/gating/2/",
                    "completed",
                    {"job_name": "gating", "failures": []},
                )

            asyncio.run(_seed())

            # 404 when job does not exist
            assert (
                client.get("/api/results/does-not-exist/greenwave-status").status_code
                == 404
            )

            # 400 when Greenwave integration is disabled
            assert (
                client.put(
                    "/api/admin/settings",
                    json={"settings": {"greenwave_auth_mode": "bearer"}},
                ).status_code
                == 200
            )
            disabled = client.get("/api/results/job-w/greenwave-status")
            assert disabled.status_code == 400
            assert "disabled" in disabled.json()["detail"].lower()

            # Enable Greenwave
            assert (
                client.put(
                    "/api/admin/settings",
                    json={"settings": {"enable_greenwave": True}},
                ).status_code
                == 200
            )

            # 422 when job has no waiver metadata
            no_w = client.get("/api/results/job-no-w/greenwave-status")
            assert no_w.status_code == 422
            assert "This job has no waiver metadata" in no_w.json()["detail"]

            # 200 with waived, unwaived, un-waived (waived:false newer), same-origin pagination,
            # and cross-origin `next` ignored
            seen_urls.clear()
            with patch(
                "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", _factory
            ):
                resp = client.get("/api/results/job-w/greenwave-status")

            assert resp.status_code == 200, resp.text
            assert len(seen_urls) == 2
            assert resp.json() == {
                "job_id": "job-w",
                "subject_type": "koji_build",
                "subject_identifier": "pkg-2.0-1.el9",
                "product_version": "rhel-9",
                "testcases": [
                    {
                        "testcase": "suite.tc-waived",
                        "waived": True,
                        "waiver_id": 101,
                        "username": "alice",
                        "timestamp": "2026-04-10T10:00:00",
                        "comment": "Approved flake",
                    },
                    {
                        "testcase": "suite.tc-unwaived",
                        "waived": False,
                        "waiver_id": None,
                        "username": None,
                        "timestamp": None,
                        "comment": None,
                    },
                    {
                        "testcase": "suite.tc-un_waived",
                        "waived": False,
                        "waiver_id": None,
                        "username": None,
                        "timestamp": None,
                        "comment": None,
                    },
                    {
                        "testcase": "suite.tc-page2",
                        "waived": True,
                        "waiver_id": 301,
                        "username": "carol",
                        "timestamp": "2026-04-10T12:00:00",
                        "comment": "Page 2 waiver",
                    },
                ],
            }

            # 502 on WaiverDB failure with sanitized message (never leaks credentials)
            with patch(
                "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", _fail_factory
            ):
                err = client.get("/api/results/job-w/greenwave-status")

            assert err.status_code == 502
            assert leaked_pw not in err.text

            # Viewer role (non-operator) is allowed to read greenwave-status
            _, viewer_key = asyncio.run(storage.create_user("viewer1", role="viewer"))
            seen_urls.clear()
            client.cookies.clear()
            with patch(
                "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", _factory
            ):
                viewer_resp = client.get(
                    "/api/results/job-w/greenwave-status",
                    headers={"Authorization": f"Bearer {viewer_key}"},
                )
            assert viewer_resp.status_code == 200, viewer_resp.text
            assert viewer_resp.json()["job_id"] == "job-w"

            # SSO mode delegates via resolve_redhat_sso_tokens
            admin_login(client)
            assert (
                client.put(
                    "/api/admin/settings",
                    json={"settings": {"greenwave_auth_mode": "sso"}},
                ).status_code
                == 200
            )
            sso_auth_headers.clear()
            sso_tok = "user-sso-delegated-tok"
            delegated_tokens = SimpleNamespace(
                access_token=sso_tok,
                token_refreshed=False,
            )
            with (
                patch(
                    "rootcoz.main.auth_sso_tokens.resolve_redhat_sso_tokens",
                    new_callable=AsyncMock,
                    return_value=delegated_tokens,
                ) as mock_resolve,
                patch(
                    "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient",
                    _sso_factory,
                ),
            ):
                sso_resp = client.get("/api/results/job-w/greenwave-status")
            assert sso_resp.status_code == 200, sso_resp.text
            mock_resolve.assert_awaited_once()
            assert sso_auth_headers == [f"Bearer {sso_tok}"]


class TestStripControlChars:
    """Tests for rootcoz.utils.strip_control_chars and main's local helper."""

    @pytest.mark.parametrize(
        "input_val, expected",
        [
            ("alice", "alice"),
            ("", ""),
            ("alice\nfake", "alicefake"),
            ("bob\r\nINFO", "bobINFO"),
            ("tab\there", "tabhere"),
            ("null\x00here", "nullhere"),
            ("del\x7fhere", "delhere"),
            ("\x01\x02test\x1f", "test"),
        ],
        ids=[
            "normal",
            "empty",
            "newline",
            "crlf",
            "tab",
            "null_byte",
            "del_char",
            "mixed_control",
        ],
    )
    def test_strip_control_chars(self, input_val: str, expected: str) -> None:
        from rootcoz.main import _sanitize_control_chars
        from rootcoz.utils import strip_control_chars

        assert strip_control_chars(input_val) == expected
        assert _sanitize_control_chars(input_val) == expected
