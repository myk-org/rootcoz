"""Tests for configuration settings, parsers, and validators."""

import logging
import os
import threading
from dataclasses import replace
from typing import ClassVar
from unittest.mock import patch

import pytest
from pydantic import SecretStr, ValidationError

from rootcoz.auth import identity as auth_identity
from rootcoz.auth.sso.base import AuthError, ClaimSet
from rootcoz.config import (
    Settings,
    browser_provider_without_base_url,
    clear_settings_cache,
    duplicate_additional_repo_names,
    get_settings,
    jira_availability,
    jira_method_missing_fields,
    jira_unavailable_reason,
    normalize_domain_list,
    parse_additional_repos,
    parse_peer_configs,
    parse_repo_ref,
    safe_parse_repo_ref,
    update_db_settings_cache,
    validate_tests_repo_url,
)
from rootcoz.jira import resolve_jira_connection
from tests.conftest import build_test_env as _build_env
from tests.conftest import capture_main_logs


def _settings_from_env(env: dict[str, str], **kwargs) -> Settings:
    with patch.dict(os.environ, _build_env(**env), clear=True):
        return Settings(_env_file=None, **kwargs)


class TestGetSettings:
    """Tests for settings caching and concurrent cache-clear race safety."""

    def test_get_settings_cached(self, mock_env_vars: dict[str, str]) -> None:
        clear_settings_cache()
        assert get_settings() is get_settings()

    def test_build_started_before_a_clear_is_not_published(
        self, mock_env_vars: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A build in flight across a clear never lands in the cache (#529)."""
        from rootcoz import config

        started = threading.Event()
        release = threading.Event()
        real_build = config._build_settings

        def paused_build() -> Settings:
            completed = real_build()
            started.set()
            assert release.wait(10)
            return completed

        monkeypatch.setattr(config, "_build_settings", paused_build)
        monkeypatch.setenv("JENKINS_USER", "before")
        clear_settings_cache()

        built: list[Settings] = []
        builder = threading.Thread(target=lambda: built.append(get_settings()))
        builder.start()
        assert started.wait(10)

        monkeypatch.setenv("JENKINS_USER", "after")
        clear_settings_cache()
        release.set()
        builder.join(10)

        assert not builder.is_alive()
        assert built[0].jenkins_user == "before"
        assert get_settings().jenkins_user == "after"


class TestJiraConfig:
    """Tests for Jira auth modes, availability reasons, and deprecated env aliases."""

    @pytest.mark.parametrize(
        ("kwargs", "expected_enabled", "expected_conn_mode"),
        [
            (
                {
                    "jira_auth_mode": "basic",
                    "jira_cloud_url": "https://jira.example.com",
                    "jira_email": "u@e.com",
                    "jira_api_token": SecretStr("tok"),  # pragma: allowlist secret
                    "jira_project_key": "TEST",
                },
                True,
                "cloud",
            ),
            (
                {
                    "jira_auth_mode": "pat",
                    "jira_server_url": "https://jira.example.com",
                    "jira_pat": SecretStr("pat"),  # pragma: allowlist secret
                    "jira_project_key": "TEST",
                },
                True,
                "server",
            ),
            (
                {
                    "jira_auth_mode": "oauth",
                    "atlassian_oauth_cloud_id": "cid",
                    "atlassian_oauth_client_id": "client",
                    "jira_oauth_client_secret": SecretStr(
                        "ATOA-s"  # pragma: allowlist secret
                    ),
                    "jira_project_key": "TEST",
                },
                True,
                "sa",
            ),
            (
                {
                    "jira_auth_mode": "atst",
                    "jira_atst_token": SecretStr("ATST-t"),  # pragma: allowlist secret
                    "atlassian_oauth_cloud_id": "cid",
                    "jira_project_key": "TEST",
                },
                True,
                "atst",
            ),
            # Unset mode disables Jira even with full credentials for every method.
            (
                {
                    "jira_cloud_url": "https://myorg.atlassian.net",
                    "jira_email": "u@e.com",
                    "jira_api_token": SecretStr("api"),  # pragma: allowlist secret
                    "jira_pat": SecretStr("pat"),  # pragma: allowlist secret
                    "jira_oauth_client_secret": SecretStr(
                        "ATOA-t"  # pragma: allowlist secret
                    ),
                    "jira_project_key": "TEST",
                },
                False,
                "none",
            ),
            # Explicit disable, missing URL, missing project key, or missing method field.
            (
                {
                    "jira_auth_mode": "pat",
                    "jira_server_url": "https://jira.example.com",
                    "jira_pat": SecretStr("pat"),  # pragma: allowlist secret
                    "jira_project_key": "TEST",
                    "enable_jira": False,
                },
                False,
                "server",
            ),
            (
                {
                    "jira_auth_mode": "pat",
                    "jira_pat": SecretStr("pat"),  # pragma: allowlist secret
                    "jira_project_key": "TEST",
                },
                False,
                "server",
            ),
            (
                {
                    "jira_auth_mode": "pat",
                    "jira_server_url": "https://jira.example.com",
                    "jira_pat": SecretStr("pat"),  # pragma: allowlist secret
                },
                False,
                "server",
            ),
            (
                {
                    "jira_auth_mode": "basic",
                    "jira_cloud_url": "https://jira.example.com",
                    "jira_api_token": SecretStr("tok"),  # pragma: allowlist secret
                    "jira_project_key": "TEST",
                },
                False,
                "none",
            ),
        ],
    )
    def test_jira_enabled_and_connection_by_auth_mode(
        self, kwargs: dict, expected_enabled: bool, expected_conn_mode: str
    ) -> None:
        settings = _settings_from_env({}, **kwargs)
        assert settings.jira_enabled is expected_enabled
        assert settings.jira_enabled is (jira_unavailable_reason(settings) == "")
        assert resolve_jira_connection(settings).mode == expected_conn_mode

    def test_jira_auth_mode_env_ignored_db_cache_selects_and_invalid_rejected(
        self,
    ) -> None:
        assert _settings_from_env({"JIRA_AUTH_MODE": " Basic "}).jira_auth_mode is None

        with patch.dict(
            os.environ,
            _build_env(
                JIRA_URL="https://jira-server.example.com",
                JIRA_PAT="pat-token",
                JIRA_PROJECT_KEY="TEST",
            ),
            clear=True,
        ):
            update_db_settings_cache({"jira_auth_mode": "pat"})
            settings = get_settings()
            assert settings.jira_auth_mode == "pat" and settings.jira_enabled
            assert resolve_jira_connection(settings).mode == "server"

        with pytest.raises(ValueError, match="jira_auth_mode"):
            Settings(_env_file=None, jira_auth_mode="kerberos")

    def test_jira_auth_mode_isolation(self) -> None:
        # OAuth requires both secret and client ID and keeps secret out of Authorization.
        oauth = Settings(
            _env_file=None,
            atlassian_oauth_cloud_id="cloud-id",
            jira_auth_mode="oauth",
            jira_oauth_client_secret=SecretStr(
                "ATOA-secret"  # pragma: allowlist secret
            ),
            atlassian_oauth_client_id="client-id",
        )
        conn = resolve_jira_connection(oauth)
        assert conn.mode == "sa" and "Authorization" not in conn.headers
        assert conn.sa_client_secret == "ATOA-secret"  # pragma: allowlist secret
        assert (
            resolve_jira_connection(
                oauth.model_copy(update={"atlassian_oauth_client_id": None})
            ).mode
            == "none"
        )

        # Explicit basic never falls back to PAT; explicit PAT ignores SA & API tokens.
        basic = Settings(
            _env_file=None,
            jira_cloud_url="https://myorg.atlassian.net",
            jira_auth_mode="basic",
            jira_email="u@e.com",
            jira_pat=SecretStr("pat"),  # pragma: allowlist secret
        )
        assert resolve_jira_connection(basic).mode == "none"

        pat = Settings(
            _env_file=None,
            jira_server_url="https://jira.example.com",
            jira_auth_mode="pat",
            jira_oauth_client_secret=SecretStr("ATOA-t"),  # pragma: allowlist secret
            jira_api_token=SecretStr("api-t"),  # pragma: allowlist secret
            jira_pat=SecretStr("my-pat"),  # pragma: allowlist secret
        )
        pat_conn = resolve_jira_connection(pat)
        assert pat_conn.mode == "server"
        assert pat_conn.headers["Authorization"] == "Bearer my-pat"

    @pytest.mark.parametrize(
        ("mode", "extra", "expected"),
        [
            (None, {}, []),
            (
                "oauth",
                {},
                [
                    "jira_oauth_client_secret",
                    "atlassian_oauth_client_id",
                    "atlassian_oauth_cloud_id",
                ],
            ),
            (
                "oauth",
                {
                    "jira_oauth_client_secret": SecretStr(
                        "t"  # pragma: allowlist secret
                    )
                },
                ["atlassian_oauth_client_id", "atlassian_oauth_cloud_id"],
            ),
            (
                "oauth",
                {"atlassian_oauth_client_id": "c", "atlassian_oauth_cloud_id": "id"},
                ["jira_oauth_client_secret"],
            ),
            ("basic", {}, ["jira_email", "jira_api_token", "jira_cloud_url"]),
            ("basic", {"jira_email": "u@e.com"}, ["jira_api_token", "jira_cloud_url"]),
            (
                "basic",
                {
                    "jira_email": "u@e.com",
                    "jira_api_token": SecretStr("t"),  # pragma: allowlist secret
                    "jira_cloud_url": "https://j.example.com",
                },
                [],
            ),
            ("pat", {}, ["jira_pat", "jira_server_url"]),
            ("atst", {}, ["jira_atst_token", "atlassian_oauth_cloud_id"]),
            (
                "atst",
                {"jira_atst_token": SecretStr("ATST-t")},  # pragma: allowlist secret
                ["atlassian_oauth_cloud_id"],
            ),
        ],
    )
    def test_jira_method_missing_fields(
        self, mode: str | None, extra: dict, expected: list[str]
    ) -> None:
        assert (
            jira_method_missing_fields(
                _settings_from_env({}, jira_auth_mode=mode, **extra)
            )
            == expected
        )

    def test_jira_unavailable_reason_and_availability_contract(self) -> None:
        disabled = _settings_from_env(
            {},
            jira_auth_mode="pat",
            jira_server_url="https://j.example.com",
            jira_pat=SecretStr("p"),  # pragma: allowlist secret
            jira_project_key="T",
            enable_jira=False,
        )
        assert "ENABLE_JIRA" in jira_unavailable_reason(disabled)

        # Unset auth mode stays cause-free and deployment-free (#536).
        unset_reason = jira_unavailable_reason(_settings_from_env({}))
        assert unset_reason and all(
            w not in unset_reason
            for w in ("auth method", "selected", "Server Settings")
        )

        # Missing method field omitted from persisted reason, named in DEBUG availability.
        missing_url = _settings_from_env(
            {}, jira_auth_mode="pat", jira_pat=SecretStr("p"), jira_project_key="T"
        )
        assert "jira_server_url" not in jira_unavailable_reason(missing_url)
        assert "jira_server_url is unset" in jira_availability(missing_url)[1]

        no_proj = _settings_from_env(
            {},
            jira_auth_mode="pat",
            jira_server_url="https://j.example.com",
            jira_pat=SecretStr("p"),  # pragma: allowlist secret
        )
        assert "JIRA_PROJECT_KEY" in jira_unavailable_reason(no_proj)

    @pytest.mark.parametrize("source", ["env", "dotenv"])
    @pytest.mark.parametrize(
        ("values", "expected"),
        [
            (
                {"JIRA_URL": "https://alias.example.com"},
                {
                    "jira_cloud_url": "https://alias.example.com",
                    "jira_server_url": "https://alias.example.com",
                },
            ),
            (
                {
                    "JIRA_URL": "https://alias.example.com",
                    "JIRA_CLOUD_URL": "https://cloud.example.com",
                },
                {
                    "jira_cloud_url": "https://cloud.example.com",
                    "jira_server_url": "https://alias.example.com",
                },
            ),
            (
                {"JIRA_SSL_VERIFY": "false"},
                {
                    "jira_oauth_ssl_verify": False,
                    "jira_cloud_ssl_verify": False,
                    "jira_server_ssl_verify": False,
                },
            ),
            (
                {"JIRA_SSL_VERIFY": "false", "JIRA_SERVER_SSL_VERIFY": "true"},
                {
                    "jira_oauth_ssl_verify": False,
                    "jira_cloud_ssl_verify": False,
                    "jira_server_ssl_verify": True,
                },
            ),
            (
                {"JIRA_OAUTH_ACCESS_TOKEN": "ATOA-old"},  # pragma: allowlist secret
                {
                    "jira_oauth_client_secret": "ATOA-old"  # pragma: allowlist secret
                },
            ),
            (
                {
                    "JIRA_OAUTH_CLIENT_SECRET": "ATOA-new",  # pragma: allowlist secret
                    "JIRA_OAUTH_ACCESS_TOKEN": "ATOA-old",  # pragma: allowlist secret
                },
                {
                    "jira_oauth_client_secret": "ATOA-new"  # pragma: allowlist secret
                },
            ),
        ],
    )
    def test_deprecated_jira_aliases_and_canonical_precedence(
        self,
        tmp_path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
        values: dict[str, str],
        expected: dict,
    ) -> None:
        if source == "env":
            settings = _settings_from_env(values)
        else:
            (tmp_path / ".env").write_text(
                "\n".join(f"{k}={v}" for k, v in values.items()) + "\n"
            )
            monkeypatch.chdir(tmp_path)
            with patch.dict(os.environ, _build_env(), clear=True):
                settings = Settings()

        for attr, exp in expected.items():
            actual = getattr(settings, attr)
            if isinstance(actual, SecretStr):
                actual = actual.get_secret_value()
            assert actual == exp, (source, attr)


class TestGitHubIssuesSettings:
    """Tests for github_issues_enabled computed property."""

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ({}, False),
            (
                {
                    "GITHUB_TOKEN": "ghp_test123",  # pragma: allowlist secret
                    "TESTS_REPO_URL": "https://github.com/org/repo",
                },
                True,
            ),
            ({"TESTS_REPO_URL": "https://github.com/org/repo"}, False),
            ({"GITHUB_TOKEN": "ghp_test123"}, False),  # pragma: allowlist secret
            (
                {
                    "GITHUB_TOKEN": "ghp_test123",  # pragma: allowlist secret
                    "TESTS_REPO_URL": "https://github.com/org/repo",
                    "ENABLE_GITHUB_ISSUES": "false",
                },
                False,
            ),
            ({"ENABLE_GITHUB_ISSUES": "true"}, False),
        ],
    )
    def test_github_issues_enabled_matrix(
        self, env: dict[str, str], expected: bool
    ) -> None:
        assert _settings_from_env(env).github_issues_enabled is expected


_OPENAI_GPT54_BRACKETED = "gpt-5.4[context=272k,reasoning=medium,fast=false]"
_CLAUDE_SONNET_BRACKETED = "claude-sonnet-4-6[thinking=true,context=200k,effort=medium]"
_GEMINI_PRO_BRACKETED = "gemini-2.5-pro[fast=true]"


class TestParsePeerConfigs:
    """Tests for parse_peer_configs."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", []),
            ("  ", []),
            (
                "claude:opus,gemini:pro",
                [
                    {"ai_provider": "claude", "ai_model": "opus"},
                    {"ai_provider": "gemini", "ai_model": "pro"},
                ],
            ),
            (
                "openai:gpt-5.4,openrouter:anthropic/claude-sonnet-4-6:thinking",
                [
                    {"ai_provider": "openai", "ai_model": "gpt-5.4"},
                    {
                        "ai_provider": "openrouter",
                        "ai_model": "anthropic/claude-sonnet-4-6:thinking",
                    },
                ],
            ),
            (
                f"gemini:{_GEMINI_PRO_BRACKETED}",
                [{"ai_provider": "gemini", "ai_model": _GEMINI_PRO_BRACKETED}],
            ),
            (
                (
                    f"claude:claude-opus-4-6-1m,openai:{_OPENAI_GPT54_BRACKETED},"
                    f"claude:{_CLAUDE_SONNET_BRACKETED}"
                ),
                [
                    {"ai_provider": "claude", "ai_model": "claude-opus-4-6-1m"},
                    {"ai_provider": "openai", "ai_model": _OPENAI_GPT54_BRACKETED},
                    {"ai_provider": "claude", "ai_model": _CLAUDE_SONNET_BRACKETED},
                ],
            ),
        ],
    )
    def test_valid(self, raw: str, expected: list[dict[str, str]]) -> None:
        assert parse_peer_configs(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "match"),
        [
            ("claude-opus", "expected 'provider:model'"),
            (":model", "Empty provider"),
            ("claude:", "Empty model"),
            ("claude:opus,", "Empty entry"),
        ],
    )
    def test_invalid(self, raw: str, match: str) -> None:
        with pytest.raises(ValueError, match=match):
            parse_peer_configs(raw)


class TestParseAdditionalRepos:
    """Tests for parse_additional_repos and duplicate_additional_repo_names."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", []),
            ("   ", []),
            (
                "  infra : https://github.com/org/infra  ",
                [{"name": "infra", "url": "https://github.com/org/infra", "ref": ""}],
            ),
            (
                "infra:https://github.com/org/infra:develop",
                [
                    {
                        "name": "infra",
                        "url": "https://github.com/org/infra",
                        "ref": "develop",
                    }
                ],
            ),
            (
                "infra:https://gitlab:8443/org/infra:main",
                [
                    {
                        "name": "infra",
                        "url": "https://gitlab:8443/org/infra",
                        "ref": "main",
                    }
                ],
            ),
            (
                "infra:https://github.com/org/infra@ghp_secret123",
                [
                    {
                        "name": "infra",
                        "url": "https://github.com/org/infra",
                        "ref": "",
                        "token": "ghp_secret123",  # pragma: allowlist secret
                    }
                ],
            ),
            (
                (
                    "infra:https://github.com/org/infra:develop@ghp_secret123,"
                    "product:https://github.com/org/product"
                ),
                [
                    {
                        "name": "infra",
                        "url": "https://github.com/org/infra",
                        "ref": "develop",
                        "token": "ghp_secret123",  # pragma: allowlist secret
                    },
                    {
                        "name": "product",
                        "url": "https://github.com/org/product",
                        "ref": "",
                    },
                ],
            ),
            (
                ",".join(f"repo{i}:https://example.com/repo{i}" for i in range(13)),
                [
                    {
                        "name": f"repo{i}",
                        "url": f"https://example.com/repo{i}",
                        "ref": "",
                    }
                    for i in range(13)
                ],
            ),
        ],
    )
    def test_valid(self, raw: str, expected: list[dict[str, str]]) -> None:
        assert parse_additional_repos(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "match"),
        [
            (
                "infra:https://github.com/org/infra,,product:https://github.com/org/product",
                "Empty entry",
            ),
            ("just-a-name-no-url", "expected 'name:url'"),
            (":https://github.com/org/infra", "Empty name"),
            ("infra:", "Empty URL"),
            (
                "infra:https://github.com/org/a,infra:https://github.com/org/b",
                "Duplicate",
            ),
        ],
    )
    def test_invalid(self, raw: str, match: str) -> None:
        with pytest.raises(ValueError, match=match):
            parse_additional_repos(raw)

    def test_duplicate_names_found_without_full_parse(self) -> None:
        assert duplicate_additional_repo_names(
            "infra:https://github.com/org/a,infra:https://github.com/org/b,"
        ) == ["infra"]
        assert duplicate_additional_repo_names("infra:a,b:b") == []


class TestParseRepoRef:
    """Tests for parse_repo_ref."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("https://github.com/org/repo", ("https://github.com/org/repo", "")),
            (
                "https://github.com/org/repo:develop",
                ("https://github.com/org/repo", "develop"),
            ),
            (
                "https://github.com/org/repo:v1.0.0",
                ("https://github.com/org/repo", "v1.0.0"),
            ),
            (
                "https://gitlab.internal:8443/org/repo:main",
                ("https://gitlab.internal:8443/org/repo", "main"),
            ),
            (
                "https://github.com/org/repo.git:feature-x",
                ("https://github.com/org/repo.git", "feature-x"),
            ),
            ("", ("", "")),
            ("   ", ("", "")),
            ("https://github.com/org/repo/", ("https://github.com/org/repo/", "")),
            (
                "  https://github.com/org/repo:develop  ",
                ("https://github.com/org/repo", "develop"),
            ),
            ("https://github.com/org/repo:", ("https://github.com/org/repo", "")),
            (
                "https://github.com/org/repo:feature/foo",
                ("https://github.com/org/repo", "feature/foo"),
            ),
        ],
    )
    def test_parse_repo_ref(self, raw: str, expected: tuple[str, str]) -> None:
        assert parse_repo_ref(raw) == expected


class TestSafeParseRepoRef:
    """Tests for safe_parse_repo_ref degrading unusable stored values."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                "https://github.com/org/repo:develop",
                ("https://github.com/org/repo", "develop"),
            ),
            ("http://host/org/repo:main", ("http://host/org/repo", "main")),
        ],
    )
    def test_valid_and_stored_http_replay(
        self, raw: str, expected: tuple[str, str]
    ) -> None:
        assert safe_parse_repo_ref(raw) == expected

    @pytest.mark.parametrize(
        "stored",
        ["not-a-url", "github.com/org/repo", "/local/path", "https://[bad/x"],
    )
    def test_unusable_stored_value_is_absent(self, stored: str) -> None:
        assert safe_parse_repo_ref(stored) == ("", "")

    def test_blank_no_warning_and_malformed_redacts_credentials(self, caplog) -> None:
        with capture_main_logs(
            caplog, logging.WARNING, "rootcoz.config", bypass_duplicate_filter=True
        ):
            assert safe_parse_repo_ref("   ") == ("", "")
        assert "Ignoring malformed repository URL" not in caplog.text

        with capture_main_logs(
            caplog, logging.WARNING, "rootcoz.config", bypass_duplicate_filter=True
        ):
            assert safe_parse_repo_ref("github.com/org/repo?token=tok") == ("", "")
        assert "Ignoring malformed repository URL" in caplog.text
        assert "?***" in caplog.text and "tok" not in caplog.text


class TestValidateTestsRepoUrl:
    """Tests for request-boundary tests_repo_url validation (#562)."""

    def test_none_and_empty_pass_through(self) -> None:
        assert validate_tests_repo_url(None) is None
        assert validate_tests_repo_url("  ") == ""

    @pytest.mark.parametrize(
        "value",
        [
            "https://github.com/org/repo",
            "https://github.com/org/repo:feature/foo",
            "git://host/repo",
        ],
    )
    def test_valid_values_are_returned_stripped(self, value: str) -> None:
        assert validate_tests_repo_url(f" {value} ") == value

    @pytest.mark.parametrize(
        "value",
        [
            "https://github.com/org/repo:bad ref",
            "https://github.com/org/repo:bad\x00ref",
            "https://github.com/org/repo:bad\nref",
        ],
    )
    def test_ref_with_whitespace_or_control_bytes_is_refused(self, value: str) -> None:
        with pytest.raises(ValueError) as excinfo:
            validate_tests_repo_url(value)
        assert "tests_repo_url" in str(excinfo.value)
        assert "bad" not in str(excinfo.value)

    def test_plain_http_is_refused(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            validate_tests_repo_url("http://host/org/repo")
        msg = str(excinfo.value)
        assert "tests_repo_url" in msg and "https:// or git://" in msg
        assert "host" not in msg


class TestDefaultUserRole:
    """Tests for DEFAULT_USER_ROLE validation."""

    @pytest.mark.parametrize("role", ["reviewer", "operator", "viewer"])
    def test_allowed_roles(self, role: str) -> None:
        assert _settings_from_env({"DEFAULT_USER_ROLE": role}).default_user_role == role

    @pytest.mark.parametrize("role", ["admin", "superuser"])
    def test_disallowed_roles_rejected(self, role: str) -> None:
        with pytest.raises(ValidationError, match="DEFAULT_USER_ROLE"):
            _settings_from_env({"DEFAULT_USER_ROLE": role})


class TestSSOIssuerPaths:
    """Only the settings an origin is appended to refuse a path."""

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("sso_openshift_issuer", "https://oauth-openshift.example.com/some/path"),
            ("sso_openshift_api_url", "https://api.cluster:6443/extra"),
        ],
    )
    def test_a_path_on_an_openshift_origin_is_refused(
        self, field: str, value: str
    ) -> None:
        with pytest.raises(ValidationError, match="bare origin"):
            _settings_from_env({}, **{field: value})

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("sso_openshift_issuer", "https://oauth-openshift.example.com"),
            ("sso_openshift_api_url", "https://api.cluster:6443"),
            ("sso_redhat_issuer", "https://sso.example.com/auth/realms/myrealm"),
        ],
    )
    def test_a_bare_origin_or_realm_path_is_accepted(
        self, field: str, value: str
    ) -> None:
        assert getattr(_settings_from_env({}, **{field: value}), field) == value


class TestDeviceCodePollInterval:
    """The poll interval must be shorter than the device-code TTL."""

    @pytest.mark.parametrize("interval", [600, 601])
    def test_interval_at_or_above_the_ttl_is_refused(self, interval: int) -> None:
        with pytest.raises(ValidationError, match="must be shorter than"):
            _settings_from_env(
                {},
                sso_device_code_ttl_seconds=600,
                sso_device_poll_interval_seconds=interval,
            )

    def test_interval_below_the_ttl_is_accepted(self) -> None:
        settings = _settings_from_env(
            {},
            sso_device_code_ttl_seconds=600,
            sso_device_poll_interval_seconds=599,
        )
        assert settings.sso_device_poll_interval_seconds == 599


class TestBrowserProviderWithoutBaseUrl:
    """A configured browser SSO provider without PUBLIC_BASE_URL warns once."""

    _GOOGLE: ClassVar[dict[str, str]] = {
        "SSO_GOOGLE_CLIENT_ID": "client-id",
        "SSO_GOOGLE_CLIENT_SECRET": "client-secret",  # pragma: allowlist secret
    }

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ({}, None),
            (_GOOGLE, "google"),
            ({**_GOOGLE, "PUBLIC_BASE_URL": "   "}, "google"),
            ({**_GOOGLE, "PUBLIC_BASE_URL": "https://x.example"}, None),
            ({"SSO_GOOGLE_CLIENT_ID": "client-id"}, None),
        ],
    )
    def test_predicate_matrix(self, env: dict[str, str], expected: str | None) -> None:
        assert browser_provider_without_base_url(_settings_from_env(env)) == expected

    def test_the_misconfiguration_is_warned_about_once(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from rootcoz import config

        monkeypatch.setattr(config, "_warned_missing_base_url", None)
        with patch.dict(os.environ, _build_env(**self._GOOGLE), clear=True):
            clear_settings_cache()
            with capture_main_logs(
                caplog, level=logging.WARNING, logger="rootcoz.config"
            ):
                settings = get_settings()
                clear_settings_cache()
                get_settings()

            lines = [
                r.getMessage()
                for r in caplog.records
                if "PUBLIC_BASE_URL" in r.getMessage()
            ]
            assert len(lines) == 1 and "'google'" in lines[0]
        assert settings.public_base_url is None


class TestSSODomainAllowList:
    """Tests for normalize_domain_list and IDNA domain matching."""

    @pytest.mark.parametrize(
        "raw",
        [
            "alice@redhat.com",
            "redhat..com",
            "-x.com",
            "x-.com",
            "redhat.com/foo",
            "com",
            f"{'a' * 64}.com",
            "münchen..de",
            ".".join(["a" * 63] * 5),  # valid labels, >253 chars total
            ",",
        ],
    )
    def test_invalid_entries_are_refused(self, raw: str) -> None:
        with pytest.raises(ValueError, match="Invalid SSO domain entry"):
            normalize_domain_list(raw)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("@RedHat.com", frozenset({"redhat.com"})),
            ("redhat.com.", frozenset({"redhat.com"})),
            ("münchen.de", frozenset({"xn--mnchen-3ya.de"})),
            ("MÜNCHEN.DE", frozenset({"xn--mnchen-3ya.de"})),
            ("eng.redhat.com", frozenset({"eng.redhat.com"})),
            ("@RedHat.com,example.org", frozenset({"redhat.com", "example.org"})),
            ("xn--mnchen-3ya.de", frozenset({"xn--mnchen-3ya.de"})),
        ],
    )
    def test_real_domains_are_normalised(
        self, raw: str, expected: frozenset[str]
    ) -> None:
        assert normalize_domain_list(raw) == expected

    def test_unicode_entry_admits_both_spellings_and_rejects_lookalikes(self) -> None:
        settings = _settings_from_env({}, sso_allowed_domains="münchen.de")
        assert settings.sso_allowed_domains_set == frozenset({"xn--mnchen-3ya.de"})

        claim = ClaimSet(
            subject="1", username_hint="alice", claims={"email_verified": True}
        )
        for email in ("alice@münchen.de", "alice@xn--mnchen-3ya.de"):
            auth_identity.check_domain(replace(claim, email=email), settings)

        for refused in ("alice@notmünchen.de", "alice@münchen..de"):
            with pytest.raises(AuthError) as excinfo:
                auth_identity.check_domain(replace(claim, email=refused), settings)
            assert excinfo.value.reason == "domain_not_allowed"

    def test_blank_value_disables_the_check(self) -> None:
        for blank in ("", None, "   "):
            assert normalize_domain_list(blank) == frozenset()
