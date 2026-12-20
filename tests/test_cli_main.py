"""Tests for rootcoz CLI commands using typer test runner."""

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import Any, ClassVar, Self
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.main import get_command
from typer.testing import CliRunner

from rootcoz.cli.client import RootCozClient, RootCozError
from rootcoz.cli.config import ServerConfig
from rootcoz.cli.main import app
from tests.conftest import host_env, make_test_client

runner = CliRunner()

_TEST_SERVER = "http://test-server:8000"
_ANALYZE_BASE = "analyze --job-name my-job --build-number 1"

# Fake credential constants used throughout tests.
_FAKE_JENKINS_PASSWORD = "cfg-jenkins-pw"  # pragma: allowlist secret
_FAKE_GITHUB_TOKEN = "ghp_cfg_token"
_FAKE_GITHUB_CLI_TOKEN = "ghp_tok"
_FAKE_GITHUB_CLI_OVERRIDE = "ghp_cli_override"  # pragma: allowlist secret
_FAKE_JIRA_CLI_TOKEN = "jira-tok"
_FAKE_GITHUB_TEST_TOKEN = "ghp_test"

#: Tracker-credential keys no CLI call may send (server reads Profile Settings).
_CREDENTIAL_KWARGS = ("github_token", "jira_token", "jira_email", "jira_sa_token")


def _invoke(args: str | list[str], **kwargs: Any):
    """Invoke the rootcoz CLI with either a shell-like command string or argv list."""
    argv = shlex.split(args) if isinstance(args, str) else args
    return runner.invoke(app, argv, **kwargs)


def _env_without_analyze_bindings() -> dict[str, str]:
    """Return the host allowlist, which contains no analyze env-var bindings."""
    return host_env()


@pytest.fixture
def mock_client():
    """Provide a mocked RootCozClient for all CLI tests."""
    with (
        patch.dict(os.environ, {"ROOTCOZ_SERVER": _TEST_SERVER}, clear=True),
        patch(
            "rootcoz.cli.main.get_server_config",
            return_value=ServerConfig(url=_TEST_SERVER),
        ),
        patch("rootcoz.cli.main._get_client") as mock_get,
    ):
        client = MagicMock()
        mock_get.return_value = client
        yield client


@contextmanager
def _with_http_client(handler: Callable[[httpx.Request], httpx.Response]):
    """Run CLI invocations against a real RootCozClient backed by a mock transport."""
    with (
        patch.dict(os.environ, {"ROOTCOZ_SERVER": _TEST_SERVER}, clear=True),
        patch(
            "rootcoz.cli.main.get_server_config",
            return_value=ServerConfig(url=_TEST_SERVER),
        ),
        patch(
            "rootcoz.cli.main._get_client",
            side_effect=lambda *a, **kw: make_test_client(handler),
        ),
    ):
        yield


def _full_result_payload(
    job_id: str = "abc-123",
    *,
    include_tests: bool = True,
    reviewed: bool = True,
    reviewed_by: str = "alice",
    reviewed_at: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Build a realistic ``get_full_result`` / ``get_full_results`` job payload."""
    failure: dict[str, Any] = {
        "test_name": "test_a",
        "classification": "CODE ISSUE",
        "pattern": "NEW",
        "error": "boom",
        "error_signature": "sig",
        "child_job_name": "",
        "child_build_number": 0,
        "reviewed": reviewed,
        "reviewed_by": reviewed_by,
    }
    if reviewed_at is not None:
        failure["reviewed_at"] = reviewed_at
    payload: dict[str, Any] = {
        "job": {
            "job_id": job_id,
            "job_name": "pipe",
            "build_number": 42,
            "status": "completed",
            "analysis_state": "analyzed",
            "created_at": "2026-01-01T00:00:00Z",
        },
        "counts": {"passed": 10, "skipped": 1, "failed": 2},
        "failures": [failure],
        "summary": {
            "total_failures": 1,
            "reviewed_count": 1 if reviewed else 0,
            "classifications": {"CODE ISSUE": 1},
        },
        "comments": [{"username": "carol", "test_name": "test_a", "comment": "hi"}],
        "tracked_in": {},
    }
    if include_tests:
        payload["tests"] = {
            "entries": [{"test_name": "t1", "duration": 0.1, "status": "passed"}],
            "total": 1,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }
    payload.update(overrides)
    return payload


def _invoke_analyze_with_cfg(
    cli_args: str | list[str],
    cfg: ServerConfig,
    response: dict[str, Any] | None = None,
):
    """Invoke ``analyze`` with a specific ``ServerConfig`` and clean env."""
    with (
        patch("rootcoz.cli.main.get_server_config", return_value=cfg),
        patch("rootcoz.cli.main._get_client") as mock_client_fn,
        patch.dict(os.environ, {}, clear=True),
    ):
        client = MagicMock()
        client.analyze.return_value = response or {"status": "queued", "job_id": "j1"}
        mock_client_fn.return_value = client
        result = _invoke(cli_args)
        return result, client


def _preparing(session: bool = False) -> dict[str, Any]:
    return {
        "messages": [],
        "total": 0,
        "preparing": {"phase": "cloning", "detail": "repo"},
        "active_session": (
            {"ai_provider": "openai", "ai_model": "m", "credential_source": "user"}
            if session
            else None
        ),
    }


def _ready(session: bool = True) -> dict[str, Any]:
    return {**_preparing(session=session), "preparing": None}


def _long_transcript(reply_id: int = 249) -> Callable[..., dict[str, Any]]:
    """A 250-row transcript whose newest rows sit on the last page only."""

    def page(limit: int = 200, offset: int = 0) -> dict[str, Any]:
        if offset:
            messages = [
                {
                    "id": reply_id,
                    "role": "assistant",
                    "content": "partial answer",
                    "status": "completed",
                },
                {
                    "id": reply_id + 1,
                    "role": "system",
                    "content": "This reply may be incomplete — the AI provider reported: 503",
                },
            ]
        else:
            messages = [
                {
                    "id": i,
                    "role": "user",
                    "content": f"older turn {i}",
                    "status": "completed",
                }
                for i in range(1, 201)
            ]
        return {"messages": messages, "total": reply_id + 1}

    return page


# ===========================================================================
# 1. --json Output Contract (representative coverage across every command group)
# ===========================================================================

_JSON_CONTRACT_CASES: list[tuple[str, str, str, Any]] = [
    # Core & auth
    (
        "register",
        "--json register testuser",
        "register",
        {
            "username": "testuser",
            "api_key": "rootcoz_abc123",  # pragma: allowlist secret
        },
    ),
    (
        "auth-rotate-key",
        "--json auth rotate-key",
        "rotate_key",
        {"username": "u", "new_api_key": "rootcoz_new"},  # pragma: allowlist secret
    ),
    ("health", "--json health", "health", {"status": "healthy"}),
    ("health-after", "health --json", "health", {"status": "healthy"}),
    ("version", "--json version", "version", {"version": "4.5.0"}),
    (
        "capabilities",
        "capabilities --json",
        "capabilities",
        {"github_issues_enabled": True, "jira_issues_enabled": False},
    ),
    (
        "release",
        "--json release",
        "get_latest_release",
        {"version": "4.7.0", "update_available": True},
    ),
    (
        "auth-login",
        "--json auth login --username admin --api-key k",
        "login",
        {"username": "admin", "is_admin": True},
    ),
    (
        "auth-whoami",
        "--json auth whoami",
        "auth_me",
        {"username": "u", "role": "user", "is_admin": False},
    ),
    # Results, dashboard & status
    (
        "results-list",
        "results list --json",
        "list_results",
        [{"job_id": "abc-123", "status": "completed"}],
    ),
    (
        "results-show-graft",
        "--json results show abc-123",
        "get_result",
        {"job_id": "abc-123", "graft_estimated_tokens_saved": 42},
    ),
    (
        "results-incomplete",
        "--json results incomplete",
        "list_incomplete_analyses",
        [{"job_id": "abc-123", "incomplete_count": 2, "test_names": ["t1", "t2"]}],
    ),
    (
        "results-delete",
        "--json results delete job-1",
        "delete_job",
        {"status": "deleted", "job_id": "job-1"},
    ),
    (
        "results-full-single",
        "results full abc-123 --json",
        "get_full_result",
        _full_result_payload("abc-123"),
    ),
    (
        "results-full-batch",
        "results full a b --json",
        "get_full_results",
        {
            "jobs": [
                _full_result_payload("a", include_tests=False),
                _full_result_payload("b", include_tests=False),
            ],
            "missing": ["c"],
            "forbidden": [],
        },
    ),
    ("results-dashboard", "results dashboard --json", "dashboard", []),
    (
        "status-full",
        "--json status j1",
        "get_result",
        {
            "job_id": "j1",
            "status": "completed",
            "result": {"summary": "5 failures"},
            "jenkins_url": "http://j/1",
        },
    ),
    # Classifications, comments, mentions, models, overrides
    (
        "classify",
        "--json classify t1 --type REGRESSION --job-id j1",
        "classify_test",
        {"id": 42},
    ),
    (
        "classifications-types",
        "classifications list --json",
        "get_classifications",
        {
            "classifications": [
                {
                    "test_name": "t1",
                    "error_signature": "v1",
                    "error_signature_v2": None,
                    "is_carried_forward": True,
                }
            ]
        },
    ),
    (
        "comments-add",
        "--json comments add job-1 --test t1 -m msg",
        "add_comment",
        {"id": 10},
    ),
    (
        "ai-models",
        "ai-models --provider claude --json",
        "list_ai_models",
        {"provider": "claude", "models": [{"id": "s"}]},
    ),
    (
        "mentions",
        "--json mentions",
        "get_mentions",
        {"mentions": [{"id": 1}], "total": 1, "unread_count": 0},
    ),
    (
        "override-classification",
        "--json override-classification j1 --test t --classification 'CODE ISSUE'",
        "override_classification",
        {"status": "ok"},
    ),
    # Analyze, failures, trackers, abort, exporters
    (
        "analyze-prow",
        "analyze --source prow --job-name j --build-number 42 --json",
        "analyze",
        {"status": "queued", "job_id": "p5"},
    ),
    (
        "validate-token",
        f"--json validate-token github --token {_FAKE_GITHUB_TEST_TOKEN}",
        "validate_token",
        {"valid": True},
    ),
    (
        "jira-projects",
        "--json jira-projects",
        "jira_projects",
        [{"key": "PROJ", "name": "P"}],
    ),
    (
        "failure-show-peers",
        "--json failure show uuid-1",
        "get_failure",
        {
            "job_id": "j1",
            "failure": {
                "id": "uuid-1",
                "peer_debate": {"rounds": [{"warning": "503", "error": None}]},
            },
        },
    ),
    (
        "abort",
        "--json abort job-123",
        "abort_job",
        {"status": "aborted", "job_id": "job-123"},
    ),
    (
        "push",
        "--json push job-123 -p reportportal",
        "push_to_exporter",
        {"pushed": 3, "errors": []},
    ),
    (
        "exporters",
        "--json exporters",
        "list_exporters",
        [{"name": "reportportal", "enabled": True}],
    ),
    # Admin groups
    (
        "admin-server-status",
        "--json admin server-status",
        "server_status",
        {"process": {"version": "4.14.0"}, "warnings": []},
    ),
    (
        "admin-users-list",
        "--json admin users list",
        "admin_list_users",
        {"users": [{"username": "admin"}]},
    ),
    (
        "admin-audit-list",
        "--json admin audit list",
        "admin_list_audit",
        {"events": [{"action": "auth.login"}], "total": 1},
    ),
    (
        "admin-models-refresh",
        "--json admin models refresh",
        "refresh_ai_models",
        {"models": [{"id": "s"}], "count": 1},
    ),
    (
        "admin-settings-list",
        "--json admin settings list",
        "admin_list_settings",
        [{"env_var": "JENKINS_URL"}],
    ),
    (
        "admin-settings-test",
        "--json admin settings test github",
        "test_integration",
        {"ok": True, "details": {"login": "o"}},
    ),
    (
        "admin-token-usage",
        "--json admin token-usage",
        "get_token_usage_summary",
        {"today": {"calls": 10}},
    ),
    (
        "admin-server-providers",
        "--json admin server-providers models --provider google --models m",
        "admin_set_server_provider_models",
        {"provider": "google", "models": [{"id": "m"}]},
    ),
    (
        "admin-retention",
        "--json admin retention preview",
        "admin_results_retention_preview",
        {"enabled": True, "jobs": 2},
    ),
    # Chat, reports, config & filters
    (
        "chat-send",
        "--json chat send job-1 question",
        "send_chat_message",
        {"user_message": {"id": 1, "role": "user"}},
    ),
    (
        "admin-chat-init",
        "--json admin-chat init -p openai -m m",
        "init_admin_chat",
        {"ready": True, "session_id": "sid"},
    ),
    (
        "support-chat-send",
        "admin support-chat send hello --json",
        "send_support_chat_message",
        {"assistant_message_id": 11},
    ),
    (
        "reports-totals",
        "--json reports totals",
        "report_totals",
        {"total_jobs": 2, "jobs": []},
    ),
    (
        "reports-overrides-breakdown",
        "--json reports overrides",
        "report_classification_overrides",
        {
            "total": 4,
            "human_reviewed": 7,
            "auto_reviewed": 3,
            "human_ai_accuracy_pct": 42.9,
            "reviewed_groups": 4,
            "overridden_groups": 1,
            "group_accuracy_pct": 75.0,
        },
    ),
    (
        "config-defaults",
        "config defaults --json",
        "get_default_server_settings",
        {"ai_provider": "gemini"},
    ),
    (
        "filter-presets",
        "config filter-presets list --json",
        "list_filter_presets",
        [{"id": 3, "name": "Storage"}],
    ),
    (
        "filters-facets",
        "filters facets --json",
        "get_filter_facets",
        {"facets": [{"id": "platform"}]},
    ),
]


class TestJsonContract:
    @pytest.mark.parametrize(
        ("cmd", "method", "payload"),
        [(cmd, method, payload) for _, cmd, method, payload in _JSON_CONTRACT_CASES],
        ids=[name for name, _, _, _ in _JSON_CONTRACT_CASES],
    )
    def test_json_output_contract(self, mock_client, cmd, method, payload):
        """Every CLI command group honors --json and preserves exact payload types."""
        getattr(mock_client, method).return_value = payload
        result = _invoke(cmd)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == payload
        getattr(mock_client, method).assert_called_once()

    def test_json_synthetic_envelopes_and_file_commands(self, mock_client, tmp_path):
        mock_client.delete_filter_preset.return_value = None
        r_del = _invoke("config filter-presets delete 3 --json")
        assert r_del.exit_code == 0 and json.loads(r_del.output) == {"deleted": 3}

        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.analyze_file.return_value = {"status": "queued", "job_id": "j1"}
        r_file = _invoke(
            ["--json", "analyze", "--source", "file", "--file", str(xml_file)]
        )
        assert r_file.exit_code == 0 and json.loads(r_file.output)["job_id"] == "j1"

        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.return_value = _ready()
        with patch("time.sleep"):
            r_chat = _invoke("--json chat init job-1 -p openai -m m")
        assert r_chat.exit_code == 0 and json.loads(r_chat.output)["ready"] is True

        html_file = tmp_path / "report.html"
        html_file.write_text("<html>report</html>", encoding="utf-8")
        mock_client.save_admin_chat_artifact.return_value = {"artifact_id": "abc-123"}
        r_save = _invoke(["--json", "admin-chat", "save-artifact", str(html_file)])
        assert (
            r_save.exit_code == 0
            and json.loads(r_save.output)["artifact_id"] == "abc-123"
        )

        out_file = tmp_path / "downloaded.html"
        mock_client.download_admin_chat_artifact.return_value = b"<html>report</html>"
        r_dl = _invoke(
            [
                "--json",
                "admin-chat",
                "download-artifact",
                "abc-123",
                "-o",
                str(out_file),
            ]
        )
        assert r_dl.exit_code == 0
        assert json.loads(r_dl.output) == {
            "path": str(out_file),
            "size": len(b"<html>report</html>"),
        }

    @pytest.mark.parametrize(
        ("cmd", "method", "payload"),
        [
            (
                "--json admin settings test jenkins",
                "test_integration",
                {"ok": False, "message": "refused"},
            ),
            (
                "--json user tokens test jira",
                "test_user_token",
                {"ok": False, "message": "Profile Settings"},
            ),
            (
                "--json admin server-providers add --provider google --api-key g-4 --verification-model m",
                "admin_add_server_provider",
                {"outcome": "rejected", "ok": False, "message": "bad"},
            ),
            (
                "--json admin server-providers rotate-key --provider google --api-key g-5 --verification-model m",
                "admin_rotate_server_provider_key",
                {"outcome": "inconclusive", "ok": False, "message": "retry"},
            ),
        ],
        ids=["settings-test", "user-tokens-test", "provider-add", "provider-rotate"],
    )
    def test_json_failure_payload_still_exits_nonzero(
        self, mock_client, cmd, method, payload
    ):
        """--json prints the failure payload AND preserves exit code 1."""
        getattr(mock_client, method).return_value = payload
        result = _invoke(cmd)
        assert result.exit_code == 1 and json.loads(result.output) == payload


# ===========================================================================
# 2. Core Commands, Global Flags, Config & Error Handling
# ===========================================================================


class TestCoreAndGlobalOptions:
    def test_register_and_rotate_key(self, mock_client):
        mock_client.register.return_value = {
            "username": "testuser",
            "api_key": "rootcoz_abc123",  # pragma: allowlist secret
        }
        res = _invoke("register testuser")
        assert (
            res.exit_code == 0
            and "rootcoz_abc123" in res.output
            and "Save this API key" in res.output
        )
        mock_client.register.assert_called_once_with(username="testuser")

        mock_client.register.return_value = {"username": "testuser"}
        assert _invoke("register testuser").exit_code == 1
        mock_client.register.side_effect = RootCozError(
            400, "Username 'admin' is reserved"
        )
        assert _invoke("register admin").exit_code == 1

        mock_client.rotate_key.return_value = {
            "username": "testuser",
            "new_api_key": "rootcoz_newkey123",  # pragma: allowlist secret
        }
        rot = _invoke("auth rotate-key")
        assert (
            rot.exit_code == 0
            and "rootcoz_newkey123" in rot.output
            and "Save this API key" in rot.output
        )
        mock_client.rotate_key.return_value = {"username": "testuser"}
        assert _invoke("auth rotate-key").exit_code == 1

    def test_health_and_version(self, mock_client):
        mock_client.health.return_value = {"status": "healthy"}
        assert "healthy" in _invoke("health").output

        mock_client.version.return_value = {"version": "4.5.0"}
        assert _invoke("version").output.strip() == "RootCoz v4.5.0"

        # #520: build label matches the sidebar footer line.
        mock_client.version.return_value = {
            "version": "4.5.0",
            "build": {"commit": "d6a1f3c", "ref": "latest", "label": "latest@d6a1f3c"},
        }
        assert _invoke("version").output.strip() == "RootCoz v4.5.0 · latest@d6a1f3c"

    def test_server_flag_and_missing_server(self):
        with (
            patch("rootcoz.cli.main._get_client") as mock_get,
            patch("rootcoz.cli.main._state", {}) as mock_state,
        ):
            mock_get.return_value.health.return_value = {"status": "healthy"}
            assert _invoke("--server http://custom:9000 health").exit_code == 0
            assert mock_state.get("server_url") == "http://custom:9000"

        bad_opt = _invoke(f"--server-url {_TEST_SERVER} results list")
        assert bad_opt.exit_code == 2 and "No such option" in bad_opt.output

        with (
            patch("rootcoz.cli.main._state", {}),
            patch.dict(os.environ, host_env(), clear=True),
            patch("rootcoz.cli.main.get_server_config", return_value=None),
        ):
            missing = _invoke("health")
            assert missing.exit_code == 1 and "No server specified" in missing.output

    @pytest.mark.parametrize(
        ("cmd", "env", "cfg", "expected_verify_ssl", "expected_api_key"),
        [
            (
                "health",
                {"ROOTCOZ_SERVER": _TEST_SERVER, "ROOTCOZ_USERNAME": ""},
                None,
                True,
                "",
            ),
            (
                "--no-verify-ssl health",
                {"ROOTCOZ_SERVER": _TEST_SERVER, "ROOTCOZ_USERNAME": ""},
                None,
                False,
                "",
            ),
            (
                "health",
                {
                    "ROOTCOZ_SERVER": _TEST_SERVER,
                    "ROOTCOZ_NO_VERIFY_SSL": "true",
                    "ROOTCOZ_USERNAME": "",
                },
                None,
                False,
                "",
            ),
            (
                "--api-key my-secret-key health",
                {"ROOTCOZ_SERVER": _TEST_SERVER, "ROOTCOZ_USERNAME": ""},
                None,
                True,
                "my-secret-key",
            ),  # pragma: allowlist secret
            (
                "health",
                {},
                ServerConfig(
                    url=_TEST_SERVER,
                    api_key="config-key",  # pragma: allowlist secret
                ),
                True,
                "config-key",
            ),
            (
                "--api-key cli-key health",
                {},
                ServerConfig(
                    url=_TEST_SERVER,
                    api_key="config-key",  # pragma: allowlist secret
                ),
                True,
                "cli-key",
            ),
        ],
        ids=[
            "default-ssl",
            "cli-no-ssl",
            "env-no-ssl",
            "cli-key",
            "cfg-key",
            "cli-overrides-cfg-key",
        ],
    )
    def test_client_ssl_and_api_key_precedence(
        self, cmd, env, cfg, expected_verify_ssl, expected_api_key
    ):
        server_cfg = cfg or ServerConfig(url=_TEST_SERVER)
        with (
            patch("rootcoz.cli.main._state", {}),
            patch.dict(os.environ, env, clear=True),
            patch("rootcoz.cli.main.get_server_config", return_value=server_cfg),
            patch("rootcoz.cli.main.RootCozClient") as mock_cls,
        ):
            mock_cls.return_value.health.return_value = {"status": "healthy"}
            assert _invoke(cmd).exit_code == 0
            mock_cls.assert_called_once_with(
                server_url=_TEST_SERVER,
                username="",
                verify_ssl=expected_verify_ssl,
                api_key=expected_api_key,
            )

    @pytest.mark.parametrize(
        ("cmd", "method", "exc", "expected_in", "expected_absent"),
        [
            (
                "health",
                "health",
                RootCozError(0, "Connection refused"),
                ["connection refused"],
                [],
            ),
            ("health", "health", ConnectionError("server down"), ["unreachable"], []),
            (
                "results show nope",
                "get_result",
                RootCozError(404, "Job not found"),
                ["404"],
                [],
            ),
            (
                "results delete j1",
                "delete_job",
                RootCozError(401, "Register first"),
                ["--api-key", "rootcoz_api_key"],
                [],
            ),
            (
                "results delete j1",
                "delete_job",
                RootCozError(403, "Admin access required"),
                ["admin access", "--api-key"],
                [],
            ),
            (
                "comments add j1 --test t -m hi",
                "add_comment",
                RootCozError(403, "Contact admin for allow list."),
                ["allow list"],
                ["--api-key"],
            ),
            (
                "reports totals",
                "report_totals",
                RootCozError(403, "Ask admin to grant can_view_reports."),
                ["can_view_reports", "set-can-view-reports"],
                ["--api-key"],
            ),
        ],
        ids=[
            "conn-refused",
            "unreachable",
            "404",
            "401-hint",
            "403-admin",
            "403-allow-list",
            "403-reports",
        ],
    )
    def test_error_handling_and_hints(
        self, mock_client, cmd, method, exc, expected_in, expected_absent
    ):
        getattr(mock_client, method).side_effect = exc
        res = _invoke(cmd)
        assert res.exit_code != 0
        for s in expected_in:
            assert s in res.output.lower()
        for s in expected_absent:
            assert s not in res.output

    @pytest.mark.parametrize(
        ("cmd", "exit_code", "expected"),
        [
            ("config completion zsh", 0, "~/.zshrc"),
            ("config completion bash", 0, "~/.bashrc"),
            ("config completion", 0, "~/.zshrc"),
            ("config completion fish", 1, "Unsupported shell"),
        ],
    )
    def test_config_completion(self, cmd, exit_code, expected):
        res = _invoke(cmd)
        assert res.exit_code == exit_code and expected in res.output
        if exit_code == 0:
            assert "--show-completion" in res.output

    def test_config_defaults_human_and_error(self, mock_client):
        mock_client.get_default_server_settings.return_value = {
            "ai_provider": "gemini",
            "ai_model": "gemini-2.5-pro",
            "jira_cloud_url": "https://jira.example.com",
        }
        res = _invoke("config defaults")
        assert res.exit_code == 0 and "ai_provider: gemini" in res.output
        assert "jira_cloud_url: https://jira.example.com" in res.output
        mock_client.get_default_server_settings.side_effect = RootCozError(401, "Auth")
        assert _invoke("config defaults").exit_code == 1

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (
                {
                    "version": "4.7.0",
                    "server_version": "4.6.0",
                    "update_available": True,
                    "html_url": "https://github.com/myk-org/rootcoz/releases/tag/v4.7.0",
                },
                [
                    "Latest release: 4.7.0",
                    "Server version: 4.6.0",
                    "Update available: yes",
                    "v4.7.0",
                ],
            ),
            (
                {
                    "version": "4.7.0",
                    "server_version": "4.7.0",
                    "update_available": False,
                },
                ["Update available: no"],
            ),
            (
                {
                    "version": "4.7.0",
                    "server_version": "unknown",
                    "update_available": None,
                },
                ["Update available: unknown (server version not determined)"],
            ),
            (
                {"version": "", "server_version": "4.6.0", "update_available": None},
                ["Latest release: unavailable (GitHub unreachable)"],
            ),
        ],
        ids=["update-available", "up-to-date", "unknown-server", "unreachable"],
    )
    def test_release_command(self, mock_client, payload, expected):
        mock_client.get_latest_release.return_value = {
            "name": "",
            "body": "",
            "published_at": "",
            "html_url": "",
            **payload,
        }
        res = _invoke("release")
        assert res.exit_code == 0
        for line in expected:
            assert line in res.output
        mock_client.get_latest_release.assert_called_once_with()

    def test_subcommand_help_works_without_server_while_value_arg_does_not_bypass(self):
        with (
            patch("rootcoz.cli.main._state", {}),
            patch.dict(os.environ, host_env(), clear=True),
            patch("rootcoz.cli.main.get_server_config", return_value=None),
        ):
            for cmd in (
                "create-issue --help",
                "results delete --help",
                "delete-attachment --help",
                "results --help",
            ):
                assert _invoke(cmd).exit_code == 0, cmd
            no_args = _invoke("results")
            assert (
                "Usage:" in no_args.output
                and "No server specified" not in no_args.output
            )

            # Passing --help as the value of --body must NOT bypass server check.
            not_help = _invoke(
                "create-issue job-1 --test t --type github --title T --body --help"
            )
            assert not_help.exit_code == 1 and "No server specified" in not_help.output


# ===========================================================================
# 3. Results, Dashboard, Status, Reviews & Child Scope Validation
# ===========================================================================

_CHILD_SCOPE_COMMANDS: list[tuple[str, str]] = [
    ("results set-reviewed job-1 --test t --reviewed", "set_reviewed"),
    ("results set-tracked-in job-1 --test t --url https://x/1", "set_tracked_in"),
    ("classify t --type FLAKY --job-id job-1", "classify_test"),
    ("comments add job-1 --test t --message m", "add_comment"),
    ("preview-issue job-1 --test t --type github", "preview_github_issue"),
    (
        "create-issue job-1 --test t --type github --title T --body B",
        "create_github_issue",
    ),
    (
        "override-classification job-1 --test t --classification 'CODE ISSUE'",
        "override_classification",
    ),
    ("override-pattern job-1 --test t --pattern NEW", "override_pattern"),
]


class TestResultsAndDashboard:
    def test_results_list_and_fields(self, mock_client):
        mock_client.list_results.return_value = [
            {
                "job_id": "abc-123",
                "status": "completed",
                "jenkins_url": "https://j/1/",
                "created_at": "2026-03-18",
            }
        ]
        assert "abc-123" in _invoke("results list").output

        mock_client.list_results.return_value = []
        assert _invoke("results list --analysis-state submitted").exit_code == 0
        mock_client.list_results.assert_called_with(
            limit=50, analysis_state="submitted"
        )

        mock_client.list_result_fields.return_value = {
            "fields": ["job_id", "status", "result.summary"]
        }
        rf = _invoke("results fields")
        assert (
            rf.exit_code == 0
            and "job_id" in rf.output
            and "result.summary" in rf.output
        )

    @pytest.mark.parametrize(
        ("extra", "payload", "expected_fields", "expected_in"),
        [
            (
                "",
                {
                    "job_id": "abc-123",
                    "status": "completed",
                    "result": {"summary": "1 fail"},
                },
                None,
                ["abc-123"],
            ),
            (
                "",
                {
                    "job_id": "abc-123",
                    "status": "completed",
                    "graft_estimated_tokens_saved": 42,
                    "reanalyzed_to_job_ids": ["new-1", "new-2"],
                    "result": {"summary": "done"},
                },
                None,
                [
                    "graft estimated tokens saved",
                    "42",
                    "Re-analyzed into: new-1, new-2",
                ],
            ),
            (
                "--fields result.failures.test_name,result.failures.reviewed_at",
                {
                    "job_id": "abc-123",
                    "result": {
                        "failures": [
                            {
                                "test_name": "test_a",
                                "reviewed_at": "2026-01-02T03:04:05.000006Z",
                            }
                        ]
                    },
                },
                "result.failures.test_name,result.failures.reviewed_at",
                ["2026-01-02T03:04:05.000006Z"],
            ),
        ],
        ids=["basic", "graft-and-forward-links", "fields-reviewed-at"],
    )
    def test_results_show_variants(
        self, mock_client, extra, payload, expected_fields, expected_in
    ):
        mock_client.get_result.return_value = payload
        res = _invoke(f"results show abc-123 {extra}".strip())
        assert res.exit_code == 0
        mock_client.get_result.assert_called_once_with(
            "abc-123", fields=expected_fields
        )
        for text in expected_in:
            assert text.lower() in res.output.lower()

    @pytest.mark.parametrize(
        ("limit", "payload", "expected_in", "expected_absent"),
        [
            (
                10,
                [
                    {
                        "job_id": "abc-123",
                        "job_name": "example",
                        "build_number": 7,
                        "incomplete_count": 2,
                        "test_names": ["t1", "t2"],
                    }
                ],
                ["abc-123", "example", "2"],
                [],
            ),
            (
                500,
                {
                    "jobs": [],
                    "truncated": True,
                    "truncated_by": "scan_ceiling",
                    "scanned": 5000,
                },
                ["5000", "ceiling"],
                ["--limit"],
            ),
            (
                10,
                {"jobs": [], "truncated": True, "truncated_by": "limit", "scanned": 42},
                ["42", "raise --limit"],
                [],
            ),
            (
                5000,
                {
                    "jobs": [],
                    "truncated": True,
                    "truncated_by": "limit",
                    "scanned": 500,
                },
                ["cap of 500"],
                ["raise --limit"],
            ),
        ],
        ids=["rows", "scan-ceiling", "limit-under-cap", "limit-above-cap"],
    )
    def test_results_incomplete_and_truncation_hints(
        self, mock_client, limit, payload, expected_in, expected_absent
    ):
        mock_client.list_incomplete_analyses.return_value = payload
        res = _invoke(f"results incomplete --limit {limit}")
        assert res.exit_code == 0
        mock_client.list_incomplete_analyses.assert_called_once_with(limit=limit)
        for text in expected_in:
            assert text in res.output
        for text in expected_absent:
            assert text not in res.output

    def test_results_delete_and_tests_subcommands(self, mock_client):
        mock_client.delete_job.return_value = {"status": "deleted", "job_id": "abc-123"}
        assert "deleted" in _invoke("results delete abc-123").output.lower()

        mock_client.delete_jobs_bulk.return_value = {
            "deleted": ["abc"],
            "failed": [{"job_id": "def", "reason": "not found"}],
            "total": 2,
        }
        rb = _invoke("results delete abc def")
        assert (
            rb.exit_code == 0
            and "Deleted 1 of 2 jobs" in rb.output
            and "Failed: def" in rb.output
        )
        mock_client.delete_jobs_bulk.assert_called_once_with(["abc", "def"])

        mock_client.dashboard.return_value = [{"job_id": "a"}, {"job_id": "b"}]
        mock_client.delete_jobs_bulk.return_value = {
            "deleted": ["a", "b"],
            "failed": [],
            "total": 2,
        }
        assert "Deleted 2 of 2 jobs" in _invoke("results delete --all --confirm").output
        mock_client.dashboard.return_value = []
        assert "No jobs to delete" in _invoke("results delete --all --confirm").output

        mock_client.get_test_entries.return_value = {
            "entries": [{"test_name": "test_a", "duration": 0.1, "status": "passed"}],
            "total": 1,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }
        assert "test_a" in _invoke("results tests abc-123 --status passed").output
        mock_client.get_test_entries.assert_called_with(
            "abc-123",
            status=["passed"],
            child_job_name=None,
            child_build_number=None,
            offset=0,
            limit=50,
        )
        mock_client.get_test_entries.return_value = {
            "entries": [],
            "total": 0,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }
        assert "No test entries" in _invoke("results tests abc-123").output

    def test_results_full_single_filters_tracked_in_and_pagination(self, mock_client):
        mock_client.get_full_result.return_value = _full_result_payload(
            "abc-123",
            reviewed_at="2026-01-02T03:04:05.000006Z",
            tracked_in={
                "test_a": [
                    {
                        "tracked_in_url": "https://github.com/o/r/issues/9",
                        "tracked_in_type": "github",
                        "tracked_in_by": "alice",
                    }
                ]
            },
            tests={
                "entries": [{"test_name": "t1", "duration": 0.1, "status": "passed"}],
                "total": 3,
                "offset": 0,
                "limit": 1,
                "has_more": True,
            },
        )
        res = _invoke(
            "results full abc-123 --status failed --child-job runner --child-build 7 --offset 10 --limit 1"
        )
        assert (
            res.exit_code == 0
            and "pipe #42" in res.output
            and "10 passed" in res.output
        )
        assert "by alice, first reviewed 2026-01-02T03:04:05.000006Z" in res.output
        assert (
            "Tracked In:" in res.output
            and "test_a: https://github.com/o/r/issues/9" in res.output
        )
        assert "--offset 1" in res.output
        mock_client.get_full_result.assert_called_once_with(
            "abc-123",
            status=["failed"],
            child_job_name="runner",
            child_build_number=7,
            offset=10,
            limit=1,
        )

    @pytest.mark.parametrize(
        ("args", "expected_ids"),
        [
            ("a b", ["a", "b"]),
            ("--job-ids a --job-ids b", ["a", "b"]),
            ("--job-ids a,b", ["a", "b"]),
            ("a b --job-ids b,c", ["a", "b", "c"]),
        ],
        ids=["positionals", "repeated-opt", "comma-opt", "dedupe-order"],
    )
    def test_results_full_batch_id_parsing_and_rendering(
        self, mock_client, args, expected_ids
    ):
        ts = "2026-01-02T03:04:05.000006Z"
        mock_client.get_full_results.return_value = {
            "jobs": [
                _full_result_payload(jid, include_tests=False, reviewed_at=ts)
                for jid in expected_ids
            ],
            "missing": ["gone-1"],
            "forbidden": [],
        }
        res = _invoke(f"results full {args}")
        assert res.exit_code == 0
        mock_client.get_full_results.assert_called_once_with(expected_ids)
        mock_client.get_full_result.assert_not_called()
        assert res.output.count("10 passed") == len(expected_ids)
        assert res.output.count(f"by alice, first reviewed {ts}") == len(expected_ids)
        assert "Tests (" not in res.output and "Missing ids: gone-1" in res.output

    def test_results_full_single_comma_no_ids_and_batch_flag_rejection(
        self, mock_client
    ):
        # Single positional with comma is NOT split.
        mock_client.get_full_result.return_value = _full_result_payload("a,b")
        assert _invoke("results full a,b").exit_code == 0
        mock_client.get_full_result.assert_called_once_with(
            "a,b",
            status=None,
            child_job_name=None,
            child_build_number=None,
            offset=0,
            limit=50,
        )
        assert _invoke("results full").exit_code == 1

        # Explicit default filter flags are still intent and rejected in batch mode.
        for flag in (
            "--status passed",
            "--child-job c",
            "--child-build 0",
            "--offset 0",
            "--limit 50",
            "--limit 1",
        ):
            r = _invoke(f"results full a b {flag}")
            assert r.exit_code == 1 and flag.split()[0] in r.output
        mock_client.get_full_results.assert_not_called()

    def test_review_status_and_set_reviewed_attribution(self, mock_client):
        mock_client.get_review_status.return_value = {
            "total_failures": 5,
            "reviewed_count": 3,
            "comment_count": 2,
        }
        assert _invoke("results review-status job-1").exit_code == 0
        mock_client.get_review_status.assert_called_once_with("job-1")

        mock_client.set_reviewed.return_value = {
            "status": "ok",
            "reviewed_by": "alice",
            "reviewed_at": "2026-01-02T03:04:05.000006Z",
        }
        r_on = _invoke(
            "results set-reviewed job-1 --test test_a --reviewed --child-job child-runner --child-build 5"
        )
        assert r_on.exit_code == 0
        assert (
            "Marked as reviewed (alice, first reviewed 2026-01-02T03:04:05.000006Z)"
            in r_on.output
        )
        mock_client.set_reviewed.assert_called_once_with(
            job_id="job-1",
            test_name="test_a",
            reviewed=True,
            child_job_name="child-runner",
            child_build_number=5,
        )

        mock_client.set_reviewed.return_value = {
            "status": "ok",
            "reviewed_by": "",
            "reviewed_at": None,
        }
        r_off = _invoke("results set-reviewed job-1 --test test_a --not-reviewed")
        assert (
            r_off.exit_code == 0
            and "not reviewed" in r_off.output.lower()
            and " on " not in r_off.output
        )

    @pytest.mark.parametrize(
        ("payload", "expected_lines", "expect_failed"),
        [
            (
                {
                    "enrichments": {
                        "c1": [{"kind": "pr"}],
                        "c2": [{"kind": "t"}, {"kind": "p"}],
                    },
                    "failed": False,
                },
                ["Enriched 2 comment(s).", "Status badges: 3."],
                False,
            ),
            (
                {"enrichments": {}, "failed": False},
                ["Enriched 0 comment(s).", "Status badges: 0."],
                False,
            ),
            (
                {"enrichments": {}, "failed": True},
                [
                    "Enriched 0 comment(s).",
                    "Status badges: 0.",
                    "Some lookups failed; these counts may be incomplete.",
                ],
                True,
            ),
            (
                {"enrichments": {"c1": [{"kind": "pr"}]}},
                ["Enriched 1 comment(s).", "Status badges: 1."],
                False,
            ),
        ],
        ids=["populated", "empty", "failed-lookup", "legacy-no-failed"],
    )
    def test_enrich_comments(self, mock_client, payload, expected_lines, expect_failed):
        mock_client.enrich_comments.return_value = payload
        res = _invoke("results enrich-comments job-1")
        assert res.exit_code == 0
        assert res.output.split("\n")[: len(expected_lines)] == expected_lines
        assert ("Some lookups failed" in res.output) is expect_failed

    @pytest.mark.parametrize(
        ("extra", "expect_filtered", "expected_kwargs"),
        [
            ("", False, {}),
            ("--test-name-mode exact", False, {}),
            ("--test-result all", False, {}),
            (
                "--test-name login --test-name-mode exact",
                True,
                {"test_name": "login", "test_name_mode": "exact"},
            ),
            (
                "--exclude-tag nightly --exclude-tag smoke",
                True,
                {"exclude_labels": ["nightly", "smoke"]},
            ),
            ("--test-result has_failures", True, {"test_result": "has_failures"}),
            (
                "--submitted-by Yuli --label nightly",
                True,
                {"submitted_by": ["Yuli"], "labels": ["nightly"]},
            ),
            ("--review-status not_reviewed", True, {"review_status": "not_reviewed"}),
            (
                "--review-status partially_reviewed",
                True,
                {"review_status": "partially_reviewed"},
            ),
            (
                "--review-status has_unreviewed",
                True,
                {"review_status": "has_unreviewed"},
            ),
            (
                "--review-status fully_reviewed",
                True,
                {"review_status": "fully_reviewed"},
            ),
        ],
        ids=[
            "default",
            "mode-alone",
            "result-all",
            "test-name",
            "exclude-tags",
            "has-failures",
            "submitted-by",
            "not_reviewed",
            "partially_reviewed",
            "has_unreviewed",
            "fully_reviewed",
        ],
    )
    def test_dashboard_endpoint_routing(
        self, mock_client, extra, expect_filtered, expected_kwargs
    ):
        mock_client.dashboard.return_value = [
            {
                "job_id": "abc-123",
                "job_name": "test-job",
                "status": "completed",
                "failure_count": 5,
                "reviewed_count": 3,
                "comment_count": 2,
                "created_at": "2024-01-15T10:00:00",
            }
        ]
        mock_client.dashboard_filtered.return_value = {"jobs": [], "total": 0}
        res = _invoke(f"results dashboard {extra}".strip())
        assert res.exit_code == 0, res.output
        if expect_filtered:
            mock_client.dashboard.assert_not_called()
            kwargs = mock_client.dashboard_filtered.call_args.kwargs
            for k, v in expected_kwargs.items():
                assert kwargs[k] == v
        else:
            mock_client.dashboard_filtered.assert_not_called()
            mock_client.dashboard.assert_called_once_with(limit=500)

    def test_dashboard_submitted_by_repeatable_and_lookups(self, mock_client):
        seen: list[list[str]] = []

        def handler(request):
            assert request.url.path == "/api/dashboard/filtered"
            seen.append(request.url.params.get_list("submitted_by"))
            return httpx.Response(200, json={"jobs": [], "total": 0})

        with patch(
            "rootcoz.cli.main._get_client", return_value=make_test_client(handler)
        ):
            assert (
                _invoke(
                    "results dashboard --submitted-by Yuli --submitted-by mya"
                ).exit_code
                == 0
            )
        assert seen == [["Yuli", "mya"]]

        mock_client.dashboard_submitters.return_value = ["Yuli", "myakove"]
        assert _invoke("results submitters").output.split("\n")[:2] == [
            "Yuli",
            "myakove",
        ]

        mock_client.failed_test_names.return_value = [
            {"test_name": "tests.login.test_one", "failure_count": 3}
        ]
        assert (
            "tests.login.test_one" in _invoke("results test-names --query login").output
        )
        mock_client.failed_test_names.assert_called_once_with(q="login", limit=20)

    def test_status_variants_and_202_queue_line(self, mock_client):
        mock_client.get_result.return_value = {"job_id": "abc", "status": "running"}
        r1 = _invoke("status abc")
        assert (
            r1.exit_code == 0
            and "running" in r1.output.lower()
            and "Reanalyzed from" not in r1.output
        )

        mock_client.get_result.return_value = {
            "job_id": "new-job",
            "status": "completed",
            "reanalyzed_from_job_id": "old-job",
            "origin_job_name": "Original Job",
        }
        r2 = _invoke("status new-job")
        assert (
            r2.exit_code == 0
            and "Reanalyzed from:" in r2.output
            and "Original Job" in r2.output
        )

        def handler(request):
            assert request.url.path == "/results/queued-job"
            return httpx.Response(
                202,
                json={
                    "job_id": "queued-job",
                    "status": "pending",
                    "queue": {
                        "position": 1,
                        "running": 1,
                        "limit": 1,
                        "message": "waiting for a free analysis slot (1 running, limit 1)",
                    },
                },
            )

        with patch(
            "rootcoz.cli.main._get_client", return_value=make_test_client(handler)
        ):
            rq = _invoke("status queued-job")
        assert (
            rq.exit_code == 0
            and "Queue: waiting for a free analysis slot (1 running, limit 1)"
            in rq.output
        )

    @pytest.mark.parametrize(("cmd", "method"), _CHILD_SCOPE_COMMANDS)
    def test_child_scope_validation(self, mock_client, cmd, method):
        """--child-build requires --child-job and must be non-negative."""
        r1 = _invoke(f"{cmd} --child-build 7")
        assert r1.exit_code == 1 and "--child-build requires --child-job" in r1.output
        r2 = _invoke(f"{cmd} --child-build -1")
        assert r2.exit_code == 1 and "--child-build must be non-negative" in r2.output
        getattr(mock_client, method).assert_not_called()

    def test_set_tracked_in_child_scope(self, mock_client):
        mock_client.set_tracked_in.return_value = {
            "tracked_in_url": "https://x/1",
            "tracked_in_type": "jira",
        }
        assert (
            _invoke(
                "results set-tracked-in job-1 --test t --url https://x/1 --child-job c --child-build 5"
            ).exit_code
            == 0
        )
        assert mock_client.set_tracked_in.call_args.kwargs["child_build_number"] == 5
        assert (
            _invoke(
                "results set-tracked-in job-1 --test t --url https://x/1 --child-job c"
            ).exit_code
            == 0
        )
        assert mock_client.set_tracked_in.call_args.kwargs["child_build_number"] == 0


# ===========================================================================
# 4. Analyze & Submit Commands (consolidates 13 fragmented analyze classes)
# ===========================================================================


class TestAnalyzeCommands:
    _ANALYZE_RESPONSE: ClassVar[dict[str, Any]] = {"status": "queued", "job_id": "j1"}

    def test_analyze_submit_and_results_analyze_with_metadata(
        self, mock_client, tmp_path
    ):
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        res = _invoke(
            "analyze --job-name my-job --build-number 42 --team storage-platform --tier 2 --version 5.1"
        )
        assert res.exit_code == 0 and "j1" in res.output
        kw = mock_client.analyze.call_args.kwargs
        assert (kw["team"], kw["tier"], kw["version"]) == (
            "storage-platform",
            "2",
            "5.1",
        )

        # submit (raw + file) forwards metadata and never calls analyze
        mock_client.analyze.reset_mock()
        mock_client.submit.return_value = {"status": "queued", "job_id": "sub-1"}
        res_sub = _invoke(
            [
                "submit",
                "--source",
                "raw",
                "--failures",
                '[{"test_name": "t1", "error_message": "e"}]',
                "--team",
                "storage-platform",
                "--tier",
                "2",
                "--version",
                "5.1",
            ]
        )
        assert res_sub.exit_code == 0
        mock_client.analyze.assert_not_called()
        raw_kw = mock_client.submit.call_args.kwargs
        assert (raw_kw["team"], raw_kw["tier"], raw_kw["version"]) == (
            "storage-platform",
            "2",
            "5.1",
        )

        xml_path = tmp_path / "junit.xml"
        xml_path.write_text("<testsuites/>", encoding="utf-8")
        mock_client.submit_file.return_value = {"status": "queued", "job_id": "sub-f1"}
        res_f = _invoke(
            [
                "submit",
                "--source",
                "file",
                "--file",
                str(xml_path),
                "--team",
                "storage-platform",
                "--tier",
                "2",
                "--version",
                "5.1",
            ]
        )
        assert res_f.exit_code == 0
        f_kw = mock_client.submit_file.call_args.kwargs
        assert (f_kw["team"], f_kw["tier"], f_kw["version"]) == (
            "storage-platform",
            "2",
            "5.1",
        )

        mock_client.analyze_submitted.return_value = {
            "status": "queued",
            "job_id": "job-1",
        }
        assert _invoke("results analyze job-1").exit_code == 0
        mock_client.analyze_submitted.assert_called_once_with("job-1")

    @pytest.mark.parametrize(
        ("flags", "expected"),
        [
            (
                "--provider claude --model opus-4",
                {"ai_provider": "claude", "ai_model": "opus-4"},
            ),
            (
                "--jenkins-url https://jenkins.local",
                {"jenkins_url": "https://jenkins.local"},
            ),
            (
                f"--jenkins-user admin --jenkins-password {_FAKE_JENKINS_PASSWORD}",
                {"jenkins_user": "admin", "jenkins_password": _FAKE_JENKINS_PASSWORD},
            ),
            (
                "--tests-repo-url https://github.com/org/tests",
                {"tests_repo_url": "https://github.com/org/tests"},
            ),
            (
                "--jira-project-key PROJ --jira-max-results 25",
                {"jira_project_key": "PROJ", "jira_max_results": 25},
            ),
            (
                f"--github-token {_FAKE_GITHUB_CLI_TOKEN}",
                {"github_token": _FAKE_GITHUB_CLI_TOKEN},
            ),
            (
                "--raw-prompt extra --issue-prompt custom",
                {"raw_prompt": "extra", "issue_prompt": "custom"},
            ),
            (
                "--ai-call-timeout 10 --jenkins-timeout 60 --jenkins-artifacts-max-size-mb 50 --max-concurrent 5",
                {
                    "ai_call_timeout": 10,
                    "jenkins_timeout": 60,
                    "jenkins_artifacts_max_size_mb": 50,
                    "max_concurrent_ai_calls": 5,
                },
            ),
            ("--jira", {"enable_jira": True}),
            ("--no-jira", {"enable_jira": False}),
            ("--jenkins-ssl-verify", {"jenkins_ssl_verify": True}),
            ("--no-jenkins-ssl-verify", {"jenkins_ssl_verify": False}),
            ("--get-job-artifacts", {"get_job_artifacts": True}),
            ("--no-get-job-artifacts", {"get_job_artifacts": False}),
            (
                "--wait --poll-interval 5 --max-wait 30",
                {
                    "wait_for_completion": True,
                    "poll_interval_minutes": 5,
                    "max_wait_minutes": 30,
                },
            ),
            ("--no-wait", {"wait_for_completion": False}),
        ],
        ids=[
            "ai",
            "jenkins-url",
            "jenkins-creds",
            "tests-repo",
            "jira-dest",
            "github-token",
            "prompts",
            "ints",
            "jira-on",
            "jira-off",
            "ssl-on",
            "ssl-off",
            "artifacts-on",
            "artifacts-off",
            "wait-on",
            "wait-off",
        ],
    )
    def test_analyze_option_forwarding(self, mock_client, flags, expected):
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        res = _invoke(f"{_ANALYZE_BASE} {flags}")
        assert res.exit_code == 0, res.output
        kw = mock_client.analyze.call_args.kwargs
        for key, value in expected.items():
            assert kw[key] == value

    def test_analyze_omitted_optional_fields_and_removed_jira_creds(self, mock_client):
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            assert _invoke(_ANALYZE_BASE).exit_code == 0
        kw = mock_client.analyze.call_args.kwargs
        for absent in (
            "jenkins_url",
            "jira_url",
            "github_token",
            "jenkins_ssl_verify",
            "enable_jira",
            "wait_for_completion",
            "max_concurrent_ai_calls",
            "peer_ai_configs",
            "additional_repos",
            "tests_repo_url",
        ):
            assert absent not in kw

        # SECURITY INVARIANT: Jira credentials are Server Settings only, never CLI flags.
        for removed in (
            "--jira-email",
            "--jira-api-token",
            "--jira-pat",
            "--jira-sa-token",
        ):
            r = _invoke(f"{_ANALYZE_BASE} {removed} x")
            assert r.exit_code != 0 and "No such option" in r.output

    def test_analyze_passed_and_skipped_tests_json(self, mock_client):
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        ok = _invoke(
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--passed-tests",
                '[{"test_name": "t_pass", "duration": 0.1, "status": "passed"}]',
                "--skipped-tests",
                '[{"test_name": "t_skip", "duration": 0.0, "status": "skipped"}]',
            ]
        )
        assert ok.exit_code == 0
        kw = mock_client.analyze.call_args.kwargs
        assert kw["passed_tests"][0]["test_name"] == "t_pass"
        assert kw["skipped_tests"][0]["test_name"] == "t_skip"

        for flag in ("--passed-tests", "--skipped-tests"):
            bad = _invoke(f"{_ANALYZE_BASE} {flag} {{bad")
            assert bad.exit_code == 1 and f"{flag} must be valid JSON" in bad.output

    def test_analyze_config_defaults_and_cli_overrides(self):
        full_cfg = ServerConfig(
            url="http://localhost:8000",
            username="dev-user",
            no_verify_ssl=False,
            jenkins_url="https://jenkins.cfg.local",
            jenkins_user="cfg-jenkins-user",
            jenkins_password=_FAKE_JENKINS_PASSWORD,
            jenkins_ssl_verify=False,
            jenkins_timeout=45,
            tests_repo_url="https://github.com/cfg/tests",
            ai_provider="gemini",
            ai_model="2.5-pro",
            ai_call_timeout=20,
            max_concurrent_ai_calls=5,
            jira_project_key="CFG",
            jira_max_results=40,
            enable_jira=True,
            github_token=_FAKE_GITHUB_TOKEN,
            wait_for_completion=True,
            poll_interval_minutes=7,
            max_wait_minutes=90,
            labels="Nightly,CNV",
        )
        res, client = _invoke_analyze_with_cfg(_ANALYZE_BASE, full_cfg)
        assert res.exit_code == 0
        kw = client.analyze.call_args.kwargs
        assert (
            kw["jenkins_url"] == "https://jenkins.cfg.local"
            and kw["jenkins_user"] == "cfg-jenkins-user"
        )
        assert (
            kw["jenkins_password"] == _FAKE_JENKINS_PASSWORD
            and kw["tests_repo_url"] == "https://github.com/cfg/tests"
        )
        assert kw["ai_provider"] == "gemini" and kw["ai_model"] == "2.5-pro"
        assert (
            kw["jira_project_key"] == "CFG" and kw["github_token"] == _FAKE_GITHUB_TOKEN
        )
        assert kw["ai_call_timeout"] == 20 and kw["max_concurrent_ai_calls"] == 5
        assert kw["jira_max_results"] == 40 and kw["jenkins_timeout"] == 45
        assert kw["enable_jira"] is True and kw["jenkins_ssl_verify"] is False
        assert kw["wait_for_completion"] is True and kw["poll_interval_minutes"] == 7
        assert kw["max_wait_minutes"] == 90 and kw["labels"] == ["Nightly", "CNV"]
        for absent in (
            "jira_email",
            "jira_api_token",
            "jira_pat",
            "jira_oauth_access_token",
        ):
            assert absent not in kw

        res_ov, client_ov = _invoke_analyze_with_cfg(
            f"{_ANALYZE_BASE} --provider claude --model opus-4 --jenkins-url https://jenkins.cli.local "
            f"--github-token {_FAKE_GITHUB_CLI_OVERRIDE} --ai-call-timeout 99 --jira-max-results 5 "
            "--jenkins-ssl-verify --label OnlyCLI",
            full_cfg,
        )
        assert res_ov.exit_code == 0
        ov = client_ov.analyze.call_args.kwargs
        assert ov["ai_provider"] == "claude" and ov["ai_model"] == "opus-4"
        assert (
            ov["jenkins_url"] == "https://jenkins.cli.local"
            and ov["github_token"] == _FAKE_GITHUB_CLI_OVERRIDE
        )
        assert ov["jenkins_user"] == "cfg-jenkins-user" and ov["ai_call_timeout"] == 99
        assert (
            ov["jira_max_results"] == 5
            and ov["jenkins_ssl_verify"] is True
            and ov["labels"] == ["OnlyCLI"]
        )

        res_empty, client_empty = _invoke_analyze_with_cfg(
            _ANALYZE_BASE, ServerConfig(url="http://localhost:8000")
        )
        assert res_empty.exit_code == 0
        for absent in ("jenkins_url", "ai_provider", "enable_jira", "github_token"):
            assert absent not in client_empty.analyze.call_args.kwargs

    @pytest.mark.parametrize(
        ("flags", "cfg", "expected_peers", "expected_rounds"),
        [
            (
                [
                    "--peers",
                    "cursor:gpt-5.4-xhigh,gemini:gemini-2.5-pro",
                    "--peer-analysis-max-rounds",
                    "5",
                ],
                ServerConfig(url="http://localhost:8000"),
                [
                    {"ai_provider": "cursor", "ai_model": "gpt-5.4-xhigh"},
                    {"ai_provider": "gemini", "ai_model": "gemini-2.5-pro"},
                ],
                5,
            ),
            ([], ServerConfig(url="http://localhost:8000", peers="   "), None, None),
            (
                [],
                ServerConfig(
                    url="http://localhost:8000",
                    peers="cursor:gpt-5,gemini:2.5-pro",
                    peer_analysis_max_rounds=7,
                ),
                [
                    {"ai_provider": "cursor", "ai_model": "gpt-5"},
                    {"ai_provider": "gemini", "ai_model": "2.5-pro"},
                ],
                7,
            ),
            (
                ["--peers", "claude:opus-4"],
                ServerConfig(url="http://localhost:8000", peers="cursor:gpt-5"),
                [{"ai_provider": "claude", "ai_model": "opus-4"}],
                None,
            ),
            (
                ["--peers", "   "],
                ServerConfig(
                    url="http://localhost:8000", peers="cursor:gpt-5,gemini:2.5-pro"
                ),
                [
                    {"ai_provider": "cursor", "ai_model": "gpt-5"},
                    {"ai_provider": "gemini", "ai_model": "2.5-pro"},
                ],
                None,
            ),
        ],
        ids=[
            "cli-peers-rounds",
            "whitespace-cfg",
            "cfg-default",
            "cli-override",
            "whitespace-cli-fallback",
        ],
    )
    def test_analyze_peer_flags_and_precedence(
        self, flags, cfg, expected_peers, expected_rounds
    ):
        res, client = _invoke_analyze_with_cfg(
            ["analyze", "--job-name", "my-job", "--build-number", "1", *flags], cfg
        )
        assert res.exit_code == 0, res.output
        kw = client.analyze.call_args.kwargs
        if expected_peers is None:
            assert "peer_ai_configs" not in kw
        else:
            assert kw["peer_ai_configs"] == expected_peers
        if expected_rounds is not None:
            assert kw["peer_analysis_max_rounds"] == expected_rounds

    @pytest.mark.parametrize(
        ("flags", "cfg", "expected_msg"),
        [
            (
                "--peers invalid-no-colon",
                ServerConfig(url="http://localhost:8000"),
                "error",
            ),
            (
                "--peer-analysis-max-rounds 0",
                ServerConfig(url="http://localhost:8000"),
                "must be between 1 and 10",
            ),
            (
                "--peer-analysis-max-rounds 11",
                ServerConfig(url="http://localhost:8000"),
                "must be between 1 and 10",
            ),
            (
                "",
                ServerConfig(url="http://localhost:8000", peer_analysis_max_rounds=-1),
                "must be between 1 and 10",
            ),
            (
                "",
                ServerConfig(url="http://localhost:8000", peer_analysis_max_rounds=11),
                "must be between 1 and 10",
            ),
        ],
        ids=["bad-peers", "cli-low", "cli-high", "cfg-low", "cfg-high"],
    )
    def test_analyze_peer_validation_and_bounds(self, flags, cfg, expected_msg):
        res, _ = _invoke_analyze_with_cfg(f"{_ANALYZE_BASE} {flags}".strip(), cfg)
        assert res.exit_code == 1 and expected_msg in res.output.lower()

    def test_analyze_prow_options_config_and_errors(self, mock_client):
        mock_client.analyze.return_value = {"status": "queued", "job_id": "prow-1"}
        res = _invoke(
            "analyze --source prow --job-name periodic-ci-e2e-aws --build-number 1234567890 "
            "--name my-prow --prow-url https://prow.custom.org --gcs-bucket custom-bucket "
            "--gcs-prefix pr-logs/pull/org_repo/99/my-job/42 --provider gemini --model gemini-2.5-pro "
            "--tag nightly --tag regression --label Nightly --label CNV --no-get-job-artifacts"
        )
        assert res.exit_code == 0 and "prow-1" in res.output
        kw = mock_client.analyze.call_args.kwargs
        assert kw["type"] == "prow" and kw["prow_job_name"] == "periodic-ci-e2e-aws"
        assert kw["build_id"] == "1234567890" and kw["name"] == "my-prow"
        assert (
            kw["prow_url"] == "https://prow.custom.org"
            and kw["gcs_bucket"] == "custom-bucket"
        )
        assert kw["gcs_prefix"] == "pr-logs/pull/org_repo/99/my-job/42"
        assert kw["tags"] == ["nightly", "regression"] and kw["labels"] == [
            "Nightly",
            "CNV",
        ]
        assert kw["get_job_artifacts"] is False

        # gcs_prefix is CLI-only (never pulled from config), prow_url/gcs_bucket come from config.
        cfg = ServerConfig(
            url=_TEST_SERVER,
            prow_url="https://prow.example.org",
            gcs_bucket="prow-artifacts",
        )
        r_cfg, c_cfg = _invoke_analyze_with_cfg(
            "analyze --source prow --job-name my-job --build-number 42", cfg
        )
        assert (
            r_cfg.exit_code == 0 and "gcs_prefix" not in c_cfg.analyze.call_args.kwargs
        )
        assert c_cfg.analyze.call_args.kwargs["prow_url"] == "https://prow.example.org"
        assert c_cfg.analyze.call_args.kwargs["gcs_bucket"] == "prow-artifacts"

        assert (
            "--job-name is required"
            in _invoke("analyze --source prow --build-number 42").output
        )
        assert (
            "--build-number is required"
            in _invoke("analyze --source prow --job-name my-job").output
        )

    def test_analyze_and_submit_source_file_and_raw(self, mock_client, tmp_path):
        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.analyze_file.return_value = self._ANALYZE_RESPONSE
        mock_client.submit_file.return_value = self._ANALYZE_RESPONSE
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        mock_client.submit.return_value = self._ANALYZE_RESPONSE

        # File source (analyze + submit) forwards job_name and strips get_job_artifacts
        res_f = _invoke(
            [
                "analyze",
                "--source",
                "file",
                "--file",
                str(xml_file),
                "--job-name",
                "my-junit-suite",
            ]
        )
        assert (
            res_f.exit_code == 0
            and mock_client.analyze_file.call_args.args[0] == "<testsuites/>"
        )
        assert mock_client.analyze_file.call_args.kwargs["job_name"] == "my-junit-suite"
        assert "get_job_artifacts" not in mock_client.analyze_file.call_args.kwargs

        assert (
            _invoke(
                [
                    "submit",
                    "--source",
                    "file",
                    "--file",
                    str(xml_file),
                    "--job-name",
                    "my-junit-suite",
                ]
            ).exit_code
            == 0
        )
        assert mock_client.submit_file.call_args.kwargs["job_name"] == "my-junit-suite"

        # File errors
        mock_client.analyze_file.reset_mock()
        assert (
            "invalid job name"
            in _invoke(
                [
                    "analyze",
                    "--source",
                    "file",
                    "--file",
                    str(xml_file),
                    "--job-name",
                    "../evil",
                ]
            ).output
        )
        assert "--file" in _invoke("analyze --source file").output
        assert (
            "not found"
            in _invoke("analyze --source file --file /nonexistent.xml").output.lower()
        )
        mock_client.analyze_file.assert_not_called()

        # Raw source forwards failures/passed/skipped/job_name and strips jenkins/prow fields
        res_r = _invoke(
            [
                "analyze",
                "--source",
                "raw",
                "--job-name",
                "my-raw-job",
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
                "--passed-tests",
                '[{"test_name": "t.Bar", "duration": 0.1, "status": "passed"}]',
                "--skipped-tests",
                '[{"test_name": "t.Baz", "duration": 0.0, "status": "skipped"}]',
                "--jenkins-url",
                "https://j",
                "--prow-url",
                "https://p",
                "--gcs-bucket",
                "b",
            ]
        )
        assert res_r.exit_code == 0
        rkw = mock_client.analyze.call_args.kwargs
        assert rkw["type"] == "raw" and rkw["job_name"] == "my-raw-job"
        assert (
            rkw["passed_tests"][0]["test_name"] == "t.Bar"
            and rkw["skipped_tests"][0]["test_name"] == "t.Baz"
        )
        for stripped in ("jenkins_url", "prow_url", "gcs_bucket"):
            assert stripped not in rkw

        assert (
            _invoke(
                [
                    "analyze",
                    "--source",
                    "raw",
                    "--passed-tests",
                    '[{"test_name": "t.Bar", "status": "passed"}]',
                ]
            ).exit_code
            == 0
        )
        assert (
            _invoke(
                [
                    "submit",
                    "--source",
                    "raw",
                    "--job-name",
                    "my-raw-job",
                    "--failures",
                    '[{"test_name": "t.Foo", "error_message": "boom"}]',
                ]
            ).exit_code
            == 0
        )
        assert mock_client.submit.call_args.kwargs["job_name"] == "my-raw-job"

        # Raw & general source errors
        mock_client.analyze.reset_mock()
        for bad_name in ("../bad", "", "   "):
            bn = _invoke(
                [
                    "analyze",
                    "--source",
                    "raw",
                    "--job-name",
                    bad_name,
                    "--failures",
                    '[{"test_name": "t", "error_message": "e"}]',
                ]
            )
            assert (
                bn.exit_code == 1
                and "invalid job name" in bn.output
                and "../bad" not in bn.output
            )
        for bad_cmd in (
            "analyze --source raw",
            "analyze --source raw --failures not-json",
            "analyze --source invalid",
            "analyze --source jenkins --build-number 1",
            "analyze --source jenkins --job-name my-job",
        ):
            assert _invoke(bad_cmd).exit_code == 1, bad_cmd
        mock_client.analyze.assert_not_called()

    def test_analyze_additional_repos_and_malformed_url_never_echoes_secret(
        self, mock_client
    ):
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        res = _invoke(
            f"{_ANALYZE_BASE} --additional-repos infra:https://github.com/org/infra,product:https://github.com/org/product"
        )
        assert res.exit_code == 0
        assert mock_client.analyze.call_args.kwargs["additional_repos"] == [
            {"name": "infra", "url": "https://github.com/org/infra", "ref": ""},
            {"name": "product", "url": "https://github.com/org/product", "ref": ""},
        ]

        r_cfg, c_cfg = _invoke_analyze_with_cfg(
            _ANALYZE_BASE,
            ServerConfig(
                url="http://localhost:8000",
                additional_repos="infra:https://github.com/org/infra",
            ),
        )
        assert (
            r_cfg.exit_code == 0
            and c_cfg.analyze.call_args.kwargs["additional_repos"][0]["name"] == "infra"
        )

        assert (
            _invoke(f"{_ANALYZE_BASE} --additional-repos invalid-no-colon").exit_code
            == 1
        )

        # SECURITY INVARIANT: malformed URL reports position & name, NEVER echoes URL/token.
        mock_client.analyze.reset_mock()
        mal = _invoke(
            f"{_ANALYZE_BASE} --additional-repos extra:https://secret-tok@[bad/repo"
        )
        assert mal.exit_code == 1
        assert "Invalid additional repo URL at position 1 for 'extra'" in mal.output
        assert "[bad" not in mal.output and "secret-tok" not in mal.output
        mock_client.analyze.assert_not_called()

    def test_tests_repo_url_explicit_empty_clears_field(self, mock_client, tmp_path):
        """An explicitly passed ``--tests-repo-url ""`` must reach the wire (#562)."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            assert (
                _invoke(
                    [
                        "analyze",
                        "--job-name",
                        "my-job",
                        "--build-number",
                        "1",
                        "--tests-repo-url",
                        "",
                    ]
                ).exit_code
                == 0
            )
        assert mock_client.analyze.call_args.kwargs["tests_repo_url"] == ""

        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.submit_file.return_value = self._ANALYZE_RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            assert (
                _invoke(
                    [
                        "submit",
                        "--source",
                        "file",
                        "--file",
                        str(xml_file),
                        "--tests-repo-url",
                        "",
                    ]
                ).exit_code
                == 0
            )
        assert mock_client.submit_file.call_args.kwargs["tests_repo_url"] == ""

    def test_file_and_raw_build_number_build_url_and_validation(
        self, mock_client, tmp_path
    ):
        xml_file = tmp_path / "junit.xml"
        xml_file.write_text("<testsuite name='s'/>", encoding="utf-8")
        mock_client.submit_file.return_value = {"job_id": "j-1", "status": "queued"}

        for url_flag in ("--build-url", "--ci-build-url"):
            res = _invoke(
                [
                    "submit",
                    "--source",
                    "file",
                    "--file",
                    str(xml_file),
                    "--name",
                    "suite-8.3.3",
                    "--job-name",
                    "suite",
                    "--build-number",
                    "310",
                    url_flag,
                    "https://u:p@ci.example.com/job/suite/310/",  # pragma: allowlist secret
                    "--tag",
                    "REPOSITORY=ga",
                ]
            )
            assert res.exit_code == 0, res.output
            kw = mock_client.submit_file.call_args.kwargs
            assert (
                kw["build_number"] == 310
                and kw["build_url"] == "https://ci.example.com/job/suite/310/"
            )
            assert kw["tags"] == ["REPOSITORY=ga"]

        mock_client.analyze.return_value = {"job_id": "j-2", "status": "queued"}
        res_raw = _invoke(
            [
                "analyze",
                "--source",
                "raw",
                "--failures",
                '[{"test_name":"t1","error_message":"boom"}]',
                "--name",
                "raw-8.3.3",
                "--job-name",
                "raw-suite",
                "--build-number",
                "42",
                "--ci-build-url",
                "https://ci.example.com/job/raw-suite/42/",
            ]
        )
        assert res_raw.exit_code == 0
        assert (
            mock_client.analyze.call_args.kwargs["build_url"]
            == "https://ci.example.com/job/raw-suite/42/"
        )

        mock_client.submit_file.reset_mock()
        for bad_num in ("0", "-3", "abc", str(2**53)):
            assert (
                _invoke(
                    [
                        "submit",
                        "--source",
                        "file",
                        "--file",
                        str(xml_file),
                        "--build-number",
                        bad_num,
                    ]
                ).exit_code
                == 1
            )
        assert (
            _invoke(
                [
                    "submit",
                    "--source",
                    "file",
                    "--file",
                    str(xml_file),
                    "--build-url",
                    "javascript:alert(1)",
                ]
            ).exit_code
            == 1
        )
        assert (
            _invoke(
                "submit --source jenkins --job-name j1 --build-number 5 --build-url https://ci.example.com/1/"
            ).exit_code
            == 1
        )
        mock_client.submit_file.assert_not_called()
        mock_client.submit.assert_not_called()


# ===========================================================================
# 5. History, Classifications, Comments, Mentions, Models, Failures, Exporters
# ===========================================================================


class TestCoreResources:
    def test_history_commands_and_null_fields(self, mock_client):
        mock_client.get_test_history.return_value = {
            "test_name": "tests.TestA.test_one",
            "total_runs": 5,
            "passes": 2,
            "failures": 3,
            "skipped": 0,
            "failure_rate": 0.6,
            "consecutive_failures": 2,
            "last_classification": "PRODUCT BUG",
            "recent_runs": [],
            "comments": [],
        }
        r1 = _invoke("history test tests.TestA.test_one")
        assert (
            r1.exit_code == 0
            and "Total runs: 5" in r1.output
            and "Skipped:" not in r1.output
        )

        mock_client.get_test_history.return_value = {
            "test_name": "tests.TestA.test_skip",
            "total_runs": 4,
            "passes": 4,
            "failures": 0,
            "skipped": 2,
            "failure_rate": 0.0,
            "consecutive_failures": 0,
            "last_classification": "",
            "recent_runs": [],
            "comments": [],
        }
        r2 = _invoke("history test tests.TestA.test_skip")
        assert (
            r2.exit_code == 0
            and "Skipped: 2" in r2.output
            and "Last classification: N/A" in r2.output
        )

        # Null failure_rate / passes handled cleanly
        mock_client.get_test_history.return_value = {
            "test_name": "tests.TestFoo.test_bar",
            "total_runs": 10,
            "failures": 3,
            "passes": None,
            "failure_rate": None,
            "last_classification": "PRODUCT BUG",
            "recent_runs": [],
            "comments": [],
            "consecutive_failures": 3,
        }
        r_null = _invoke("history test tests.TestFoo.test_bar")
        assert (
            r_null.exit_code == 0
            and "Passes:" not in r_null.output
            and "Failure rate: N/A" in r_null.output
        )

        mock_client.search_by_signature.return_value = {
            "signature": "sig-abc",
            "total_occurrences": 5,
            "unique_tests": 2,
            "tests": [{"test_name": "tests.TestA.test_one", "occurrences": 3}],
        }
        assert "sig-abc" in _invoke("history search --signature sig-abc").output

        mock_client.get_job_stats.return_value = {
            "job_name": "ocp-e2e",
            "total_builds_analyzed": 0,
            "builds_with_failures": 0,
            "overall_failure_rate": None,
            "most_common_failures": [],
        }
        assert "ocp-e2e" in _invoke("history stats ocp-e2e").output

        mock_client.get_all_failures.return_value = {
            "failures": [
                {
                    "test_name": "tests.TestA.test_one",
                    "classification": "PRODUCT BUG",
                    "job_name": "ocp-e2e",
                }
            ],
            "total": 1,
            "limit": 50,
            "offset": 0,
        }
        assert "tests.TestA" in _invoke("history failures").output

    @pytest.mark.parametrize(
        ("cmd", "method", "payload"),
        [
            (
                "history test t --exclude-job-id job-99",
                "get_test_history",
                {
                    "test_name": "t",
                    "failures": 0,
                    "failure_rate": None,
                    "last_classification": None,
                    "recent_runs": [],
                    "comments": [],
                },
            ),
            (
                "history search --signature s --exclude-job-id job-99",
                "search_by_signature",
                {
                    "signature": "s",
                    "total_occurrences": 0,
                    "unique_tests": 0,
                    "tests": [],
                },
            ),
            (
                "history stats j --exclude-job-id job-99",
                "get_job_stats",
                {
                    "job_name": "j",
                    "total_builds_analyzed": 0,
                    "builds_with_failures": 0,
                },
            ),
        ],
        ids=["test", "search", "stats"],
    )
    def test_history_exclude_job_id(self, mock_client, cmd, method, payload):
        getattr(mock_client, method).return_value = payload
        assert _invoke(cmd).exit_code == 0
        assert (
            getattr(mock_client, method).call_args.kwargs["exclude_job_id"] == "job-99"
        )

    def test_classify_classifications_provenance_and_comments(self, mock_client):
        mock_client.classify_test.return_value = {"id": 1}
        assert (
            _invoke(
                "classify test_foo --type REGRESSION --reason 'DNS' --job-id j1 --child-job child-runner --child-build 14"
            ).exit_code
            == 0
        )
        kw = mock_client.classify_test.call_args.kwargs
        assert kw["job_name"] == "child-runner" and kw["child_build_number"] == 14

        sig_v1, sig_v2 = "a" * 64, "b" * 64
        mock_client.get_classifications.return_value = {
            "classifications": [
                {
                    "test_name": "t_direct",
                    "classification": "PRODUCT BUG",
                    "reason": "User",
                    "created_by": "alice",
                    "created_at": "2026-12-01",
                    "error_signature": sig_v1,
                    "error_signature_v2": sig_v2,
                    "is_carried_forward": False,
                },
                {
                    "test_name": "t_cf",
                    "classification": "PRODUCT BUG",
                    "reason": "CF",
                    "created_by": "alice",
                    "created_at": "2026-12-02",
                    "error_signature": "legacy-v1",
                    "error_signature_v2": None,
                    "is_carried_forward": True,
                },
            ]
        }
        lst = _invoke("classifications list --parent-job-name parent-job")
        assert (
            lst.exit_code == 0
            and mock_client.get_classifications.call_args.kwargs["parent_job_name"]
            == "parent-job"
        )
        assert "CARRIED FORWARD" in lst.output and "SIGNATURE V2" in lst.output
        assert (
            sig_v1 in lst.output and sig_v2 in lst.output and "None" not in lst.output
        )
        lines = lst.output.splitlines()
        assert " no " in f" {next(ln for ln in lines if 't_direct' in ln)} "
        assert " yes " in f" {next(ln for ln in lines if 't_cf' in ln)} "

        mock_client.get_comments.return_value = {
            "comments": [
                {
                    "id": 1,
                    "test_name": "t1",
                    "comment": "Fixed in PR #42",
                    "username": "alice",
                    "created_at": "2026-03-18",
                }
            ],
            "reviews": {},
        }
        assert "Fixed in PR #42" in _invoke("comments list job-1").output
        mock_client.add_comment.return_value = {"id": 42}
        assert (
            "42" in _invoke("comments add job-1 --test t1 -m 'Opened JIRA-123'").output
        )
        mock_client.delete_comment.return_value = {"status": "deleted"}
        assert "deleted" in _invoke("comments delete job-1 42").output.lower()

    def test_ai_models_command_variants_and_session_support(self, mock_client):
        mock_client.list_ai_models.return_value = {
            "provider": "claude",
            "models": [{"id": "claude-sonnet-4", "name": "Sonnet"}],
        }
        assert "claude-sonnet-4" in _invoke("ai-models --provider claude").output
        mock_client.list_ai_models.return_value = {"provider": "cursor", "models": []}
        assert "No models found" in _invoke("ai-models --provider cursor").output
        mock_client.list_ai_models.return_value = {
            "provider": "xai",
            "models": [],
            "modelListingSupported": False,
        }
        manual = _invoke("ai-models --provider xai")
        assert (
            "Enter a model ID manually" in manual.output
            and "unverified" in manual.output
        )

        # Session support column (yes/no/unknown) + JSON reason passthrough
        mock_client.list_ai_models.return_value = {
            "providers": {
                "EnMaaS": [
                    {
                        "id": "gemini-3.1-pro-preview",
                        "name": "G",
                        "session_supported": False,
                        "session_unsupported_reason": "AI session refused: declare in models.json",
                    },
                    {
                        "id": "rits/zai-org/glm-5-3",
                        "name": "GLM",
                        "session_supported": True,
                    },
                ],
                "openai": [{"id": "gpt-5.6-luna", "name": "Luna"}],
            }
        }
        tbl = _invoke("ai-models")
        assert tbl.exit_code == 0 and "SESSION" in tbl.output
        rows = {
            ln.split()[0]: ln
            for ln in tbl.output.splitlines()
            if ln.startswith(
                ("gemini-3.1-pro-preview", "rits/zai-org/glm-5-3", "gpt-5.6-luna")
            )
        }
        assert (
            " no" in rows["gemini-3.1-pro-preview"]
            and " yes" in rows["rits/zai-org/glm-5-3"]
            and " unknown" in rows["gpt-5.6-luna"]
        )
        jres = json.loads(_invoke("ai-models --json").output)
        assert jres["providers"]["EnMaaS"][0]["session_unsupported_reason"].startswith(
            "AI session refused: "
        )

        mock_client.list_ai_models.return_value = {"providers": {}}
        assert "No models found" in _invoke("ai-models").output
        mock_client.list_ai_models.side_effect = RootCozError(500, "Server error")
        assert _invoke("ai-models").exit_code == 1

    def test_mentions_overrides_prompts_and_lookups(self, mock_client):
        mock_client.get_mentionable_users.return_value = {"usernames": ["alice", "bob"]}
        assert "alice" in _invoke("mentionable-users").output
        mock_client.get_mentionable_users.return_value = {"usernames": []}
        assert "No mentionable users found" in _invoke("mentionable-users").output

        mock_client.get_mentions.return_value = {
            "mentions": [
                {
                    "id": 1,
                    "job_id": "j1",
                    "test_name": "t1",
                    "comment": "@u",
                    "username": "bob",
                    "is_read": False,
                    "created_at": "2026-01-01",
                }
            ],
            "total": 1,
            "unread_count": 1,
        }
        m1 = _invoke("mentions")
        assert "1 mention(s)" in m1.output and "1 unread" in m1.output
        mock_client.get_mentions.return_value = {
            "mentions": [],
            "total": 0,
            "unread_count": 0,
        }
        assert "No mentions found" in _invoke("mentions --unread --offset 10").output
        mock_client.get_mentions.assert_called_with(
            limit=50, offset=10, unread_only=True
        )

        mock_client.mark_mentions_read.return_value = {"ok": True}
        assert _invoke("mentions-mark-read --ids 1,2,3").exit_code == 0
        mock_client.mark_mentions_read.assert_called_once_with([1, 2, 3])
        for bad in ("1,foo", "-1"):
            assert _invoke(f"mentions-mark-read --ids {bad}").exit_code == 1
        mock_client.mark_all_mentions_read.return_value = {"marked_read": 3}
        assert _invoke("mentions-mark-all-read").exit_code == 0

        # Overrides, prompts, comment intent
        mock_client.override_classification.return_value = {
            "status": "ok",
            "classification": "PRODUCT BUG",
        }
        assert (
            "PRODUCT BUG"
            in _invoke(
                "override-classification job-1 --test t1 --classification 'PRODUCT BUG'"
            ).output
        )
        mock_client.override_pattern.return_value = {
            "status": "ok",
            "pattern": "REGRESSION",
        }
        assert (
            "REGRESSION"
            in _invoke("override-pattern job-1 --test t1 --pattern REGRESSION").output
        )

        mock_client.get_issue_prompt.return_value = {
            "prompt": "Include product version"
        }
        assert "Include product version" in _invoke("get-issue-prompt job-1").output
        mock_client.get_issue_prompt.return_value = {"prompt": ""}
        assert "No issue prompt found" in _invoke("get-issue-prompt job-1").output

        mock_client.analyze_comment_intent.return_value = {
            "suggests_reviewed": True,
            "reason": "Bug filed",
        }
        ri = _invoke(
            "analyze-comment-intent 'Filed JIRA-123' --ai-provider claude --ai-model sonnet"
        )
        assert ri.exit_code == 0 and "True" in ri.output and "Bug filed" in ri.output
        mock_client.analyze_comment_intent.assert_called_once_with(
            comment="Filed JIRA-123", job_id="", ai_provider="claude", ai_model="sonnet"
        )

        # validate-token & Jira lookups
        mock_client.validate_token.return_value = {
            "valid": True,
            "username": "u",
            "message": "ok",
        }
        assert (
            "Valid"
            in _invoke(
                f"validate-token jira --token {_FAKE_JIRA_CLI_TOKEN} --email user@example.com"
            ).output
        )
        mock_client.validate_token.assert_called_once_with(
            token_type="jira", token=_FAKE_JIRA_CLI_TOKEN, email="user@example.com"
        )
        mock_client.validate_token.return_value = {
            "valid": False,
            "username": "",
            "message": "HTTP 401",
        }
        assert _invoke("validate-token github --token bad").exit_code == 1

        mock_client.jira_projects.return_value = [{"key": "PROJ", "name": "P"}]
        assert "PROJ" in _invoke("jira-projects").output
        mock_client.jira_security_levels.return_value = [
            {"id": "10", "name": "Internal", "description": "Only"}
        ]
        assert "Internal" in _invoke("jira-security-levels PROJ").output
        mock_client.jira_security_levels.return_value = []
        assert "No security levels found" in _invoke("jira-security-levels PROJ").output

    def test_re_analyze_abort_failures_and_exporters(self, mock_client):
        mock_client.re_analyze.return_value = {"status": "queued", "job_id": "new-1"}
        assert "new-1" in _invoke("re-analyze old-job-1").output
        mock_client.re_analyze.side_effect = RootCozError(404, "Not found")
        assert _invoke("re-analyze missing").exit_code != 0

        mock_client.abort_job.return_value = {"status": "aborted", "job_id": "job-123"}
        assert "aborted" in _invoke("abort job-123").output
        mock_client.abort_job.return_value = {"status": "completed", "message": "Done"}
        assert "completed" in _invoke("abort job-123").output
        mock_client.abort_job.side_effect = RootCozError(404, "Not found")
        assert _invoke("abort job-123").exit_code == 1

        # failure show + peer debate diagnostics (ANSI stripped & multi-line collapsed)
        mock_client.get_failure.return_value = {
            "job_id": "job-1",
            "failure": {
                "id": "uuid-1",
                "test_name": "tests.TestFoo.test_bar",
                "error": "AssertionError",
                "analysis": {
                    "classification": "CODE ISSUE",
                    "details": "Missing import",
                },
                "peer_debate": {
                    "consensus_reached": False,
                    "rounds_used": 1,
                    "max_rounds": 2,
                    "rounds": [
                        {
                            "round": 1,
                            "role": "peer",
                            "ai_provider": "gemini",
                            "ai_model": "pro",
                            "classification": "CODE ISSUE",
                            "agrees_with_orchestrator": True,
                            "warning": "503 Service Unavailable\x1b[0m",
                            "error": None,
                            "details": "ok",
                        },
                        {
                            "round": 1,
                            "role": "peer",
                            "ai_provider": "claude",
                            "ai_model": "opus",
                            "classification": "",
                            "agrees_with_orchestrator": None,
                            "warning": None,
                            "error": "HTTP 503: upstream refused\nsecond line",
                            "details": "",
                        },
                    ],
                },
            },
        }
        fshow = _invoke("failure show uuid-1")
        assert fshow.exit_code == 0 and "Peer Debate:" in fshow.output
        assert "Warning: 503 Service Unavailable" in fshow.output
        assert "Error: HTTP 503: upstream refused second line" in fshow.output
        assert "\x1b" not in fshow.output

        mock_client.re_analyze_failure.return_value = {
            "status": "queued",
            "job_id": "new-1",
        }
        assert "new-1" in _invoke("failure re-analyze uuid-1").output
        mock_client.get_failure.side_effect = RootCozError(404, "Not found")
        assert _invoke("failure show missing").exit_code != 0

        # push-rp, push, exporters
        mock_client.push_reportportal.return_value = {
            "pushed": 2,
            "unmatched": ["test_unmatched"],
            "defaulted": ["test_a (classification: none)"],
            "errors": ["err 99"],
            "launch_id": 55,
        }
        rp = _invoke(
            "push-rp job-123 --child-job-name my-child --child-build-number 42"
        )
        assert (
            rp.exit_code == 0
            and "test_unmatched" in rp.output
            and "Errors: 1" in rp.output
        )
        assert "Pushed as TO INVESTIGATE: test_a (classification: none)" in rp.output
        mock_client.push_reportportal.assert_called_once_with(
            "job-123", child_job_name="my-child", child_build_number=42
        )

        mock_client.push_to_exporter.return_value = {
            "pushed": 2,
            "errors": ["err 99"],
            "defaulted": ["test_a (classification: none)"],
            "message": "Pushed 2 item(s)",
        }
        gp = _invoke(
            "push job-123 --plugin reportportal --child-job-name my-child --child-build-number 42"
        )
        assert (
            gp.exit_code == 0
            and "Pushed as TO INVESTIGATE: test_a (classification: none)" in gp.output
        )
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "reportportal",
            child_job_name="my-child",
            child_build_number=42,
            waiver_comment=None,
            testcase=None,
        )

        mock_client.list_exporters.return_value = [
            {"name": "reportportal", "display_name": "Report Portal", "enabled": True},
            {"name": "other", "display_name": "Other", "enabled": False},
        ]
        ex = _invoke("exporters")
        assert (
            "reportportal: Report Portal [enabled]" in ex.output
            and "other: Other [disabled]" in ex.output
        )
        mock_client.list_exporters.return_value = []
        assert "No exporters available." in _invoke("exporters").output


# ===========================================================================
# 6. Issue Preview, Create, Chat-Issue & Attachments (Security Invariants)
# ===========================================================================


class TestIssuesAndAttachments:
    @pytest.mark.parametrize(
        ("issue_type", "method", "dest_flags", "expected_dest"),
        [
            (
                "github",
                "preview_github_issue",
                "--github-repo-url https://github.com/org/repo",
                {"github_repo_url": "https://github.com/org/repo"},
            ),
            (
                "jira",
                "preview_jira_bug",
                "--jira-project-key PROJ --jira-security-level Internal",
                {"jira_project_key": "PROJ", "jira_security_level": "Internal"},
            ),
        ],
    )
    def test_preview_issue_github_and_jira_no_credentials(
        self, mock_client, issue_type, method, dest_flags, expected_dest
    ):
        getattr(mock_client, method).return_value = {
            "title": "Fix: login handler",
            "body": "## Details...",
            "similar_issues": [
                {"number": 42, "key": "", "title": "Similar", "url": "https://x/42"}
            ],
        }
        res = _invoke(
            f"preview-issue job-1 --test tests.TestA.test_one --type {issue_type} "
            f"--ai-provider claude --ai-model opus-4 --issue-prompt 'Include version' {dest_flags}"
        )
        assert (
            res.exit_code == 0
            and "Fix: login handler" in res.output
            and "Similar issues (1)" in res.output
        )
        kw = getattr(mock_client, method).call_args.kwargs
        assert kw["ai_provider"] == "claude" and kw["issue_prompt"] == "Include version"
        for k, v in expected_dest.items():
            assert kw[k] == v
        # SECURITY INVARIANT: tracker bodies never carry credential fields.
        for absent in _CREDENTIAL_KWARGS:
            assert absent not in kw

    @pytest.mark.parametrize(
        (
            "issue_type",
            "method",
            "dest_flags",
            "expected_dest",
            "response",
            "expected_out",
        ),
        [
            (
                "github",
                "create_github_issue",
                "--github-repo-url https://github.com/org/repo",
                {"github_repo_url": "https://github.com/org/repo"},
                {
                    "url": "https://github.com/org/repo/issues/99",
                    "key": "",
                    "title": "Bug",
                    "comment_id": 42,
                },
                "github.com",
            ),
            (
                "jira",
                "create_jira_bug",
                "--jira-project-key PROJ --jira-issue-type Task",
                {"jira_project_key": "PROJ", "jira_issue_type": "Task"},
                {
                    "url": "https://jira.example.com/browse/PROJ-456",
                    "key": "PROJ-456",
                    "title": "DNS",
                    "comment_id": 43,
                },
                "PROJ-456",
            ),
        ],
    )
    def test_create_issue_github_and_jira_no_credentials(
        self,
        mock_client,
        issue_type,
        method,
        dest_flags,
        expected_dest,
        response,
        expected_out,
    ):
        getattr(mock_client, method).return_value = response
        res = _invoke(
            f"create-issue job-1 --test t1 --type {issue_type} --title Bug --body Details {dest_flags}"
        )
        assert res.exit_code == 0 and expected_out in res.output
        kw = getattr(mock_client, method).call_args.kwargs
        for k, v in expected_dest.items():
            assert kw[k] == v
        for absent in _CREDENTIAL_KWARGS:
            assert absent not in kw

    def test_invalid_types_and_removed_credential_flags_rejected(self, mock_client):
        assert _invoke("preview-issue job-1 --test t --type invalid").exit_code == 1
        assert (
            _invoke(
                "create-issue job-1 --test t --type invalid --title X --body Y"
            ).exit_code
            == 1
        )

        # SECURITY INVARIANT: removed credential flags fail loudly with exit 2.
        for flag in ("--github-token", "--jira-token", "--jira-email"):
            r = _invoke(
                f"create-issue job-1 --test t --type github --title T --body B {flag} x"
            )
            assert r.exit_code == 2 and "no such option" in r.output.lower()
        r_sa = _invoke("jira-projects --jira-sa-token ATST-cli-token")
        assert r_sa.exit_code == 2 and "no such option" in r_sa.output.lower()

        for cmd in (
            "create-issue",
            "propose-chat-issue",
            "create-chat-issue",
            "feedback-create",
            "download-attachment",
            "delete-attachment",
        ):
            h = _invoke(f"{cmd} --help")
            assert h.exit_code == 0
            for forbidden in (
                "--github-token",
                "--jira-token",
                "--jira-email",
                "--jira-sa-token",
                "--provenance-token",
                "--ai-used",
            ):
                assert forbidden not in h.output

    def test_create_and_propose_chat_issue(self, mock_client):
        mock_client.create_chat_issue.return_value = {
            "url": "https://github.com/org/repo/issues/99",
            "number": 99,
            "key": "",
            "title": "Bug fix",
        }
        res = _invoke(
            "create-chat-issue --target github --title 'Bug fix' --body 'Details...' --confirmation-id draft-1 --confirmation-code ABC234"
        )
        assert res.exit_code == 0 and "#99" in res.output
        mock_client.create_chat_issue.assert_called_once_with(
            target="github",
            title="Bug fix",
            body="Details...",
            confirmation_id="draft-1",
            confirmation_code="ABC234",
            repo="",
            job_id="",
            jira_project_key="",
            jira_security_level="",
            jira_issue_type="Bug",
        )

        mock_client.create_chat_issue.reset_mock()
        bad = _invoke(
            "create-chat-issue --target invalid --title X --body Y --confirmation-id d --confirmation-code C"
        )
        assert bad.exit_code == 1 and "--target" in bad.output
        mock_client.create_chat_issue.assert_not_called()

        mock_client.propose_chat_issue.return_value = {
            "confirmation_id": "draft-1",
            "confirmation_code": "ABC234",
            "title": "Bug fix",
            "body": "Details...",
        }
        prop = _invoke(
            "propose-chat-issue --target github --title 'Bug fix' --body 'Details...' --repo org/tests --job-id job-1"
        )
        assert prop.exit_code == 0
        cmd_str = prop.output.split("file it with: ", 1)[1].strip()
        for opt in (
            "--target github",
            "--confirmation-id draft-1",
            "--confirmation-code ABC234",
            "--title " + shlex.quote("Bug fix"),
            "--repo org/tests",
            "--job-id job-1",
        ):
            assert opt in cmd_str
        mock_client.create_chat_issue.assert_not_called()

    def test_repeatable_attach_and_propose_manifest_quoting(self, mock_client):
        mock_client.create_github_issue.return_value = {
            "url": "https://github.com/o/r/issues/10",
            "number": 10,
            "title": "Bug",
        }
        mock_client.create_jira_bug.return_value = {
            "url": "https://jira.example.com/browse/PROJ-10",
            "key": "PROJ-10",
            "title": "Bug",
        }
        mock_client.create_chat_issue.return_value = {
            "url": "https://github.com/o/r/issues/11",
            "number": 11,
            "title": "Bug",
        }

        for cmd, method in (
            (
                "create-issue job-1 --test t --type github --title Bug --body B --attach /tmp/a.log --attach /tmp/b.png",
                "create_github_issue",
            ),
            (
                "create-issue job-1 --test t --type jira --title Bug --body B --attach /tmp/a.log --attach /tmp/b.png",
                "create_jira_bug",
            ),
            (
                "create-chat-issue --target github --confirmation-id c1 --confirmation-code C1 --title Bug --body B --attach /tmp/a.log --attach /tmp/b.png",
                "create_chat_issue",
            ),
        ):
            assert _invoke(cmd).exit_code == 0, cmd
            assert getattr(mock_client, method).call_args.kwargs["attachments"] == [
                "/tmp/a.log",
                "/tmp/b.png",
            ]

        tricky_a, tricky_b = "/tmp/dir with spaces/log's 1.txt", "/tmp/shot.png"
        mock_client.propose_chat_issue.return_value = {
            "confirmation_id": "draft-505",
            "confirmation_code": "XYZ789",
            "title": "Crash",
            "body": "Trace",
            "attachments": [
                {
                    "display_name": "log's 1.txt",
                    "media_type": "text/plain",
                    "size_bytes": 128,
                    "sha256": "deadbeef",
                },
                {
                    "filename": "shot.png",
                    "media_type": "image/png",
                    "size_bytes": 4096,
                    "sha256": "cafebabe",
                },
            ],
        }
        prop = _invoke(
            [
                "propose-chat-issue",
                "--target",
                "github",
                "--title",
                "Crash",
                "--body",
                "Trace",
                "--attach",
                tricky_a,
                "--attach",
                tricky_b,
            ]
        )
        assert (
            prop.exit_code == 0
            and "Attachments (2):" in prop.output
            and "log's 1.txt (text/plain, 128 bytes)" in prop.output
        )
        tokens = shlex.split(prop.output.split("file it with: ", 1)[1].strip())
        assert [tokens[i + 1] for i, t in enumerate(tokens) if t == "--attach"] == [
            tricky_a,
            tricky_b,
        ]

    def test_attachment_local_errors_and_changed_bytes_never_leak_or_repropose(
        self, tmp_path
    ):
        """SECURITY INVARIANT: bad local files never call HTTP or leak bytes; mutated file never auto-reproposes."""
        secret = tmp_path / "secret.txt"
        secret.write_text("TOP_SECRET_TOKEN_VALUE")
        symlink_path = tmp_path / "linked.log"
        symlink_path.symlink_to(secret)

        with _with_http_client(
            lambda _req: pytest.fail("No HTTP call allowed on local file error")
        ):
            for bad in (tmp_path / "missing.log", symlink_path):
                res = _invoke(
                    [
                        "feedback-create",
                        "--title",
                        "T",
                        "--body",
                        "B",
                        "--attach",
                        str(bad),
                    ]
                )
                assert (
                    res.exit_code == 1
                    and bad.name in res.output
                    and "TOP_SECRET_TOKEN_VALUE" not in res.output
                )

        live_file = tmp_path / "evidence.log"
        live_file.write_bytes(b"initial-bytes")
        calls: list[tuple[str, str]] = []

        def draft_handler(request):
            payload = json.loads(request.content)
            calls.append((request.url.path, payload["attachments"][0]["data_b64"]))
            if request.url.path == "/api/chat-issue/propose":
                return httpx.Response(
                    201,
                    json={
                        "confirmation_id": "cid-505",
                        "confirmation_code": "CODE55",
                        "title": "T",
                        "body": "B",
                        "attachment_manifest": [
                            {
                                "filename": "evidence.log",
                                "media_type": "text/plain",
                                "size_bytes": 13,
                            }
                        ],
                    },
                )
            return httpx.Response(
                400,
                json={
                    "detail": "No issue was filed: attachment manifest does not match approved draft."
                },
            )

        with _with_http_client(draft_handler):
            assert (
                _invoke(
                    [
                        "propose-chat-issue",
                        "--target",
                        "github",
                        "--title",
                        "T",
                        "--body",
                        "B",
                        "--attach",
                        str(live_file),
                    ]
                ).exit_code
                == 0
            )
            live_file.write_bytes(b"tampered-bytes")
            create = _invoke(
                [
                    "create-chat-issue",
                    "--target",
                    "github",
                    "--confirmation-id",
                    "cid-505",
                    "--confirmation-code",
                    "CODE55",
                    "--title",
                    "T",
                    "--body",
                    "B",
                    "--attach",
                    str(live_file),
                ]
            )
            assert (
                create.exit_code == 1
                and "does not match approved draft" in create.output
            )
            assert [p for p, _ in calls] == [
                "/api/chat-issue/propose",
                "/api/chat-issue",
            ]
            assert calls[0][1] != calls[1][1]

    def test_feedback_create_human_and_json(self, mock_client):
        payload = {
            "issue_url": "https://github.com/myk-org/rootcoz/issues/505",
            "issue_number": 505,
            "title": "Attach logs",
            "attachments": {
                "count": 1,
                "types": ["text/plain"],
                "native_attached": 0,
                "linked": 1,
                "failed_count": 0,
                "files": [
                    {
                        "filename": "run.log",
                        "id": "att-1",
                        "delivery": "hosted",
                        "reason": "hosted",
                    }
                ],
            },
        }
        mock_client.feedback_create.return_value = payload
        human = _invoke(
            "feedback-create --title 'Attach logs' --body 'Direct text' --label bug --label enhancement --attach /tmp/run.log"
        )
        assert (
            human.exit_code == 0
            and "Created: #505" in human.output
            and "hosted link in issue body" in human.output
            and "Warning:" not in human.output
        )
        mock_client.feedback_create.assert_called_once_with(
            "Attach logs",
            "Direct text",
            labels=["bug", "enhancement"],
            attachments=["/tmp/run.log"],
        )
        assert (
            json.loads(
                _invoke(
                    "feedback-create --title 'Attach logs' --body 'Direct text' --json"
                ).output
            )
            == payload
        )

    @pytest.mark.parametrize(
        ("delivery", "reason", "failed_count", "expect_warning", "expected_phrase"),
        [
            ("native_and_hosted", "native_attached", 0, False, "native_and_hosted"),
            ("fallback_only", "native_refused", 1, True, "Do not re-run create"),
            (
                "native_outcome_unknown",
                "native_outcome_unknown",
                1,
                True,
                "Never retry create",
            ),
        ],
    )
    def test_attachment_delivery_states_and_terminal_sanitization(
        self,
        mock_client,
        delivery,
        reason,
        failed_count,
        expect_warning,
        expected_phrase,
    ):
        """SECURITY INVARIANT: control chars in attachment filenames are escaped."""
        mock_client.create_jira_bug.return_value = {
            "url": "https://jira.example.com/browse/PROJ-77",
            "key": "PROJ-77",
            "title": "Jira issue",
            "attachments": {
                "count": 1,
                "types": ["text/plain"],
                "native_attached": 1 if delivery == "native_and_hosted" else 0,
                "linked": 1,
                "failed_count": failed_count,
                "files": [
                    {
                        "filename": "tricky\x1b[31m.log",
                        "id": "uuid-77",
                        "delivery": delivery,
                        "reason": reason,
                    }
                ],
            },
        }
        res = _invoke(
            "create-issue job-1 --test t --type jira --title 'Jira issue' --body B --attach /tmp/tricky.log"
        )
        assert res.exit_code == 0 and expected_phrase in res.output
        assert "\x1b" not in res.output and "\\x1b[31m.log" in res.output
        assert ("Warning:" in res.output) is expect_warning

    def test_create_issue_api_errors_and_ambiguous_warnings(self, mock_client):
        mock_client.create_github_issue.side_effect = RootCozError(
            502, "unreadable; your issue may have been filed."
        )
        amb = _invoke("create-issue job-1 --test t --type github --title T --body B")
        assert (
            amb.exit_code == 1
            and "Warning:" in amb.output
            and "duplicate" in amb.output.lower()
        )

        mock_client.create_github_issue.side_effect = RootCozError(
            400, "Attachment 'bad.svg': unsupported"
        )
        ref = _invoke("create-issue job-1 --test t --type github --title T --body B")
        assert ref.exit_code == 1 and "bad.svg" in ref.output

        mock_client.create_jira_bug.side_effect = RootCozError(
            0, "Request timed out — check the tracker before retrying."
        )
        to = _invoke(
            "create-issue job-1 --test t --type jira --title T --body B --attach /tmp/a.log"
        )
        assert (
            to.exit_code == 1
            and "Warning: Tracker write outcome is uncertain" in to.output
        )

    def test_download_and_delete_attachment_commands(self, mock_client, tmp_path):
        raw_bytes = b"\x89PNG\r\n\x1a\n\x00\x01\xfe\xff"

        def ok_handler(request):
            assert request.url.path == "/api/issue-attachments/att-99"
            return httpx.Response(200, content=raw_bytes)

        with _with_http_client(ok_handler):
            stdout_res = _invoke("download-attachment att-99 -o -")
            assert stdout_res.exit_code == 0 and stdout_res.stdout_bytes == raw_bytes

            out_file = tmp_path / "saved.png"
            assert (
                _invoke(
                    ["download-attachment", "att-99", "--output", str(out_file)]
                ).exit_code
                == 0
            )
            assert (
                out_file.read_bytes() == raw_bytes
                and not (tmp_path / "saved.png.part").exists()
            )

            out_json = tmp_path / "saved2.png"
            j_res = _invoke(
                ["download-attachment", "att-99", "-o", str(out_json), "--json"]
            )
            assert j_res.exit_code == 0 and json.loads(j_res.output) == {
                "attachment_id": "att-99",
                "output": str(out_json),
                "bytes_written": len(raw_bytes),
            }

        with _with_http_client(
            lambda _r: httpx.Response(404, json={"detail": "Not found"})
        ):
            missing_dest = tmp_path / "never-created.png"
            assert (
                _invoke(
                    ["download-attachment", "att-404", "-o", str(missing_dest)]
                ).exit_code
                == 1
            )
            assert not missing_dest.exists()

        att_id = "ce8c8dc3-b6fd-486e-97cc-e461c0067119"
        mock_client.delete_issue_attachment.return_value = {
            "status": "deleted",
            "attachment_id": att_id,
            "freed_bytes": 1024,
        }
        assert _invoke(f"delete-attachment {att_id}", input="n\n").exit_code != 0
        mock_client.delete_issue_attachment.assert_not_called()
        ok = _invoke(f"delete-attachment {att_id}", input="y\n")
        assert (
            ok.exit_code == 0
            and f"Deleted attachment {att_id} (1024 bytes freed)" in ok.output
        )
        forced = _invoke(f"delete-attachment {att_id} -f --json")
        assert (
            forced.exit_code == 0 and json.loads(forced.output)["freed_bytes"] == 1024
        )


# ===========================================================================
# 7. Auth, AI Keys & SSO (Security & Consent Invariants)
# ===========================================================================


class TestAuthAndSSO:
    def test_ai_keys_list_redacts_unexpected_keys_and_tolerates_legacy(
        self, mock_client
    ):
        """SECURITY INVARIANT: unexpected api_key field is stripped from ai-keys list."""
        mock_client.list_ai_credentials.return_value = {
            "providers": [
                {
                    "provider": "acpx/a",
                    "configured": True,
                    "supports_user_keys": True,
                    "api_key": "secret-key",  # pragma: allowlist secret
                }
            ]
        }
        res = _invoke("auth ai-keys list --json")
        assert res.exit_code == 0 and "secret-key" not in res.output
        assert json.loads(res.output) == {
            "providers": [
                {"provider": "acpx/a", "configured": True, "supports_user_keys": True}
            ]
        }

        mock_client.list_ai_credentials.return_value = {
            "providers": [{"provider": "acpx/a", "configured": True}]
        }
        assert (
            json.loads(_invoke("auth ai-keys list --json").output)["providers"][0][
                "supports_user_keys"
            ]
            is True
        )

    @pytest.mark.parametrize(
        ("outcome", "exit_code", "hint"),
        [
            ("accepted", 0, ""),
            ("rejected", 1, "Check the key"),
            ("inconclusive", 1, "Try again"),
        ],
    )
    def test_ai_keys_set_verification_outcomes_and_redaction(
        self, mock_client, outcome, exit_code, hint
    ):
        mock_client.set_ai_credential.return_value = {"outcome": outcome}
        res = _invoke(
            "auth ai-keys set openai --model gpt-4o --stdin --json",
            input="secret-key\n",
        )
        assert (
            res.exit_code == exit_code
            and outcome in res.output
            and "secret-key" not in res.output
        )
        if hint:
            assert hint in res.output
        mock_client.set_ai_credential.assert_called_once_with(
            "openai", "secret-key", "gpt-4o"
        )

    def test_ai_keys_set_interactive_empty_error_and_delete(self, mock_client):
        mock_client.set_ai_credential.return_value = {"outcome": "accepted"}
        inter = _invoke("auth ai-keys set vertex --model m", input="secret-key\n")
        assert inter.exit_code == 0 and "secret-key" not in inter.output

        mock_client.set_ai_credential.reset_mock()
        assert (
            _invoke("auth ai-keys set vertex --model m --stdin", input="\n").exit_code
            == 1
        )
        mock_client.set_ai_credential.assert_not_called()

        mock_client.set_ai_credential.side_effect = RootCozError(400, "Bad secret-key")
        err = _invoke("auth ai-keys set vertex --model m --stdin", input="secret-key\n")
        assert (
            err.exit_code == 1
            and "secret-key" not in err.output
            and "[REDACTED]" in err.output
        )

        mock_client.delete_ai_credential.return_value = {
            "api_key": "secret-key",  # pragma: allowlist secret
        }
        dele = _invoke("auth ai-keys delete acpx/a")
        assert dele.exit_code == 0 and "secret-key" not in dele.output

    def test_auth_login_logout_whoami(self, mock_client):
        mock_client.login.return_value = {
            "username": "admin",
            "role": "admin",
            "is_admin": True,
        }
        r = _invoke("auth login --username admin --api-key test-key")
        assert (
            r.exit_code == 0
            and "Logged in as admin" in r.output
            and "admin: True" in r.output
        )
        mock_client.login.side_effect = RootCozError(401, "Invalid")
        assert _invoke("auth login --username admin --api-key bad").exit_code == 1
        mock_client.logout.return_value = {"status": "logged_out"}
        assert _invoke("auth logout").exit_code == 0
        mock_client.auth_me.return_value = {
            "username": "admin",
            "role": "admin",
            "is_admin": True,
        }
        assert "admin" in _invoke("auth whoami").output

    def test_auth_sso_device_flow_and_relative_approval_url(
        self, mock_client, monkeypatch
    ):
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", lambda _s: None)
        mock_client.server_url = _TEST_SERVER
        mock_client.sso_providers.return_value = {
            "providers": [{"name": "google", "display_name": "Google"}]
        }
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "ABCD-EFGH",
            "verification_uri": "/login/device",
            "expires_in": 600,
            "interval": 5,
        }
        mock_client.sso_device_poll.return_value = {
            "status": "approved",
            "token": "session-token",
            "username": "alice",  # pragma: allowlist secret
        }
        res = _invoke("auth sso --provider google")
        assert (
            res.exit_code == 0
            and "ABCD-EFGH" in res.output
            and "Signed in as alice" in res.output
        )
        assert "session-token" in res.output and "config.toml" in res.output
        assert f"{_TEST_SERVER.rstrip('/')}/login/device" in res.output

        mock_client.sso_device_start.reset_mock()
        assert "google" in _invoke("auth sso --list-providers").output
        ref = _invoke("auth sso --provider github")
        assert ref.exit_code == 1 and "google" in ref.output
        mock_client.sso_device_start.assert_not_called()

    def test_auth_sso_backoff_polling_clamps_timeout_and_expired(
        self, mock_client, monkeypatch
    ):
        """CRITICAL INVARIANT: slow_down backoff, lifetime clamps, and monotonic timeout."""
        mock_client.sso_providers.return_value = {"providers": []}
        slept: list[float] = []
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", slept.append)
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "CODE",
            "verification_uri": "/login/device",
            "expires_in": 600,
            "interval": 5,
        }
        mock_client.sso_device_poll.side_effect = [
            {"status": "slow_down"},
            {"status": "pending"},
            {"status": "approved", "token": "t", "username": "alice"},
        ]
        assert _invoke("auth sso").exit_code == 0 and slept == [5, 10, 10]

        for expires_in, interval in ((10, 30), (600, 600)):
            slept.clear()
            mock_client.sso_device_start.return_value = {
                "device_code": "dc",
                "user_code": "CODE",
                "verification_uri": "/login/device",
                "expires_in": expires_in,
                "interval": interval,
            }
            mock_client.sso_device_poll.side_effect = None
            mock_client.sso_device_poll.return_value = {
                "status": "approved",
                "token": "t",
                "username": "alice",
            }
            assert (
                _invoke("auth sso").exit_code == 0 and slept and sum(slept) < expires_in
            )

        now = [1000.0]
        monkeypatch.setattr(
            "rootcoz.cli.main.time.sleep", lambda s: now.__setitem__(0, now[0] + s)
        )
        monkeypatch.setattr("rootcoz.cli.main.time.monotonic", lambda: now[0])
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "CODE",
            "verification_uri": "/login/device",
            "expires_in": 20,
            "interval": 5,
        }
        mock_client.sso_device_poll.reset_mock()
        mock_client.sso_device_poll.return_value = {"status": "pending"}
        to = _invoke("auth sso")
        assert to.exit_code == 1 and "Timed out waiting for approval." in to.output
        assert mock_client.sso_device_poll.call_count == 4 and now[0] < 1020

        monkeypatch.setattr("rootcoz.cli.main.time.sleep", lambda _s: None)
        mock_client.sso_device_poll.return_value = {"status": "expired"}
        exp = _invoke("auth sso")
        assert exp.exit_code == 1 and "expired" in exp.output

    def test_auth_sso_json_still_prints_the_code_for_the_human(
        self, mock_client, monkeypatch
    ):
        """NON-TRIVIAL JSON: under --json the user code still prints to stderr while stdout is JSON."""
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", lambda _s: None)
        mock_client.sso_providers.return_value = {"providers": []}
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "ABCD-EFGH",
            "verification_uri": "/login/device",
            "expires_in": 600,
            "interval": 5,
        }
        mock_client.sso_device_poll.return_value = {
            "status": "approved",
            "token": "t",
            "username": "alice",
        }
        res = _invoke("--json auth sso")
        assert res.exit_code == 0 and "ABCD-EFGH" in res.output
        assert json.loads(res.output[res.output.index("{") :])["username"] == "alice"

    def test_auth_sso_identities_escapes_provider_reported_text(self, mock_client):
        """SECURITY INVARIANT: control chars in IdP email cannot drive the terminal."""
        mock_client.user_identities.return_value = {
            "identities": [
                {
                    "provider": "google",
                    "email": "\x1b[31mred\x1b]0;pwned\x07@example.com",
                }
            ],
            "unlinkable": True,
        }
        res = _invoke("auth sso-identities")
        assert (
            res.exit_code == 0
            and "\x1b" not in res.output
            and "\\x1b" in res.output
            and "@example.com" in res.output
        )

        mock_client.admin_user_identities.return_value = {
            "identities": [{"provider": "github"}],
            "unlinkable": False,
        }
        assert "github" in _invoke("admin users identities alice").output

    def test_sso_unlink_and_approve_interactive_consent(self, mock_client):
        mock_client.delete_user_identity.return_value = {"ok": True}
        declined = _invoke("auth sso-unlink google", input="n\n")
        assert (
            declined.exit_code == 1
            and "make sure you have your RootCoz API key saved" in declined.output
        )
        mock_client.delete_user_identity.assert_not_called()
        assert _invoke("auth sso-unlink google --yes").exit_code == 0
        mock_client.delete_user_identity.assert_called_once_with("google")

        mock_client.admin_delete_user_identity.return_value = {"ok": True}
        assert _invoke("admin users unlink-identity alice google --yes").exit_code == 0
        mock_client.admin_delete_user_identity.assert_called_once_with(
            "alice", "google"
        )

        mock_client.sso_device_approve_info.return_value = {
            "user_code": "ABCD-EFGH",
            "client_name": "evil-laptop",
        }
        mock_client.sso_device_approve.return_value = {
            "ok": True,
            "user_code": "ABCD-EFGH",
            "provider": "google",
        }
        no = _invoke("auth sso-approve ABCD-EFGH", input="n\n")
        assert no.exit_code == 1 and "evil-laptop" in no.output
        mock_client.sso_device_approve.assert_not_called()
        yes = _invoke("auth sso-approve ABCD-EFGH --yes")
        assert yes.exit_code == 0 and "evil-laptop" in yes.output
        mock_client.sso_device_approve.assert_called_once_with("ABCD-EFGH")

    @pytest.mark.parametrize(
        ("cmd", "method"),
        [
            ("--json auth sso-unlink google", "delete_user_identity"),
            (
                "--json admin users unlink-identity alice google",
                "admin_delete_user_identity",
            ),
            ("--json auth sso-approve ABCD-EFGH", "sso_device_approve"),
        ],
        ids=["auth-sso-unlink", "admin-unlink-identity", "auth-sso-approve"],
    )
    def test_destructive_sso_commands_refuse_to_skip_consent_under_json(
        self, mock_client, cmd, method
    ):
        """SECURITY INVARIANT: --json never bypasses interactive confirmation."""
        mock_client.sso_device_approve_info.return_value = {
            "user_code": "ABCD-EFGH",
            "client_name": "evil-laptop",
        }
        assert _invoke(cmd).exit_code == 1
        getattr(mock_client, method).assert_not_called()


# ===========================================================================
# 8. Admin Commands
# ===========================================================================


class TestAdminCommands:
    _STATUS: ClassVar[dict[str, Any]] = {
        "disk": {
            "available": True,
            "used_bytes": 75,
            "capacity_bytes": 100,
            "used_ratio": 0.75,
            "filesystem_note": "note",
            "database_bytes": 1024,
            "transcripts_bytes": 2048,
            "logs_bytes": 0,
        },
        "cpu": {
            "available": True,
            "process_percent": 5.0,
            "quota_cores": 2.0,
            "period_us": 100000,
        },
        "memory": {
            "available": True,
            "rss_bytes": 1024,
            "current_bytes": 50,
            "limit_bytes": 100,
            "percent_of_limit": 50.0,
        },
        "process": {
            "version": "4.14.0",
            "git_sha": "abc123",
            "uptime_seconds": 61.0,
            "pid": 42,
            "loop_lag_ms": 12.0,
        },
        "database": {
            "available": True,
            "size_bytes": 4096,
            "results": 3,
            "failures": 2,
            "test_entries": 1,
        },
        "sidecar": {"reachable": True, "models": 7, "free_models": 1},
        "activity": {
            "analyses_running": 1,
            "analyses": [
                {
                    "job_id": "j1",
                    "job_name": "nightly",
                    "build_number": 7,
                    "status": "running",
                    "elapsed_seconds": 3600,
                }
            ],
            "chat_turns_in_flight": 2,
            "sse_clients": 2,
        },
        "warnings": [
            {
                "level": "warn",
                "code": "disk_high",
                "message": "Data directory is 75% full",
            }
        ],
    }

    def test_admin_component_versions_and_server_status(self, mock_client):
        mock_client.admin_component_versions.return_value = {
            "components": {"pi": "1.0.0", "acpx": None, "pi_sidecar": "4.20.1"}
        }
        cv = _invoke("admin component-versions")
        assert (
            cv.exit_code == 0
            and "pi: 1.0.0" in cv.output
            and "acpx: not installed" in cv.output
        )
        assert "pi_orchestrator_config" not in cv.output

        mock_client.server_status.return_value = self._STATUS
        st = _invoke("admin server-status")
        assert (
            st.exit_code == 0
            and "Process: rootcoz 4.14.0" in st.output
            and "(database 1.0 KiB" in st.output
        )
        assert (
            "nightly #7 running for 3600s" in st.output
            and "Health monitor" not in st.output
        )

        for files, age, expected in (
            (0, None, "transcripts 2.0 KiB (0 files)"),
            (1, None, "transcripts 2.0 KiB (1 file)"),
            (3, 172800, "transcripts 2.0 KiB (3 files, oldest 2d 0h)"),
        ):
            mock_client.server_status.return_value = {
                **self._STATUS,
                "disk": {
                    **self._STATUS["disk"],
                    "transcripts_files": files,
                    "transcripts_oldest_age_seconds": age,
                },
                "warnings": [],
            }
            assert expected in _invoke("admin server-status").output

        mock_client.server_status.return_value = {
            **self._STATUS,
            "cpu": {"available": False, "reason": "no cgroup"},
            "warnings": [],
        }
        assert "CPU: unavailable (no cgroup)" in _invoke("admin server-status").output

        for state, cpu_exp, mem_exp in (
            ("unlimited", "no CPU quota (unlimited)", "no limit (unlimited)"),
            ("unknown", "quota unknown", "limit unknown"),
        ):
            mock_client.server_status.return_value = {
                **self._STATUS,
                "cpu": {
                    **self._STATUS["cpu"],
                    "quota_cores": None,
                    "quota_state": state,
                },
                "memory": {
                    **self._STATUS["memory"],
                    "limit_bytes": None,
                    "limit_state": state,
                },
                "warnings": [],
            }
            out = _invoke("admin server-status").output
            assert cpu_exp in out and mem_exp in out

    def test_admin_server_status_health_monitor(self, mock_client):
        base = {
            "enabled": False,
            "available": True,
            "interval_seconds": 60,
            "last_sample_ago_seconds": None,
            "conditions": [
                {
                    "key": "stuck_analysis",
                    "label": "Analysis stuck",
                    "state": "firing",
                    "held_seconds": 0,
                    "threshold_seconds": 7200,
                    "age_seconds": 7500,
                    "age_known": True,
                }
            ],
        }
        mock_client.server_status.return_value = {
            **self._STATUS,
            "health_monitor": base,
        }
        r1 = _invoke("admin server-status")
        assert "Health monitor: disabled, interval 60s" in r1.output
        assert (
            "Analysis stuck: firing — age 7500s, threshold 7200s" in r1.output
            and "stuck_analysis" not in r1.output
        )

        mock_client.server_status.return_value = {
            **self._STATUS,
            "health_monitor": {**base, "enabled": True, "last_sample_ago_seconds": 12},
        }
        assert (
            "Health monitor: enabled, interval 60s, last sample 12s ago"
            in _invoke("admin server-status").output
        )

        mock_client.server_status.return_value = {
            **self._STATUS,
            "health_monitor": {**base, "enabled": True, "conditions": []},
        }
        assert "not sampled yet" in _invoke("admin server-status").output

        mock_client.server_status.return_value = {
            **self._STATUS,
            "health_monitor": {
                "available": False,
                "reason": "probe timed out after 4s",
            },
        }
        ru = _invoke("admin server-status")
        assert (
            "Health monitor: unavailable (probe timed out after 4s)" in ru.output
            and "disabled, interval" not in ru.output
        )

    def test_admin_users_list_create_mutations_and_grants(self, mock_client):
        # Active-only skips settings read; locked row reads lockout threshold once.
        mock_client.admin_list_users.return_value = {
            "users": [
                {"username": "one", "role": "viewer"},
                {"username": "two", "role": "viewer"},
            ],
            "total": 2,
            "limit": 2,
            "offset": 0,
        }
        assert "1–2 of 2 user(s)" in _invoke("admin users list").output
        mock_client.admin_list_settings.assert_not_called()

        mock_client.admin_list_users.return_value = {
            "users": [
                {"username": "active-one", "role": "reviewer"},
                {
                    "username": "locked-one",
                    "role": "operator",
                    "locked": True,
                    "failed_login_count": 3,
                },
                {"username": "off-one", "role": "viewer", "disabled": True},
            ],
            "total": 137,
            "limit": 3,
            "offset": 24,
        }
        mock_client.admin_list_settings.return_value = [
            {"key": "login_lockout_threshold", "value": "5"}
        ]
        pg = _invoke("admin users list --limit 3 --offset 24 --query al")
        assert (
            "locked (3/5)" in pg.output
            and "disabled" in pg.output
            and "25–27 of 137 user(s)" in pg.output
        )
        mock_client.admin_list_users.assert_called_with(limit=3, offset=24, q="al")
        mock_client.admin_list_settings.assert_called_once_with()

        # Create roles + grants + validation
        for cmd, resp, exp_kw, exp_key in (
            (
                "admin users create newadmin --role admin",
                {
                    "username": "newadmin",
                    "api_key": "k1",  # pragma: allowlist secret
                    "role": "admin",
                },
                {
                    "role": "admin",
                    "can_view_reports": False,
                    "can_use_server_providers": False,
                },
                True,
            ),
            (
                "admin users create alice --role operator --can-use-server-providers",
                {"username": "alice", "api_key": "k2"},  # pragma: allowlist secret
                {
                    "role": "operator",
                    "can_view_reports": False,
                    "can_use_server_providers": True,
                },
                True,
            ),
            (
                "admin users create ruser --role reviewer --can-view-reports",
                {"username": "ruser", "role": "reviewer"},
                {
                    "role": "reviewer",
                    "can_view_reports": True,
                    "can_use_server_providers": False,
                },
                False,
            ),
        ):
            mock_client.admin_create_user.reset_mock()
            mock_client.admin_create_user.return_value = resp
            rc = _invoke(cmd)
            assert rc.exit_code == 0 and ("Save this API key" in rc.output) is exp_key
            mock_client.admin_create_user.assert_called_once_with(
                resp["username"], **exp_kw
            )

        assert _invoke("admin users create u --role superuser").exit_code == 1
        assert _invoke("admin users create u").exit_code != 0

        # Delete, rotate-key, unlock/disable/enable, change-role, grants
        mock_client.admin_delete_user.return_value = {"deleted": "oldadmin"}
        assert _invoke("admin users delete oldadmin --force").exit_code == 0
        assert _invoke("admin users delete oldadmin", input="y\n").exit_code == 0
        assert _invoke("admin users delete oldadmin", input="n\n").exit_code != 0

        mock_client.admin_rotate_key.return_value = {
            "username": "myuser",
            "new_api_key": "not-a-real-key",  # pragma: allowlist secret
        }
        assert "not-a-real-key" in _invoke("admin users rotate-key myuser").output
        mock_client.admin_rotate_key.side_effect = RootCozError(404, "Not found")
        assert _invoke("admin users rotate-key ghost").exit_code == 1

        mock_client.admin_unlock_user.return_value = {"username": "locked-one"}
        assert (
            "Unlocked user: locked-one"
            in _invoke("admin users unlock locked-one").output
        )
        mock_client.admin_set_user_disabled.return_value = {
            "username": "alice",
            "disabled": True,
        }
        assert "Disabled user: alice" in _invoke("admin users disable alice").output
        assert "Enabled user: alice" in _invoke("admin users enable alice").output
        mock_client.admin_set_user_disabled.assert_called_with("alice", False)

        mock_client.admin_change_role.return_value = {
            "username": "myuser",
            "role": "admin",
            "api_key": "k",
        }  # pragma: allowlist secret
        assert "admin" in _invoke("admin users change-role myuser admin").output
        mock_client.admin_change_role.return_value = {
            "username": "myuser",
            "role": "reviewer",
        }
        assert (
            "API Key" not in _invoke("admin users change-role myuser reviewer").output
        )

        mock_client.approve_user.return_value = {"username": "alice"}
        for extra, exp in (
            ("", None),
            ("--can-use-server-providers", True),
            ("--no-can-use-server-providers", False),
        ):
            assert _invoke(f"admin users approve alice {extra}".strip()).exit_code == 0
            mock_client.approve_user.assert_called_with(
                "alice", can_use_server_providers=exp
            )
        mock_client.admin_set_can_use_server_providers.return_value = {
            "username": "alice",
            "can_use_server_providers": True,
        }
        assert (
            _invoke("admin users set-can-use-server-providers alice true").exit_code
            == 0
        )
        mock_client.admin_set_can_view_reports.return_value = {
            "username": "alice",
            "can_view_reports": True,
        }
        assert (
            "can_view_reports=True"
            in _invoke("admin users set-can-view-reports alice true").output
        )
        assert _invoke("admin users set-can-view-reports alice false").exit_code == 0
        assert _invoke("admin users set-can-view-reports alice maybe").exit_code == 1

    @pytest.mark.parametrize(
        ("event", "expected_in", "expected_absent"),
        [
            (
                {
                    "action": "admin.job_delete",
                    "target_type": "job",
                    "target_id": "job-1",
                },
                ["admin.job_delete", "job:job-1"],
                [],
            ),
            (
                {
                    "action": "admin.job_delete",
                    "target_type": "job",
                    "target_id": "job-1",
                    "target_label": "my-job",
                },
                ["my-job (job-1)"],
                [],
            ),
            (
                {
                    "action": "comment.delete",
                    "target_type": "comment",
                    "target_id": "122",
                    "target_label": "my-job",
                },
                ["comment on my-job (comment 122)"],
                [],
            ),
            (
                {
                    "action": "job.metadata_set",
                    "target_type": "job",
                    "target_id": "my-job",
                    "target_job_id": "job-9",
                    "target_label": "my-job",
                },
                ["my-job (job-9)"],
                ["my-job (my-job)"],
            ),
        ],
        ids=["plain-job", "resolved-label", "comment-label", "by-name-job-id-once"],
    )
    def test_admin_audit_list_target_labels(
        self, mock_client, event, expected_in, expected_absent
    ):
        mock_client.admin_list_audit.return_value = {
            "events": [
                {
                    "created_at": "2026-04-18 10:00:00",
                    "actor": "admin",
                    "outcome": "success",
                    **event,
                }
            ],
            "total": 1,
            "limit": 50,
            "offset": 0,
        }
        res = _invoke("admin audit list")
        assert res.exit_code == 0
        for t in expected_in:
            assert t in res.output
        for t in expected_absent:
            assert t not in res.output

    def test_admin_audit_list_filters_actions_and_export(self, mock_client, tmp_path):
        mock_client.admin_list_audit.return_value = {
            "events": [],
            "total": 0,
            "limit": 5,
            "offset": 10,
        }
        res = _invoke(
            "admin audit list --actor alice --action auth.login --action user.job_delete "
            "--target-type job --target-id job-1 --outcome denied --q cleanup "
            "--since 2026-01-01T00:00:00Z --until 2026-02-01T00:00:00Z --limit 5 --offset 10"
        )
        assert res.exit_code == 0 and "No results." in res.output
        mock_client.admin_list_audit.assert_called_with(
            actor="alice",
            action=["auth.login", "user.job_delete"],
            target_type="job",
            target_id="job-1",
            outcome="denied",
            q="cleanup",
            since="2026-01-01T00:00:00Z",
            until="2026-02-01T00:00:00Z",
            event_id=None,
            limit=5,
            offset=10,
        )
        assert _invoke("admin audit list --id 42").exit_code == 0
        assert mock_client.admin_list_audit.call_args.kwargs["event_id"] == 42
        assert _invoke("admin audit list --limit 501").exit_code != 0

        mock_client.admin_audit_actions.return_value = {
            "actions": [
                {
                    "action": "auth.login",
                    "label": "Auth Login",
                    "count": 3,
                    "last_seen": "2026-04-18",
                }
            ]
        }
        assert "Auth Login" in _invoke("admin audit actions").output
        mock_client.admin_audit_actions.return_value = {"actions": []}
        assert "No audit events recorded." in _invoke("admin audit actions").output

        mock_client.admin_export_audit.return_value = 42
        target = tmp_path / "audit.csv"
        ex = _invoke(
            [
                "admin",
                "audit",
                "export",
                "--format",
                "csv",
                "--output",
                str(target),
                "--actor",
                "alice",
                "--action",
                "auth.login",
            ]
        )
        assert ex.exit_code == 0 and "Saved 42 bytes" in ex.output
        mock_client.admin_export_audit.return_value = 0
        assert "Saved" not in _invoke("admin audit export").output
        assert mock_client.admin_export_audit.call_args.kwargs["output"] == "-"
        mock_client.admin_export_audit.reset_mock()
        assert _invoke("admin audit export --format xml").exit_code == 1
        mock_client.admin_export_audit.assert_not_called()
        mock_client.admin_export_audit.side_effect = RootCozError(403, "Admin required")
        assert _invoke("admin audit export").exit_code == 1

    @pytest.mark.parametrize(
        ("extra", "payload", "expected_exit", "expected_text"),
        [
            (
                "--limit 20",
                {"checked": 12, "legacy": 2, "ok": True, "first_broken_id": None},
                0,
                "Audit chain OK: 12 event(s) verified, 2 legacy row(s) skipped",
            ),
            (
                "",
                {"checked": 3, "legacy": 0, "ok": False, "first_broken_id": 7},
                1,
                "BROKEN at event 7",
            ),
            (
                "",
                {
                    "checked": 3,
                    "legacy": 0,
                    "ok": True,
                    "first_broken_id": None,
                    "truncated": True,
                    "truncated_before_id": 11,
                },
                0,
                "Audit chain OK: 3 event(s) verified, truncated before event 11",
            ),
        ],
        ids=["ok-legacy", "broken", "truncated"],
    )
    def test_admin_audit_verify_human(
        self, mock_client, extra, payload, expected_exit, expected_text
    ):
        mock_client.admin_verify_audit.return_value = payload
        res = _invoke(f"admin audit verify {extra}".strip())
        assert res.exit_code == expected_exit and expected_text in res.output

    @pytest.mark.parametrize(
        ("payload", "expected_exit"),
        [
            ({"checked": 1, "legacy": 0, "ok": True, "first_broken_id": None}, 0),
            (
                {
                    "checked": 3,
                    "legacy": 0,
                    "ok": False,
                    "first_broken_id": 7,
                    "truncated": False,
                    "truncated_before_id": None,
                },
                1,
            ),
            (
                {
                    "checked": 3,
                    "legacy": 0,
                    "ok": True,
                    "first_broken_id": None,
                    "truncated": True,
                    "truncated_before_id": 11,
                },
                0,
            ),
        ],
        ids=["ok", "broken-exits-nonzero", "truncated-exits-zero"],
    )
    def test_admin_audit_verify_json_exit_codes(
        self, mock_client, payload, expected_exit
    ):
        """NON-TRIVIAL JSON: broken audit chain exits 1 even in --json mode; truncated stays 0."""
        mock_client.admin_verify_audit.return_value = payload
        res = _invoke("--json admin audit verify")
        assert res.exit_code == expected_exit and json.loads(res.output) == payload

    def test_admin_models_free_list_add_remove_and_refresh(self, mock_client):
        mock_client.admin_list_free_models.return_value = {
            "models": [
                {"provider": "EnMaaS", "model": "glm-5-3", "created_by": "admin"}
            ]
        }
        assert _invoke("admin models free-list").exit_code == 0

        mock_client.admin_list_free_models.return_value = {
            "models": [],
            "version": "v1",
        }
        mock_client.admin_set_free_models.return_value = {
            "models": [{"provider": "EnMaaS", "model": "glm-5-3"}]
        }
        assert (
            _invoke("admin models free-add --provider EnMaaS --model glm-5-3").exit_code
            == 0
        )
        mock_client.admin_set_free_models.assert_called_once_with(
            [{"provider": "EnMaaS", "model": "glm-5-3"}], "v1"
        )

        # Case-insensitive idempotent add skips write
        mock_client.admin_set_free_models.reset_mock()
        mock_client.admin_list_free_models.return_value = {
            "models": [{"provider": "EnMaaS", "model": "glm-5-3"}]
        }
        assert (
            _invoke("admin models free-add --provider enmaas --model glm-5-3").exit_code
            == 0
        )
        mock_client.admin_set_free_models.assert_not_called()

        mock_client.admin_list_free_models.return_value = {
            "models": [
                {"provider": "EnMaaS", "model": "glm-5-3"},
                {"provider": "openai", "model": "gpt-5"},
            ],
            "version": "v2",
        }
        assert (
            _invoke(
                "admin models free-remove --provider EnMaaS --model glm-5-3"
            ).exit_code
            == 0
        )
        mock_client.admin_set_free_models.assert_called_once_with(
            [{"provider": "openai", "model": "gpt-5"}], "v2"
        )

        mock_client.refresh_ai_models.return_value = {
            "models": [{"id": "a"}, {"id": "b"}],
            "count": 2,
        }
        assert "2" in _invoke("admin models refresh").output
        mock_client.refresh_ai_models.side_effect = RootCozError(502, "Failed")
        assert _invoke("admin models refresh").exit_code == 1

    def test_admin_models_free_add_json_emits_single_document(self, mock_client):
        """NON-TRIVIAL JSON: read-modify-write GET stays silent so stdout is one JSON doc."""
        mock_client.admin_list_free_models.return_value = {"models": []}
        mock_client.admin_set_free_models.return_value = {
            "models": [{"provider": "EnMaaS", "model": "glm-5-3"}]
        }
        res = _invoke("admin models free-add --provider EnMaaS --model glm-5-3 --json")
        assert (
            res.exit_code == 0
            and json.loads(res.stdout)["models"][0]["provider"] == "EnMaaS"
        )

    @pytest.mark.parametrize(
        ("provider", "models_arg", "free_arg", "expected_models"),
        [
            (
                "ollama",
                "llama3:8b",
                None,
                [{"id": "llama3:8b", "included": True, "free": False}],
            ),
            (
                "ollama",
                "llama3:8b,model,llama3:70b",
                "llama3:8b,llama3:70b",
                [
                    {"id": "llama3:8b", "included": True, "free": True},
                    {"id": "model", "included": True, "free": False},
                    {"id": "llama3:70b", "included": True, "free": True},
                ],
            ),
            (
                "google",
                "gemini-2.5-pro",
                "gemini-2.5-flash",
                [
                    {"id": "gemini-2.5-pro", "included": True, "free": False},
                    {"id": "gemini-2.5-flash", "included": True, "free": True},
                ],
            ),
            (
                "openrouter",
                "meta-llama/llama-3-8b-instruct:free",
                None,
                [
                    {
                        "id": "meta-llama/llama-3-8b-instruct:free",
                        "included": True,
                        "free": False,
                    }
                ],
            ),
            (
                "openai",
                "gpt-5.6-luna",
                None,
                [{"id": "gpt-5.6-luna", "included": True, "free": False}],
            ),
        ],
        ids=[
            "keeps-colons",
            "free-subset",
            "free-auto-included",
            "openrouter-colon-free-verbatim",
            "plain-id",
        ],
    )
    def test_admin_server_providers_models_parsing(
        self, mock_client, provider, models_arg, free_arg, expected_models
    ):
        """CRITICAL INVARIANT: colons (llama3:8b, :free) pass verbatim; free selection is --free only."""
        mock_client.admin_set_server_provider_models.return_value = {
            "models": expected_models
        }
        cmd = (
            f"admin server-providers models --provider {provider} --models {models_arg}"
        )
        if free_arg is not None:
            cmd += f" --free {free_arg}"
        assert _invoke(cmd).exit_code == 0
        mock_client.admin_set_server_provider_models.assert_called_once_with(
            provider, expected_models
        )

    def test_admin_server_providers_list_keys_refresh_and_remove(self, mock_client):
        mock_client.admin_list_server_providers.return_value = {
            "providers": [
                {
                    "provider": "google",
                    "has_key": True,
                    "verified": True,
                    "key_scoped": True,
                    "key_scoped_status": "supported",
                    "key_scoped_source": "stored",
                    "can_refresh_models": True,
                    "models": [
                        {"id": "pro", "included": True, "free": True},
                        {"id": "flash", "included": False, "free": False},
                    ],
                },
                {
                    "provider": "openai",
                    "has_key": False,
                    "verified": False,
                    "key_scoped": False,
                },
                {
                    "provider": "mygateway",
                    "has_key": False,
                    "verified": False,
                    "key_scoped": True,
                    "key_scoped_status": None,
                    "key_scoped_source": "deployment",
                    "can_refresh_models": True,
                    "models": [{"id": "m", "included": True}],
                },
            ]
        }
        lst = _invoke("admin server-providers list")
        assert (
            "google: key=yes verified=yes key-scoped=yes key-scoped-status=supported key-scoped-source=stored can-refresh=yes models=2 included=1 free=1"
            in lst.output
        )
        assert (
            "openai: key=no verified=no key-scoped=no key-scoped-status=- key-scoped-source=- can-refresh=no models=0 included=0 free=0"
            in lst.output
        )
        assert (
            "mygateway: key=no verified=no key-scoped=yes key-scoped-status=- key-scoped-source=deployment can-refresh=yes models=1 included=1 free=0"
            in lst.output
        )

        # add & rotate-key: flag, hidden prompt (never echoes key), rejected exit 1
        for subcmd, method, ok_text in (
            ("add", "admin_add_server_provider", "Stored verified key for google"),
            (
                "rotate-key",
                "admin_rotate_server_provider_key",
                "Rotated key for google",
            ),
        ):
            getattr(mock_client, method).return_value = {
                "outcome": "accepted",
                "ok": True,
            }
            assert (
                ok_text
                in _invoke(
                    f"admin server-providers {subcmd} --provider google --api-key g-1 --verification-model m"
                ).output
            )
            getattr(mock_client, method).reset_mock()
            rp = _invoke(
                f"admin server-providers {subcmd} --provider google --verification-model m",
                input="g-hidden\n",
            )
            assert rp.exit_code == 0 and "g-hidden" not in rp.output
            getattr(mock_client, method).assert_called_once_with(
                "google", "g-hidden", "m"
            )
            getattr(mock_client, method).return_value = {
                "outcome": "rejected",
                "ok": False,
                "message": "bad",
            }
            assert (
                _invoke(
                    f"admin server-providers {subcmd} --provider google --api-key g-bad --verification-model m"
                ).exit_code
                == 1
            )

        # store-deployment-key (with count, without count, rejected)
        mock_client.admin_store_deployment_server_provider_key.return_value = {
            "outcome": "accepted",
            "ok": True,
            "model_count": 4,
        }
        assert (
            "(4 key-scoped model(s))"
            in _invoke(
                "admin server-providers store-deployment-key --provider gw --model gw/m"
            ).output
        )
        mock_client.admin_store_deployment_server_provider_key.return_value = {
            "outcome": "accepted",
            "ok": True,
        }
        assert (
            "model(s)"
            not in _invoke(
                "admin server-providers store-deployment-key --provider gw --model gw/m"
            ).output
        )
        mock_client.admin_store_deployment_server_provider_key.return_value = {
            "outcome": "rejected",
            "ok": False,
            "message": "bad",
        }
        assert (
            _invoke(
                "admin server-providers store-deployment-key --provider gw --model gw/m"
            ).exit_code
            == 1
        )

        # refresh-models: supported / unavailable / superseded
        for status, count, expected in (
            ("supported", 22, "Refreshed key-scoped models for google: 22 model(s)"),
            ("unavailable", 0, "the previous captured listing is still in use"),
            ("superseded", 0, "a concurrent credential change owns the stored listing"),
        ):
            mock_client.admin_refresh_server_provider_models.return_value = {
                "ok": True,
                "status": status,
                "model_count": count,
            }
            assert (
                expected
                in _invoke(
                    "admin server-providers refresh-models --provider google"
                ).output
            )

        # remove: warnings, empty warnings, 404
        mock_client.admin_delete_server_provider.return_value = {
            "ok": True,
            "warnings": {"selected_models": ["p"], "free_models": ["p"]},
        }
        rm = _invoke("admin server-providers remove --provider google")
        assert "selected: p" in rm.output and "free: p" in rm.output
        mock_client.admin_delete_server_provider.return_value = {
            "ok": True,
            "warnings": {"selected_models": [], "free_models": []},
        }
        assert (
            "selected: none"
            in _invoke("admin server-providers remove --provider openai").output
        )
        mock_client.admin_delete_server_provider.side_effect = RootCozError(
            404, "Not configured"
        )
        assert _invoke("admin server-providers remove --provider openai").exit_code == 1

    def test_admin_settings_crud_persist_and_integration_tests(self, mock_client):
        mock_client.admin_list_settings.return_value = [
            {
                "env_var": "JENKINS_URL",
                "value": "http://j",
                "source": "env",
                "category": "jenkins",
            },
            {
                "env_var": "JIRA_URL",
                "value": "http://jira",
                "source": "default",
                "category": "jira",
            },
        ]
        assert "JIRA_URL" in _invoke("admin settings list").output
        cat = _invoke("admin settings list --category jenkins")
        assert "JENKINS_URL" in cat.output and "JIRA_URL" not in cat.output

        mock_client.admin_set_setting.return_value = {
            "updated": {"login_lockout_enabled": "false"}
        }
        assert _invoke("admin settings set LOGIN_LOCKOUT_ENABLED false").exit_code == 0
        mock_client.admin_set_setting.assert_called_once_with(
            "login_lockout_enabled", "false"
        )

        mock_client.admin_reset_setting.return_value = {"reset": "jenkins_url"}
        assert (
            "Reset: jenkins_url" in _invoke("admin settings reset JENKINS_URL").output
        )

        mock_client.admin_persist_setting.return_value = {
            "key": "smtp_host",
            "source": "db",
        }
        assert (
            "Persisted to DB: smtp_host"
            in _invoke("admin settings persist SMTP_HOST").output
        )
        mock_client.admin_persist_setting.side_effect = RootCozError(
            400, "no env value"
        )
        assert _invoke("admin settings persist smtp_host").exit_code == 1

        mock_client.test_integration.return_value = {
            "ok": True,
            "message": "Jenkins ok",
            "details": {"authenticated_user": "u"},
        }
        t_ok = _invoke("admin settings test JENKINS")
        assert t_ok.exit_code == 0 and "authenticated_user: u" in t_ok.output
        mock_client.test_integration.assert_called_once_with("jenkins")
        mock_client.test_integration.return_value = {"ok": False, "message": "refused"}
        assert _invoke("admin settings test jenkins").exit_code == 1

        mock_client.test_user_token.return_value = {
            "ok": True,
            "message": "ok",
            "details": {"login": "octocat"},
        }
        assert "login: octocat" in _invoke("user tokens test GITHUB").output
        mock_client.test_user_token.assert_called_once_with("github")
        mock_client.test_user_token.return_value = {"ok": False, "message": "HTTP 401"}
        assert _invoke("user tokens test github").exit_code == 1

    def test_admin_settings_export_security_symlink_and_atomic_write(
        self, mock_client, tmp_path, monkeypatch
    ):
        """SECURITY INVARIANT: settings export sets 0600, refuses symlinks, and preserves existing file on mid-write error."""
        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "settings": {"jenkins_url": "http://jenkins"},
        }
        assert json.loads(_invoke("admin settings export").output)["settings"] == {
            "jenkins_url": "http://jenkins"
        }

        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "settings": {"github_token": "gh-secret"},
            "warning": "Contains decrypted secrets.",  # pragma: allowlist secret
        }
        out = tmp_path / "settings.json"
        rf = _invoke(
            ["admin", "settings", "export", "--include-sensitive", "--output", str(out)]
        )
        assert (
            rf.exit_code == 0
            and "secrets" in rf.output
            and out.stat().st_mode & 0o777 == 0o600
        )

        bad_out = tmp_path / "missing-dir" / "settings.json"
        assert (
            _invoke(["admin", "settings", "export", "--output", str(bad_out)]).exit_code
            == 1
            and not bad_out.exists()
        )

        # Symlink target refused without touching target content or permissions.
        target = tmp_path / "group-readable.json"
        target.write_text("keep")
        target.chmod(0o640)
        link = tmp_path / "link.json"
        link.symlink_to(target)
        assert (
            _invoke(["admin", "settings", "export", "--output", str(link)]).exit_code
            == 1
        )
        assert target.read_text() == "keep" and target.stat().st_mode & 0o777 == 0o640

        # Atomic replace + mid-write failure preserves pre-existing bytes and cleans temp file.
        sub = tmp_path / "atomic"
        sub.mkdir()
        existing = sub / "settings.json"
        existing.write_text('{"old": true}')
        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "settings": {"jenkins_url": "http://new"},
        }
        assert (
            _invoke(
                ["admin", "settings", "export", "--output", str(existing)]
            ).exit_code
            == 0
        )
        assert existing.stat().st_mode & 0o777 == 0o600 and list(sub.iterdir()) == [
            existing
        ]

        original_bytes = existing.read_bytes()

        class _FailingFile:
            def __init__(self, fd: int) -> None:
                self._fd = fd

            def write(self, data: str) -> int:
                raise OSError(28, "No space left on device")

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *exc: object) -> None:
                os.close(self._fd)

        monkeypatch.setattr(
            "rootcoz.cli.main.os.fdopen", lambda fd, *a, **kw: _FailingFile(fd)
        )
        assert (
            _invoke(
                ["admin", "settings", "export", "--output", str(existing)]
            ).exit_code
            == 1
        )
        assert existing.read_bytes() == original_bytes and list(sub.iterdir()) == [
            existing
        ]

    def test_admin_settings_import_and_retention_preview(self, mock_client, tmp_path):
        mock_client.admin_import_settings.return_value = {
            "applied": {"jenkins_url": {"from": "http://old", "to": "http://new"}},
            "unchanged": ["ai_call_timeout"],
            "restart_required": ["log_level"],
        }
        doc = tmp_path / "export.json"
        doc.write_text(
            json.dumps({"version": 1, "settings": {"jenkins_url": "http://new"}})
        )
        ri = _invoke(["admin", "settings", "import", "--input", str(doc)])
        assert (
            ri.exit_code == 0
            and "1 setting(s) applied, 1 unchanged" in ri.output
            and "Restart required for: log_level" in ri.output
        )

        mock_client.admin_import_settings.return_value = {
            "applied": {"k": {"from": None, "to": "v"}},
            "unchanged": [],
            "restart_required": [],
            "dry_run": True,
        }
        assert (
            "would be applied"
            in _invoke(
                ["admin", "settings", "import", "--input", str(doc), "--dry-run"]
            ).output
        )

        mock_client.admin_import_settings.reset_mock()
        assert (
            _invoke(
                ["admin", "settings", "import", "--input", str(tmp_path / "nope.json")]
            ).exit_code
            == 1
        )
        bad_utf8 = tmp_path / "bad.json"
        bad_utf8.write_bytes(b"\xff\xfe not utf-8")
        assert (
            _invoke(["admin", "settings", "import", "--input", str(bad_utf8)]).exit_code
            == 1
        )
        mock_client.admin_import_settings.assert_not_called()

        with patch(
            "rootcoz.cli.main._get_client",
            return_value=make_test_client(lambda _r: pytest.fail("must not send")),
        ):
            for content in ("[]", "null", '"str"'):
                doc.write_text(content)
                r = _invoke(["admin", "settings", "import", "--input", str(doc)])
                assert r.exit_code == 1 and "JSON object" in r.output

        # Retention preview
        resp = {
            "enabled": True,
            "retention_days": 30,
            "max_rows": 0,
            "jobs": 2,
            "truncated": False,
            "oldest_created_at": "2026-01-01 00:00:00",
            "newest_created_at": "2026-01-02 00:00:00",
            "rows": {"results": 2, "test_entries": 7},
        }
        mock_client.admin_results_retention_preview.return_value = resp
        assert "2 job(s) would be deleted" in _invoke("admin retention preview").output
        assert (
            _invoke(
                "admin retention preview --retention-days 30 --max-rows 5"
            ).exit_code
            == 0
        )
        mock_client.admin_results_retention_preview.assert_called_with(
            retention_days=30, max_rows=5
        )
        mock_client.admin_results_retention_preview.return_value = {
            **resp,
            "enabled": False,
            "jobs": 0,
            "rows": {},
        }
        assert "nothing would be deleted" in _invoke("admin retention preview").output
        assert _invoke("admin retention preview --retention-days -1").exit_code != 0

    @pytest.mark.parametrize(
        ("cmd", "method", "payload", "expected_in", "expected_absent"),
        [
            (
                "admin token-usage",
                "get_token_usage_summary",
                {
                    "today": {"calls": 10, "tokens": 5000, "cost_usd": 0.05},
                    "this_week": {"calls": 50, "tokens": 25000, "cost_usd": 0.25},
                    "this_month": {"calls": 200, "tokens": 100000, "cost_usd": 1.0},
                    "top_models": [
                        {"model": "claude-sonnet", "calls": 100, "cost_usd": 0.5}
                    ],
                },
                ["Today", "This Week", "claude-sonnet"],
                [],
            ),
            (
                "admin token-usage",
                "get_token_usage_summary",
                {
                    "today": {
                        "calls": 3,
                        "tokens": 900,
                        "cost_usd": 0.0,
                        "priced_calls": 0,
                        "cost_partial": 1,
                    },
                    "top_models": [
                        {
                            "model": "k",
                            "calls": 3,
                            "cost_usd": 0.0,
                            "priced_calls": 0,
                            "cost_partial": 1,
                        }
                    ],
                },
                ["$0.00", "0/3 calls have a recorded price", "lower bound"],
                ["N/A"],
            ),
            (
                "admin token-usage --group-by model",
                "get_token_usage",
                {
                    "total_calls": 5,
                    "total_input_tokens": 1000,
                    "total_output_tokens": 500,
                    "total_cache_read_tokens": 200,
                    "total_cache_write_tokens": 100,
                    "total_cost_usd": 0.10,
                    "priced_calls": 5,
                    "cost_partial": True,
                    "total_duration_ms": 5000,
                    "breakdown": [],
                },
                ["lower bound"],
                [],
            ),
            (
                "admin token-usage --group-by model",
                "get_token_usage",
                {
                    "total_calls": 2,
                    "total_input_tokens": 1000,
                    "total_output_tokens": 500,
                    "total_cache_read_tokens": 0,
                    "total_cache_write_tokens": 0,
                    "total_cost_usd": 0.10,
                    "priced_calls": 2,
                    "cost_partial": 0,
                    "total_duration_ms": 5000,
                    "breakdown": [
                        {
                            "group_key": "claude",
                            "call_count": 1,
                            "priced_calls": 1,
                            "cost_usd": 0.10,
                            "cost_partial": 1,
                            "avg_duration_ms": 800,
                        }
                    ],
                },
                ["lower bound"],
                [],
            ),
        ],
        ids=["summary", "unpriced-floor", "partial-total", "partial-group"],
    )
    def test_token_usage_summary_and_pricing_disclosures(
        self, mock_client, cmd, method, payload, expected_in, expected_absent
    ):
        getattr(mock_client, method).return_value = payload
        res = _invoke(cmd)
        assert res.exit_code == 0
        for t in expected_in:
            assert t in res.output
        for t in expected_absent:
            assert t not in res.output

    @pytest.mark.parametrize(
        ("cost_usd", "extra", "expected_in", "expected_absent"),
        [
            (0.01, {}, ["$0.0100"], ["(no recorded price)"]),
            (0, {"cost_partial": False}, ["$0.0000"], ["(no recorded price)"]),
            (None, {}, ["$0.0000", "(no recorded price)"], ["N/A"]),
        ],
        ids=["priced", "free-zero", "unpriced-null"],
    )
    def test_token_usage_per_job_pricing_disclosures(
        self, mock_client, cost_usd, extra, expected_in, expected_absent
    ):
        mock_client.get_token_usage_for_job.return_value = {
            "job_id": "abc-123",
            "records": [
                {
                    "call_type": "analysis",
                    "ai_provider": "claude",
                    "ai_model": "sonnet",
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cost_usd": cost_usd,
                    "duration_ms": 1200,
                    **extra,
                }
            ],
        }
        res = _invoke("admin token-usage --job-id abc-123")
        assert res.exit_code == 0 and "Job: abc-123" in res.output
        for t in expected_in:
            assert t in res.output
        for t in expected_absent:
            assert t not in res.output

    def test_token_usage_filters_csv_and_user_endpoints(self, mock_client):
        mock_client.get_token_usage.return_value = {
            "total_calls": 3,
            "total_input_tokens": 200,
            "total_output_tokens": 100,
            "total_cache_read_tokens": 800,
            "total_cache_write_tokens": 50,
            "total_cache_hit_pct": 80.0,
            "total_cost_usd": 0.50,
            "total_duration_ms": 3000,
            "breakdown": [
                {
                    "group_key": "u1",
                    "job_name": "mtv-e2e",
                    "build_number": 99,
                    "call_count": 3,
                    "cost_usd": 0.50,
                    "avg_duration_ms": 1000,
                    "cache_hit_pct": 80.0,
                    "share_pct": 100.0,
                }
            ],
        }
        res = _invoke(
            "admin token-usage --credential-source user --username alice --search mtv --group-by job --period today --provider claude"
        )
        assert (
            res.exit_code == 0
            and "Cache hit: 80.0%" in res.output
            and "mtv-e2e #99" in res.output
        )
        kw = mock_client.get_token_usage.call_args.kwargs
        assert (
            kw["credential_source"] == "user"
            and kw["username"] == "alice"
            and kw["start_date"] is not None
        )

        assert (
            "group_key"
            in _invoke("admin token-usage --group-by provider --format csv").output
        )
        assert _invoke("admin token-usage --credential-source bogus").exit_code == 1
        mock_client.get_token_usage_summary.side_effect = RootCozError(
            403, "Admin required"
        )
        assert _invoke("admin token-usage").exit_code == 1

        mock_client.get_user_token_usage.return_value = {
            "total_calls": 2,
            "total_input_tokens": 100,
            "total_output_tokens": 50,
            "total_cache_read_tokens": 100,
            "total_cache_write_tokens": 0,
            "total_cache_hit_pct": 50.0,
            "total_cost_usd": 0.12,
            "total_duration_ms": 1000,
            "breakdown": [
                {
                    "group_key": "claude / sonnet",
                    "call_count": 2,
                    "cost_usd": 0.12,
                    "avg_duration_ms": 500,
                    "cache_hit_pct": 50.0,
                    "share_pct": 100.0,
                }
            ],
        }
        assert (
            "Cache hit: 50.0%"
            in _invoke("user token-usage --group-by model --search sonnet").output
        )
        mock_client.get_user_token_usage_for_job.return_value = {
            "job_id": "job-u1",
            "records": [],
        }
        assert "Job: job-u1" in _invoke("user token-usage --job-id job-u1").output

        mock_client.get_user_token_usage.side_effect = RootCozError(401, "Unauthorized")
        u401 = _invoke("user token-usage")
        assert (
            u401.exit_code == 1
            and "as admin" not in u401.output
            and "ROOTCOZ_API_KEY" in u401.output
        )
        mock_client.get_user_token_usage.side_effect = RootCozError(403, "Forbidden")
        assert "requires admin access" not in _invoke("user token-usage").output

    def test_admin_transcripts_filter_presets_and_tag_facets(
        self, mock_client, tmp_path, capsys
    ):
        from rootcoz.cli.main import transcripts_list_cmd, transcripts_show_cmd

        def list_handler(request):
            assert request.url.path == "/api/admin/transcripts"
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "recording_enabled": False,
                    "items": [
                        {
                            "session_id": "00000000-0000-0000-0000-000000000001",
                            "size_bytes": 1234,
                            "modified_at": 1700000000.0,
                            "turns": 7,
                            "context": {
                                "job_id": "job-1",
                                "call_type": "primary",
                                "ai_model": "opus",
                            },
                        }
                    ],
                },
            )

        with patch(
            "rootcoz.cli.main._get_client",
            return_value=make_test_client(list_handler, api_key="k"),
        ):
            transcripts_list_cmd(job_id="", output_format="table", json_output=False)
            cap = capsys.readouterr()
            assert "job=job-1" in cap.out and "recording is disabled" in cap.err
            transcripts_list_cmd(job_id="", output_format="json", json_output=False)
            assert '"count": 1' in capsys.readouterr().out

        payload = '{"turn":1}\n{"turn":2}\n'
        with patch(
            "rootcoz.cli.main._get_client",
            return_value=make_test_client(
                lambda _r: httpx.Response(200, content=payload.encode()), api_key="k"
            ),
        ):
            target = tmp_path / "t.jsonl"
            transcripts_show_cmd(
                session_id="00000000-0000-0000-0000-000000000003", output=str(target)
            )
            assert "Saved" in capsys.readouterr().out and target.read_text() == payload
            for out_arg in ("-", ""):
                transcripts_show_cmd(
                    session_id="00000000-0000-0000-0000-000000000005", output=out_arg
                )
                assert capsys.readouterr().out == payload

        with patch(
            "rootcoz.cli.main._get_client",
            return_value=make_test_client(
                lambda _r: httpx.Response(404, json={"detail": "Not found"}),
                api_key="k",
            ),
        ):
            assert (
                _invoke(
                    "admin transcripts show 00000000-0000-0000-0000-000000000004"
                ).exit_code
                == 1
            )

        # Filter presets CRUD
        preset = {
            "id": 3,
            "name": "Storage unreviewed",
            "page": "dashboard",
            "scope": "user",
            "filters": {"team": ["storage"]},
            "created_at": "2026-01-01",
            "updated_at": "2026-01-01",
        }
        mock_client.list_filter_presets.return_value = [preset]
        assert "Storage unreviewed" in _invoke("config filter-presets list").output
        assert _invoke("config filter-presets list --page reports").exit_code == 0
        assert _invoke("config filter-presets list --page bogus").exit_code == 1
        mock_client.create_filter_preset.return_value = preset
        assert (
            _invoke(
                [
                    "config",
                    "filter-presets",
                    "add",
                    "Storage",
                    '{"team": ["storage"]}',
                    "--scope",
                    "server",
                ]
            ).exit_code
            == 0
        )
        assert _invoke("config filter-presets add X {bad}").exit_code == 1
        assert _invoke("config filter-presets add X {} --scope bogus").exit_code == 1
        mock_client.update_filter_preset.return_value = {**preset, "name": "Renamed"}
        assert _invoke("config filter-presets update 3 --name Renamed").exit_code == 0
        assert (
            _invoke(
                [
                    "config",
                    "filter-presets",
                    "update",
                    "3",
                    "--filters",
                    '{"tier": ["2"]}',
                ]
            ).exit_code
            == 0
        )
        assert _invoke("config filter-presets update 3").exit_code == 1
        mock_client.delete_filter_preset.return_value = None
        assert "deleted" in _invoke("config filter-presets delete 3").output

        # Tag facets
        mock_client.get_filter_facets.return_value = {
            "facets": [
                {
                    "id": "platform",
                    "name": "Platform",
                    "options": [
                        {
                            "label": "AWS",
                            "tags": ["aws"],
                            "count": 12,
                            "missing_tags": [],
                        },
                        {
                            "label": "Old",
                            "tags": ["legacy"],
                            "count": 0,
                            "missing_tags": ["legacy"],
                        },
                    ],
                }
            ]
        }
        rf = _invoke("filters facets")
        assert "AWS (12)" in rf.output and "legacy" in rf.output
        mock_client.get_filter_facets.return_value = {"facets": []}
        assert "No tag facets configured." in _invoke("admin tag-facets list").output
        facets = [
            {
                "id": "platform",
                "name": "Platform",
                "options": [{"label": "AWS", "tags": ["aws"]}],
            }
        ]
        mock_client.admin_set_tag_facets.return_value = {"updated": ["tag_facets"]}
        assert (
            _invoke(["admin", "tag-facets", "set", json.dumps(facets)]).exit_code == 0
        )
        f_file = tmp_path / "facets.json"
        f_file.write_text(json.dumps(facets), encoding="utf-8")
        assert _invoke(["admin", "tag-facets", "set", f"@{f_file}"]).exit_code == 0
        assert _invoke("admin tag-facets set {not-json").exit_code == 1
        bad_bin = tmp_path / "bin.json"
        bad_bin.write_bytes(b"\xff\xfe\x00")
        assert _invoke(["admin", "tag-facets", "set", f"@{bad_bin}"]).exit_code == 1
        mock_client.admin_reset_tag_facets.return_value = {"reset": "tag_facets"}
        assert _invoke("admin tag-facets reset").exit_code == 0


# ===========================================================================
# 9. Chat, Admin-Chat (Parametrized Mirrors) & Support-Chat Commands
# ===========================================================================

_CHAT_MODES = [
    pytest.param(
        "chat",
        ["job-1"],
        "get_chat_history",
        "send_chat_message",
        "clear_chat",
        "No chat messages",
        "Deleted 5 message(s)",
        id="chat",
    ),
    pytest.param(
        "admin-chat",
        [],
        "get_admin_chat_history",
        "send_admin_chat_message",
        "clear_admin_chat",
        "No admin chat history",
        "Cleared 5 messages",
        id="admin-chat",
    ),
]


class TestChatCommands:
    def test_chat_init_polling_failure_and_revoked_grant(self, mock_client):
        mock_client.init_chat.return_value = {
            "ready": False,
            "preparing": {"phase": "preparing"},
        }
        mock_client.get_chat_history.side_effect = [
            _preparing(session=True),
            _preparing(session=True),
            _ready(),
        ]
        with patch("time.sleep"):
            res = _invoke("chat init job-1 --provider openai --model m")
        assert (
            res.exit_code == 0
            and "Ready: True" in res.output
            and "Chat started (openai / m)" in res.output
        )
        assert mock_client.get_chat_history.call_count == 3

        mock_client.get_chat_history.reset_mock()
        mock_client.get_chat_history.side_effect = RootCozError(403, "Forbidden")
        with patch("time.sleep"):
            rev = _invoke("chat init job-1 -p openai -m m")
        assert (
            rev.exit_code == 1
            and mock_client.get_chat_history.call_count == 1
            and "Timed out" not in rev.stderr
        )

        mock_client.get_chat_history.side_effect = None
        mock_client.get_chat_history.return_value = {
            "messages": [
                {
                    "role": "assistant",
                    "content": "The chat workspace could not be prepared.",
                    "status": "failed",
                }
            ],
            "total": 1,
            "preparing": None,
            "active_session": None,
        }
        with patch("time.sleep"):
            failed = _invoke("chat init job-1 -p openai -m m")
        assert (
            failed.exit_code == 1
            and "The chat workspace could not be prepared" in failed.output
        )

    def test_chat_init_times_out_with_budget(self, mock_client):
        from rootcoz.cli import main as cli_main

        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.return_value = _preparing(session=False)
        with patch("time.sleep"):
            res = _invoke("chat init job-1 -p openai -m m")
        assert (
            res.exit_code == 1
            and mock_client.get_chat_history.call_count == cli_main.CHAT_WAIT_SECONDS
        )
        assert (
            "Timed out" in res.stderr
            and "Timed out" not in res.stdout
            and "not started" in res.output.lower()
        )
        assert cli_main.CHAT_WAIT_SECONDS > 120

    def test_chat_init_json_timeout_keeps_stdout_parseable(self, mock_client):
        """NON-TRIVIAL JSON: timeout notice goes to stderr so stdout remains valid JSON."""
        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.return_value = _preparing(session=True)
        with patch("time.sleep"):
            res = _invoke("--json chat init job-1 -p openai -m m")
        assert (
            res.exit_code == 1
            and json.loads(res.stdout)["ready"] is False
            and "Timed out" in res.stderr
        )

    @pytest.mark.parametrize(
        ("ready", "session_id"), [(True, "session-123"), (True, ""), (False, "sid")]
    )
    def test_admin_chat_init_human_only_reports_active_session(
        self, mock_client, ready, session_id
    ):
        mock_client.init_admin_chat.return_value = {
            "ready": ready,
            "session_id": session_id,
            "api_key": "do-not-print",  # pragma: allowlist secret
        }
        res = _invoke("admin-chat init --provider openai --model m")
        assert res.exit_code == 0 and "do-not-print" not in res.output
        assert ("Admin chat started" in res.output) is bool(session_id and ready)
        if not (session_id and ready):
            assert "not started" in res.output.lower()

    @pytest.mark.parametrize(
        ("cmd", "job_args", "hist_m", "send_m", "clear_m", "empty_msg", "cleared_msg"),
        _CHAT_MODES,
    )
    def test_chat_and_admin_chat_history_clear_and_error(
        self,
        mock_client,
        cmd,
        job_args,
        hist_m,
        send_m,
        clear_m,
        empty_msg,
        cleared_msg,
    ):
        getattr(mock_client, hist_m).return_value = {
            "messages": [
                {"role": "user", "content": "Status?", "created_at": "2025-01-01"},
                {
                    "role": "assistant",
                    "content": "All good.",
                    "created_at": "2025-01-01",
                },
            ],
            "total": 2,
        }
        r = _invoke([cmd, "history", *job_args])
        assert (
            r.exit_code == 0
            and "[USER]" in r.output
            and "[ASSISTANT]" in r.output
            and "All good." in r.output
        )
        getattr(mock_client, hist_m).assert_called_with(*job_args, limit=200)

        getattr(mock_client, hist_m).return_value = {"messages": [], "total": 0}
        assert empty_msg in _invoke([cmd, "history", *job_args, "--limit", "10"]).output
        getattr(mock_client, hist_m).assert_called_with(*job_args, limit=10)

        getattr(mock_client, clear_m).return_value = {"deleted": 5}
        assert cleared_msg in _invoke([cmd, "clear", *job_args]).output
        getattr(mock_client, clear_m).assert_called_once_with(*job_args)

        getattr(mock_client, hist_m).side_effect = RootCozError(403, "Forbidden")
        assert _invoke([cmd, "history", *job_args]).exit_code == 1

    @pytest.mark.parametrize(
        ("cmd", "job_args", "hist_m", "send_m", "clear_m", "empty_msg", "cleared_msg"),
        _CHAT_MODES,
    )
    def test_chat_and_admin_chat_send_ai_config_and_turn_warnings(
        self,
        mock_client,
        cmd,
        job_args,
        hist_m,
        send_m,
        clear_m,
        empty_msg,
        cleared_msg,
    ):
        getattr(mock_client, send_m).return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "q",
                "status": "completed",
            }
        }
        getattr(mock_client, hist_m).return_value = {
            "messages": [
                {
                    "id": 2,
                    "role": "assistant",
                    "content": "partial answer",
                    "status": "completed",
                },
                {
                    "id": 3,
                    "role": "system",
                    "content": "This reply may be incomplete — 503",
                },
            ],
            "total": 2,
        }
        with patch("time.sleep"):
            r1 = _invoke(
                [
                    cmd,
                    "send",
                    *job_args,
                    "q",
                    "--provider",
                    "claude",
                    "--model",
                    "opus-4",
                ]
            )
        assert (
            r1.exit_code == 0
            and "partial answer" in r1.output
            and "Note: This reply may be incomplete" in r1.output
        )
        getattr(mock_client, send_m).assert_called_with(
            *job_args, "q", ai_provider="claude", ai_model="opus-4"
        )

        getattr(mock_client, hist_m).side_effect = _long_transcript()
        with patch("time.sleep"):
            r2 = _invoke([cmd, "send", *job_args, "q"])
        assert (
            r2.exit_code == 0
            and "partial answer" in r2.output
            and "Note: This reply may be incomplete" in r2.output
        )

    def test_chat_send_resilience_and_600s_wait_cap(self, mock_client):
        from rootcoz.cli import main as cli_main

        mock_client.send_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "q",
                "status": "completed",
            }
        }
        answered = {
            "messages": [
                {
                    "id": 2,
                    "role": "assistant",
                    "content": "the answer",
                    "status": "completed",
                }
            ],
            "total": 1,
        }
        mock_client.get_chat_history.side_effect = [
            answered,
            RootCozError(detail="page lost"),
        ]
        with patch("time.sleep"):
            assert "the answer" in _invoke("chat send job-1 q").output

        pending = {
            "messages": [
                {"id": 2, "role": "assistant", "content": "", "status": "pending"}
            ],
            "total": 1,
        }
        mock_client.get_chat_history.side_effect = [pending] * 130 + [answered] * 2
        with patch("time.sleep"):
            assert "the answer" in _invoke("chat send job-1 q").output
        assert cli_main.CHAT_WAIT_SECONDS == 600

    def test_admin_chat_artifacts_and_support_chat(
        self, mock_client, tmp_path, monkeypatch
    ):
        html_file = tmp_path / "report.html"
        html_file.write_text("<html>report</html>", encoding="utf-8")
        mock_client.save_admin_chat_artifact.return_value = {
            "artifact_id": "abc-123",
            "download_url": "/api/admin-chat/artifacts/abc-123",
            "filename": "custom.html",
        }
        assert (
            "/api/admin-chat/artifacts/abc-123"
            in _invoke(
                [
                    "admin-chat",
                    "save-artifact",
                    str(html_file),
                    "--filename",
                    "custom.html",
                ]
            ).output
        )
        assert (
            _invoke(
                ["admin-chat", "save-artifact", str(tmp_path / "nope.html")]
            ).exit_code
            == 1
        )
        assert _invoke(["admin-chat", "save-artifact", str(tmp_path)]).exit_code == 1

        mock_client.download_admin_chat_artifact.return_value = b"<html>report</html>"
        out_file = tmp_path / "out.html"
        assert (
            _invoke(
                [
                    "admin-chat",
                    "download-artifact",
                    "abc-123",
                    "--output",
                    str(out_file),
                ]
            ).exit_code
            == 0
        )
        assert out_file.read_bytes() == b"<html>report</html>"
        monkeypatch.chdir(tmp_path)
        assert (
            _invoke(
                "admin-chat download-artifact abcdef12-3456-7890-abcd-ef1234567890"
            ).exit_code
            == 0
        )
        assert (
            tmp_path / "report-abcdef12.html"
        ).read_bytes() == b"<html>report</html>"
        mock_client.download_admin_chat_artifact.side_effect = RootCozError(
            404, "Not found"
        )
        assert _invoke("admin-chat download-artifact missing").exit_code == 1

        # Support chat commands + exact assistant_message_id turn matching
        mock_client.get_support_chat_config.return_value = {
            "enabled": True,
            "configured": True,
            "provider": "anthropic",
            "model": "claude-sonnet-4",
            "allow_writes": False,
        }
        assert "Read-only" in _invoke("admin support-chat config").output
        mock_client.get_support_chat_history.return_value = {
            "messages": [
                {
                    "id": 1,
                    "role": "user",
                    "content": "How does Prow work?",
                    "status": "completed",
                    "created_at": "2026-01-01",
                }
            ],
            "proposals": [],
        }
        assert "How does Prow work?" in _invoke("admin support-chat history").output
        mock_client.abort_support_chat.return_value = {"aborted": 1}
        assert "Aborted 1" in _invoke("admin support-chat abort").output
        mock_client.clear_support_chat.return_value = {"deleted": 2}
        assert "Cleared 2" in _invoke("admin support-chat clear").output
        mock_client.list_support_chat_proposals.return_value = {
            "proposals": [
                {
                    "id": "p-1",
                    "status": "pending",
                    "setting_key": "jenkins_timeout",
                    "action": "set",
                    "current_value": "30",
                    "proposed_value": "60",
                }
            ]
        }
        assert "jenkins_timeout" in _invoke("admin support-chat proposals").output
        mock_client.apply_support_chat_proposal.return_value = {
            "proposal": {
                "id": "p-1",
                "action": "set",
                "setting_key": "jenkins_timeout",
                "status": "applied",
            }
        }
        assert "Applied proposal p-1" in _invoke("admin support-chat apply p-1").output
        mock_client.cancel_support_chat_proposal.return_value = {
            "proposal": {
                "id": "p-1",
                "action": "set",
                "setting_key": "jenkins_timeout",
                "status": "cancelled",
            }
        }
        assert (
            "Cancelled proposal p-1" in _invoke("admin support-chat cancel p-1").output
        )

        mock_client.send_support_chat_message.return_value = {
            "user_message": {"id": 10},
            "assistant_message_id": 11,
        }
        mock_client.get_support_chat_history.return_value = {
            "messages": [
                {"id": 10, "role": "user", "content": "q1", "status": "completed"},
                {
                    "id": 11,
                    "role": "assistant",
                    "content": "Exact reply for turn 1",
                    "status": "completed",
                },
                {"id": 12, "role": "user", "content": "q2", "status": "completed"},
                {
                    "id": 13,
                    "role": "assistant",
                    "content": "Other turn reply",
                    "status": "completed",
                },
            ],
            "total": 4,
            "proposals": [],
        }
        sres = _invoke("admin support-chat send q1")
        assert (
            "Exact reply for turn 1" in sres.output
            and "Other turn reply" not in sres.output
        )


# ===========================================================================
# 10. Reports Commands
# ===========================================================================


class TestReportsCommands:
    def test_reports_totals_columns_and_error(self, mock_client):
        mock_client.report_totals.return_value = {
            "total_jobs": 5,
            "total_failures": 10,
            "total_reviewed": 3,
            "total_details": 5,
            "jobs": [
                {
                    "job_name": "j1",
                    "build_number": 1,
                    "failure_count": 2,
                    "passed_count": 7,
                    "reviewed_count": 1,
                    "created_at": "2025-01-01",
                }
            ],
        }
        res = _invoke("reports totals")
        assert res.exit_code == 0 and "Total jobs: 5" in res.output
        assert (
            res.output.index("FAILURES")
            < res.output.index("PASSED")
            < res.output.index("REVIEWED")
        )
        mock_client.report_totals.side_effect = RootCozError(500, "Server error")
        assert _invoke("reports totals").exit_code == 1

    @pytest.mark.parametrize(
        ("extra", "expected_kwargs"),
        [
            (
                "--team alpha --from 2025-01-01",
                {"team": "alpha", "date_from": "2025-01-01"},
            ),
            (
                "--status completed --tags nightly,smoke",
                {"status": "completed", "tags": ["nightly", "smoke"]},
            ),
            (
                "--tags nightly --exclude-tags flaky,wip",
                {"tags": ["nightly"], "exclude_tags": ["flaky", "wip"]},
            ),
            ("--review-status reviewed", {"review_status": "reviewed"}),
            (
                "--test-name needle --test-name-mode exact",
                {"test_name": "needle", "test_name_mode": "exact"},
            ),
        ],
        ids=["team-date", "status-tags", "exclude-tags", "review-status", "test-name"],
    )
    def test_reports_totals_filters(self, mock_client, extra, expected_kwargs):
        mock_client.report_totals.return_value = {
            "total_jobs": 0,
            "total_failures": 0,
            "total_reviewed": 0,
            "total_details": 0,
            "jobs": [],
        }
        assert _invoke(f"reports totals {extra}").exit_code == 0
        kw = mock_client.report_totals.call_args.kwargs
        for k, v in expected_kwargs.items():
            assert kw[k] == v

    @pytest.mark.parametrize(
        ("flag", "values"),
        [
            ("--test-result", ("passed", "has_failures", "no_failures")),
            (
                "--review-status",
                (
                    "not_reviewed",
                    "partially_reviewed",
                    "has_unreviewed",
                    "fully_reviewed",
                ),
            ),
        ],
        ids=["test-result", "review-status"],
    )
    def test_reports_shared_filters_across_all_subcommands(
        self, mock_client, flag, values
    ):
        mock_client.report_totals.return_value = {
            "total_jobs": 0,
            "total_failures": 0,
            "total_reviewed": 0,
            "total_details": 0,
            "jobs": [],
        }
        mock_client.report_classification_overrides.return_value = {
            "total": 0,
            "groups": [],
            "details": [],
        }
        mock_client.report_issues_created.return_value = {
            "total": 0,
            "github_total": 0,
            "jira_total": 0,
            "issues": [],
        }
        kw_key = flag.lstrip("-").replace("-", "_")
        for val in values:
            for subcmd, method in (
                ("totals", "report_totals"),
                ("overrides", "report_classification_overrides"),
                ("issues", "report_issues_created"),
            ):
                assert _invoke(f"reports {subcmd} {flag} {val}").exit_code == 0
                assert getattr(mock_client, method).call_args.kwargs[kw_key] == val

    def test_reports_overrides_accuracy_breakdown_and_issues(self, mock_client):
        mock_client.report_classification_overrides.return_value = {
            "total": 3,
            "groups": [{"from": "CODE ISSUE", "to": "PRODUCT BUG", "count": 3}],
            "details": [],
        }
        r1 = _invoke("reports overrides")
        assert (
            r1.exit_code == 0
            and "Total overrides: 3" in r1.output
            and "(by override date)" not in r1.output
        )

        for (
            total,
            ai_ok,
            hum_rev,
            auto_rev,
            hum_pct,
            rev_grp,
            ov_grp,
            grp_pct,
            grp_ok,
        ) in (
            (4, 8, 7, 3, 42.9, 4, 1, 75.0, 3),
            (0, 2, 2, 0, 50.0, 2, 1, 50.0, 1),
        ):
            mock_client.report_classification_overrides.return_value = {
                "total": total,
                "total_reviewed": hum_rev + auto_rev + (2 if total else 0),
                "ai_correct": ai_ok,
                "ai_accuracy_pct": 66.7,
                "human_reviewed": hum_rev,
                "auto_reviewed": auto_rev,
                "human_ai_accuracy_pct": hum_pct,
                "reviewed_groups": rev_grp,
                "overridden_groups": ov_grp,
                "group_accuracy_pct": grp_pct,
                "groups": [],
                "details": [],
            }
            out = _invoke("reports overrides").output
            assert f"Total overrides: {total} (by override date)" in out
            assert f"Human reviewed (by review date): {hum_rev}" in out
            assert (
                f"Error-group accuracy (by review date): {grp_pct}% ({grp_ok}/{rev_grp} groups correct, {ov_grp} overridden)"
                in out
            )

        mock_client.report_issues_created.return_value = {
            "total": 2,
            "github_total": 1,
            "jira_total": 1,
            "issues": [
                {
                    "issue_type": "GitHub Issue",
                    "title": "Bug",
                    "job_name": "j1",
                    "created_by": "u",
                    "created_at": "2025-01-01",
                }
            ],
        }
        assert "Total issues created: 2" in _invoke("reports issues").output


class TestAdminDbBackupCommand:
    """Tests for `rootcoz admin db-backup`."""

    def test_db_backup_explicit_output_path(self, mock_client, tmp_path):
        target = tmp_path / "backup.db.gz"
        mock_client.admin_download_db_backup.return_value = 4096

        res = runner.invoke(app, ["admin", "db-backup", "-o", str(target)])
        assert res.exit_code == 0, res.output
        mock_client.admin_download_db_backup.assert_called_once_with(str(target))
        assert f"Saved database backup to {target} (4096 bytes)" in res.output

    def test_db_backup_default_filename(self, mock_client):
        mock_client.admin_download_db_backup.return_value = 1024

        res = runner.invoke(app, ["admin", "db-backup"])
        assert res.exit_code == 0, res.output
        mock_client.admin_download_db_backup.assert_called_once()
        chosen_path = mock_client.admin_download_db_backup.call_args[0][0]
        assert re.match(r"^rootcoz-results-\d{8}T\d{6}Z\.db\.gz$", chosen_path)
        assert f"Saved database backup to {chosen_path} (1024 bytes)" in res.output

    def test_db_backup_stdout_prints_no_status_noise(self, mock_client):
        mock_client.admin_download_db_backup.return_value = 2048

        res = runner.invoke(app, ["admin", "db-backup", "-o", "-"])
        assert res.exit_code == 0, res.output
        mock_client.admin_download_db_backup.assert_called_once_with("-")
        assert res.output == ""

    def test_db_backup_error_exits_nonzero(self, mock_client, tmp_path):
        mock_client.admin_download_db_backup.side_effect = RootCozError(
            status_code=409,
            detail="A database backup is already in progress. Try again shortly.",
        )

        res = runner.invoke(
            app, ["admin", "db-backup", "-o", str(tmp_path / "out.db.gz")]
        )
        assert res.exit_code == 1
        assert "already in progress" in res.output

    def test_cli_and_db_backup_import_cleanly_without_fcntl(self):
        script = (
            "import os, re, sys\n"
            "sys.modules['fcntl'] = None\n"
            "for attr in ('O_DIRECTORY', 'O_NOFOLLOW', 'O_NONBLOCK', 'O_CLOEXEC'):\n"
            "    if hasattr(os, attr):\n"
            "        delattr(os, attr)\n"
            "import rootcoz.cli.main as cli_main\n"
            "import rootcoz.db_backup as db_backup\n"
            "from typer.testing import CliRunner\n"
            "name = cli_main.default_backup_filename()\n"
            "assert re.match(r'^rootcoz-results-\\d{8}T\\d{6}Z\\.db\\.gz$', name), name\n"
            "res = CliRunner().invoke(cli_main.app, ['--help'])\n"
            "assert res.exit_code == 0, res.output\n"
            "assert db_backup.default_backup_filename().startswith('rootcoz-results-')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout


class TestPushCommand:
    """Push CLI flags and help copy for Greenwave waiver options (#183)."""

    def test_push_help_documents_greenwave_defaults_and_optional_comment(self):
        """CLI help and client docstring document push waiver options cleanly."""
        command = get_command(app).commands["push"]
        help_by_option = {param.name: param.help or "" for param in command.params}

        assert "subject_identifier" not in help_by_option
        assert "product_version" not in help_by_option

        tc_help = " ".join(help_by_option["testcase"].split())
        assert "repeatable" in tc_help
        assert "waiver metadata" in tc_help

        comment_help = " ".join(help_by_option["waiver_comment"].split())
        assert "additional WaiverDB comment" in comment_help
        assert "appended on a new line" in comment_help
        assert "greenwave_waiver_comment from config.toml" in comment_help
        assert "GREENWAVE_DEFAULT_WAIVER_COMMENT" in comment_help

        plugin_help = help_by_option["plugin"]
        for plugin in ("reportportal", "datadog", "greenwave"):
            assert plugin in plugin_help

        client_doc = " ".join((RootCozClient.push_to_exporter.__doc__ or "").split())
        assert "GREENWAVE_DEFAULT_WAIVER_COMMENT" in client_doc
        assert "repeatable" in client_doc

    def test_push_reportportal_preserves_empty_child_job_name_flag(self, mock_client):
        mock_client.push_reportportal.return_value = {
            "pushed": 0,
            "unmatched": [],
            "errors": [],
            "launch_id": None,
        }
        result = runner.invoke(
            app,
            [
                "push-reportportal",
                "job-1",
                "--child-job-name",
                "",
            ],
        )
        assert result.exit_code == 0
        mock_client.push_reportportal.assert_called_once_with(
            "job-1",
            child_job_name="",
            child_build_number=None,
        )

    def test_push_preserves_empty_child_job_name_flag(self, mock_client):
        mock_client.push_to_exporter.return_value = {
            "pushed": 0,
            "errors": [],
            "message": "",
        }
        result = runner.invoke(
            app,
            [
                "push",
                "job-1",
                "--plugin",
                "greenwave",
                "--child-job-name",
                "",
            ],
        )
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-1",
            "greenwave",
            child_job_name="",
            child_build_number=None,
            waiver_comment=None,
            testcase=None,
        )

    def test_push_greenwave_flags(self, mock_client):
        mock_client.push_to_exporter.return_value = {
            "pushed": 1,
            "skipped": 0,
            "waived": 1,
            "errors": [],
            "message": "Submitted waiver to Greenwave",
        }
        result = runner.invoke(
            app,
            [
                "push",
                "job-123",
                "--plugin",
                "greenwave",
                "--waiver-comment",
                "known flake",
            ],
        )
        assert result.exit_code == 0
        assert "Submitted waiver to Greenwave" in result.output
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            waiver_comment="known flake",
            testcase=None,
        )

    def test_push_greenwave_repeatable_testcase_flags(self, mock_client):
        mock_client.push_to_exporter.return_value = {
            "pushed": 2,
            "skipped": 0,
            "waived": 2,
            "errors": [],
            "message": "Submitted 2 waivers to Greenwave",
        }
        result = runner.invoke(
            app,
            [
                "push",
                "job-123",
                "--plugin",
                "greenwave",
                "--testcase",
                "suite.tc-a",
                "--testcase",
                "suite.tc-b",
                "--waiver-comment",
                "known flake",
            ],
        )
        assert result.exit_code == 0
        assert "Submitted 2 waivers to Greenwave" in result.output
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            waiver_comment="known flake",
            testcase=["suite.tc-a", "suite.tc-b"],
        )

    @staticmethod
    def _invoke_push_with_saved_waiver_comment(
        mock_client: MagicMock,
        plugin: str = "greenwave",
        extra_args: list[str] | None = None,
        saved_comment: str = "cfg comment",
    ):
        mock_client.push_to_exporter.return_value = {
            "pushed": 1,
            "errors": [],
            "message": "Submitted waiver to Greenwave",
        }
        args = ["--server", "mygw", "push", "job-123", "-p", plugin]
        if extra_args:
            args.extend(extra_args)
        with patch(
            "rootcoz.cli.main.get_server_config",
            return_value=ServerConfig(
                url=_TEST_SERVER,
                greenwave_waiver_comment=saved_comment,
            ),
        ):
            # Use a server NAME (not URL) so _resolve_server consults the config
            return runner.invoke(app, args)

    def test_push_greenwave_config_fallback(self, mock_client):
        """Omitted --waiver-comment falls back to greenwave_waiver_comment from ServerConfig."""
        result = self._invoke_push_with_saved_waiver_comment(mock_client)
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            waiver_comment="cfg comment",
            testcase=None,
        )

    @pytest.mark.parametrize(
        ("raw_comment", "expected"),
        [
            ("", ""),
            ("   ", ""),
            ("  cli comment  ", "cli comment"),
        ],
    )
    def test_push_greenwave_waiver_comment_flag_overrides_profile(
        self, mock_client, raw_comment, expected
    ):
        """Explicit --waiver-comment trims or forwards '' to suppress profile defaults."""
        result = self._invoke_push_with_saved_waiver_comment(
            mock_client,
            extra_args=["--waiver-comment", raw_comment],
        )
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            waiver_comment=expected,
            testcase=None,
        )

    def test_push_non_greenwave_ignores_greenwave_waiver_comment_profile(
        self, mock_client
    ):
        """Non-greenwave plugins ignore greenwave_waiver_comment from config."""
        result = self._invoke_push_with_saved_waiver_comment(
            mock_client,
            plugin="reportportal",
        )
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "reportportal",
            child_job_name=None,
            child_build_number=None,
            waiver_comment=None,
            testcase=None,
        )


class TestGreenwaveWaiverCommands:
    def test_removed_policy_and_suggestion_commands_absent(self):
        root_cmd = get_command(app)
        assert "greenwave" not in root_cmd.commands["admin"].commands
        assert "greenwave-suggestions" not in root_cmd.commands["results"].commands
        assert "greenwave-status" in root_cmd.commands["results"].commands

    def test_results_greenwave_status_text_and_json(self, mock_client):
        payload = {
            "job_id": "job-123",
            "subject_type": "koji_build",
            "subject_identifier": "pkg-2.0-1.el9",
            "product_version": "rhel-9",
            "testcases": [
                {
                    "testcase": "suite.tc-1",
                    "waived": True,
                    "waiver_id": 42,
                    "username": "alice",
                    "timestamp": "2026-04-10T12:00:00",
                    "comment": "Known flake",
                },
                {
                    "testcase": "suite.tc-2",
                    "waived": False,
                    "waiver_id": None,
                    "username": None,
                    "timestamp": None,
                    "comment": None,
                },
            ],
        }
        mock_client.get_greenwave_status.return_value = payload

        res = runner.invoke(app, ["results", "greenwave-status", "job-123"])
        assert res.exit_code == 0, res.output
        mock_client.get_greenwave_status.assert_called_once_with("job-123")
        assert "Job ID: job-123" in res.output
        assert "Subject type: koji_build" in res.output
        assert "Subject identifier: pkg-2.0-1.el9" in res.output
        assert "Product version: rhel-9" in res.output
        assert (
            "[waived] suite.tc-1 (waiver #42, by alice, 2026-04-10T12:00:00)"
            in res.output
        )
        assert "[unwaived] suite.tc-2" in res.output

        mock_client.get_greenwave_status.reset_mock()
        res_json = runner.invoke(
            app, ["results", "greenwave-status", "job-123", "--json"]
        )
        assert res_json.exit_code == 0, res_json.output
        assert json.loads(res_json.output) == payload
        mock_client.get_greenwave_status.assert_called_once_with("job-123")

    def test_results_greenwave_status_error(self, mock_client):
        mock_client.get_greenwave_status.side_effect = RootCozError(
            "This job has no waiver metadata."
        )
        res = runner.invoke(app, ["results", "greenwave-status", "job-no-waiver"])
        assert res.exit_code == 1
        assert "This job has no waiver metadata." in res.output

    @pytest.mark.parametrize("subcmd", ["analyze", "submit"])
    def test_analyze_and_submit_with_waiver_flags(self, mock_client, subcmd):
        target = mock_client.submit if subcmd == "submit" else mock_client.analyze
        target.return_value = {
            "job_id": "job-waiver-1",
            "status": "queued",
            "result_url": "/results/job-waiver-1",
        }
        res = runner.invoke(
            app,
            [
                subcmd,
                "--job-name",
                "gating-job",
                "--build-number",
                "42",
                "--waiver-subject-type",
                " koji_build ",
                "--waiver-subject-identifier",
                " pkg-2.0-1.el9 ",
                "--waiver-product-version",
                " rhel-9 ",
                "--waiver-testcase",
                " suite.tc-1 ",
                "--waiver-testcase",
                "suite.tc-2",
                "--waiver-testcase",
                "suite.tc-1",
            ],
        )
        assert res.exit_code == 0, res.output
        target.assert_called_once()
        _, kwargs = target.call_args
        assert kwargs["waiver"] == {
            "subject_type": "koji_build",
            "subject_identifier": "pkg-2.0-1.el9",
            "product_version": "rhel-9",
            "testcases": ["suite.tc-1", "suite.tc-2"],
        }

    @pytest.mark.parametrize("subcmd", ["analyze", "submit"])
    def test_analyze_and_submit_partial_waiver_flags_error(self, mock_client, subcmd):
        res = runner.invoke(
            app,
            [
                subcmd,
                "--job-name",
                "gating-job",
                "--build-number",
                "42",
                "--waiver-subject-type",
                "koji_build",
                "--waiver-testcase",
                "suite.tc-1",
            ],
        )
        assert res.exit_code == 2
        plain = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
        assert "All 4 waiver options" in plain
        assert "--waiver-subject-identifier" in plain
        assert "--waiver-product-version" in plain
        mock_client.analyze.assert_not_called()
        mock_client.submit.assert_not_called()

    def test_analyze_waiver_blank_and_excess_testcases_rejected(self, mock_client):
        blank_res = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "gating-job",
                "--build-number",
                "42",
                "--waiver-subject-type",
                "koji_build",
                "--waiver-subject-identifier",
                "pkg-1",
                "--waiver-product-version",
                "rhel-9",
                "--waiver-testcase",
                "   ",
            ],
        )
        assert blank_res.exit_code == 2
        assert "blank" in blank_res.output.lower()

        many_args = [
            "analyze",
            "--job-name",
            "gating-job",
            "--build-number",
            "42",
            "--waiver-subject-type",
            "koji_build",
            "--waiver-subject-identifier",
            "pkg-1",
            "--waiver-product-version",
            "rhel-9",
        ]
        for idx in range(51):
            many_args.extend(["--waiver-testcase", f"suite.tc-{idx}"])
        many_res = runner.invoke(app, many_args)
        assert many_res.exit_code == 2
        assert "at most 50" in many_res.output

        long_res = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "gating-job",
                "--build-number",
                "42",
                "--waiver-subject-type",
                "koji_build",
                "--waiver-subject-identifier",
                "pkg-1",
                "--waiver-product-version",
                "rhel-9",
                "--waiver-testcase",
                "t" * 513,
            ],
        )
        assert long_res.exit_code == 2
        assert "512" in long_res.output

        help_res = runner.invoke(app, ["analyze", "--help"])
        assert help_res.exit_code == 0
        assert "my-product-4.2" in help_res.output
        assert "cnv-4.18" not in help_res.output

        mock_client.analyze.assert_not_called()


class TestAdminScheduledDbBackupSubcommands:
    """Tests for `rootcoz admin db-backup <subcommand>` (#817)."""

    @pytest.mark.parametrize(
        ("args", "method_name", "return_value", "expected_output"),
        [
            (
                ["admin", "db-backup", "destinations"],
                "admin_list_db_backup_destinations",
                [
                    {
                        "name": "local",
                        "display_name": "Local directory",
                        "configured": True,
                        "config_error": None,
                    }
                ],
                "local (Local directory)",
            ),
            (
                ["admin", "db-backup", "status"],
                "admin_get_db_backup_status",
                {
                    "enabled": True,
                    "destination": "local",
                    "destination_configured": True,
                    "schedule_mode": "daily",
                    "retention_count": 7,
                    "next_run_at": "2026-04-18T02:00:00+00:00",
                    "last_status": "success",
                    "last_run_at": "2026-04-17T02:00:00+00:00",
                    "last_filename": "rootcoz-results-20260417T020000Z.db.gz",
                },
                "Enabled: yes",
            ),
            (
                [
                    "admin",
                    "db-backup",
                    "test-destination",
                    "--destination",
                    "local",
                    "--dir",
                    "/backups",
                ],
                "admin_test_db_backup_destination",
                {
                    "ok": True,
                    "destination": "local",
                    "detail": "Directory is reachable and writable.",
                },
                "OK",
            ),
            (
                ["admin", "db-backup", "status"],
                "admin_get_db_backup_status",
                {
                    "enabled": True,
                    "destination": "local",
                    "destination_configured": True,
                    "schedule_mode": "minutes",
                    "interval_minutes": 15,
                    "retention_count": 7,
                    "next_run_at": "2026-04-18T02:15:00+00:00",
                    "last_status": "success",
                    "last_run_at": "2026-04-18T02:00:00+00:00",
                    "last_filename": "rootcoz-results-20260418T020000Z.db.gz",
                },
                "every 15m",
            ),
            (
                ["admin", "db-backup", "run"],
                "admin_run_db_backup",
                {
                    "status": "success",
                    "destination": "local",
                    "filename": "rootcoz-results-20260417T020000Z.db.gz",
                    "size_bytes": 2048,
                    "pruned_count": 1,
                },
                "rootcoz-results-20260417T020000Z.db.gz",
            ),
            (
                ["admin", "db-backup", "list"],
                "admin_list_stored_db_backups",
                {
                    "destination": "local",
                    "configured": True,
                    "backups": [
                        {
                            "filename": "rootcoz-results-20260417T020000Z.db.gz",
                            "size_bytes": 2048,
                            "created_at": "2026-04-17T02:00:00+00:00",
                        }
                    ],
                },
                "rootcoz-results-20260417T020000Z.db.gz",
            ),
            (
                [
                    "admin",
                    "db-backup",
                    "download",
                    "rootcoz-results-20260417T020000Z.db.gz",
                    "-o",
                    "/tmp/out.db.gz",
                ],
                "admin_download_stored_db_backup",
                2048,
                "Downloaded rootcoz-results-20260417T020000Z.db.gz",
            ),
            (
                [
                    "admin",
                    "db-backup",
                    "delete",
                    "rootcoz-results-20260417T020000Z.db.gz",
                    "--yes",
                ],
                "admin_delete_stored_db_backup",
                {"deleted": True, "destination": "local"},
                "Deleted rootcoz-results-20260417T020000Z.db.gz",
            ),
        ],
    )
    def test_subcommands(
        self, mock_client, args, method_name, return_value, expected_output
    ):
        getattr(mock_client, method_name).return_value = return_value
        res = runner.invoke(app, args)
        assert res.exit_code == 0, res.output
        assert expected_output in res.output


class TestUserTokensAndCustomActionsCli:
    """Table-driven CLI tests for user tokens (gitlab_token) and custom HTTP actions (#821)."""

    def test_user_tokens_show_never_echoes_raw_secrets(self, mock_client):
        mock_client.get_user_tokens.return_value = {
            "github_token": "ghp_raw_secret_value",
            "gitlab_token_set": True,
            "jira_email": "alice@example.com",
            "jira_token": "jira_raw_secret_value",
            "jira_sa_token": "ATST-raw-sa-secret",
        }
        res = _invoke("user tokens show")
        assert res.exit_code == 0, res.output
        assert "gitlab_token" in res.output and "alice@example.com" in res.output
        for secret in (
            "ghp_raw_secret_value",
            "jira_raw_secret_value",
            "ATST-raw-sa-secret",
        ):
            assert secret not in res.output

        # Unset gitlab_token renders cleanly as unset.
        mock_client.get_user_tokens.return_value = {
            "github_token": "",
            "gitlab_token_set": False,
            "jira_email": "",
            "jira_token": "",
            "jira_sa_token": "",
        }
        unset = _invoke("user tokens show")
        assert unset.exit_code == 0 and "unset" in unset.output

    @pytest.mark.parametrize(
        ("args", "expected_kwargs", "expected_exit", "expected_sub"),
        [
            (
                ["user", "tokens", "set", "--gitlab-token", "glpat-abc"],
                {"gitlab_token": "glpat-abc"},
                0,
                "gitlab_token (set)",
            ),
            (
                ["user", "tokens", "set", "--clear-gitlab-token"],
                {"gitlab_token": ""},
                0,
                "gitlab_token (cleared)",
            ),
            (
                [
                    "user",
                    "tokens",
                    "set",
                    "--gitlab-token",
                    "glpat-abc",
                    "--clear-gitlab-token",
                ],
                None,
                1,
                "Cannot combine --gitlab-token and --clear-gitlab-token",
            ),
            (
                ["user", "tokens", "set"],
                None,
                1,
                "Specify at least one token option",
            ),
        ],
        ids=["set-gitlab", "clear-gitlab", "conflict-gitlab", "no-options"],
    )
    def test_user_tokens_set(
        self, mock_client, args, expected_kwargs, expected_exit, expected_sub
    ):
        mock_client.save_user_tokens.return_value = {"ok": True, "saved": True}
        res = _invoke(args)
        assert res.exit_code == expected_exit, res.output
        assert expected_sub in res.output
        if expected_kwargs is None:
            mock_client.save_user_tokens.assert_not_called()
        else:
            mock_client.save_user_tokens.assert_called_once_with(**expected_kwargs)

    @pytest.mark.parametrize(
        ("payload", "args", "expected_subs"),
        [
            (
                {
                    "job_id": "job-1",
                    "job_actions": [
                        {
                            "id": "notify",
                            "label": "Notify Team",
                            "min_role": "reviewer",
                            "description": "Send alert",
                        }
                    ],
                    "failure_actions": {
                        "test_a": [
                            {
                                "id": "retrigger",
                                "label": "Retrigger",
                                "min_role": "operator",
                            }
                        ]
                    },
                    "links": {
                        "job": [
                            {
                                "action_label": "Notify Team",
                                "label": "Alert #1",
                                "url": "https://hook.test/1",
                            }
                        ],
                        "failures": {
                            "test_a": [
                                {
                                    "action_id": "retrigger",
                                    "label": "Build #42",
                                    "url": "https://ci.test/42",
                                }
                            ]
                        },
                    },
                },
                ["results", "actions", "job-1"],
                (
                    "Job actions (1):",
                    "notify: Notify Team",
                    "Failure actions:",
                    "test_a:",
                    "retrigger: Retrigger",
                    "Alert #1: https://hook.test/1",
                    "Build #42: https://ci.test/42",
                ),
            ),
            (
                {
                    "job_id": "job-1",
                    "job_actions": [],
                    "failure_actions": {},
                    "links": {"job": [], "failures": {}},
                },
                ["results", "actions", "job-1"],
                ("No custom actions or links available",),
            ),
            (
                {
                    "job_id": "job-1",
                    "job_actions": [{"id": "notify", "label": "Notify"}],
                    "failure_actions": {},
                    "links": {"job": [], "failures": {}},
                },
                ["--json", "results", "actions", "job-1"],
                ('"job_id": "job-1"', '"id": "notify"'),
            ),
        ],
        ids=["human-full", "human-empty", "json"],
    )
    def test_results_actions(self, mock_client, payload, args, expected_subs):
        mock_client.list_job_actions.return_value = payload
        res = _invoke(args)
        assert res.exit_code == 0, res.output
        for sub in expected_subs:
            assert sub in res.output
        mock_client.list_job_actions.assert_called_once_with("job-1")

    @pytest.mark.parametrize(
        ("args", "api_resp", "expected_call", "expected_exit", "expected_sub"),
        [
            (
                [
                    "results",
                    "run-action",
                    "job-1",
                    "retrigger",
                    "--test-name",
                    "test_a",
                    "--child-job",
                    "child-1",
                    "--child-build",
                    "5",
                    "--input-json",
                    '{"dry_run": true, "env": "dev"}',
                    "--input",
                    "env=stage",
                    "--input",
                    "note=a=b",
                ],
                {
                    "ok": True,
                    "action_id": "retrigger",
                    "message": "Queued",
                    "links": [{"label": "Run #9", "url": "https://ci.test/9"}],
                },
                {
                    "inputs": {"dry_run": True, "env": "stage", "note": "a=b"},
                    "test_name": "test_a",
                    "child_job_name": "child-1",
                    "child_build_number": 5,
                },
                0,
                "retrigger: OK - Queued",
            ),
            (
                ["results", "run-action", "job-1", "notify"],
                {
                    "ok": False,
                    "action_id": "notify",
                    "message": "Denied remotely",
                    "links": [],
                },
                {
                    "inputs": {},
                    "test_name": "",
                    "child_job_name": "",
                    "child_build_number": 0,
                },
                1,
                "notify: FAILED - Denied remotely",
            ),
            (
                ["--json", "results", "run-action", "job-1", "notify"],
                {"ok": False, "action_id": "notify", "message": "Nope", "links": []},
                {
                    "inputs": {},
                    "test_name": "",
                    "child_job_name": "",
                    "child_build_number": 0,
                },
                1,
                '"ok": false',
            ),
            (
                [
                    "results",
                    "run-action",
                    "job-1",
                    "notify",
                    "--input",
                    "bad_pair_secret_pw",
                ],
                None,
                None,
                1,
                "KEY=VALUE",
            ),
            (
                [
                    "results",
                    "run-action",
                    "job-1",
                    "notify",
                    "--input-json",
                    "{bad-secret",
                ],
                None,
                None,
                1,
                "Invalid --input-json",
            ),
            (
                [
                    "results",
                    "run-action",
                    "job-1",
                    "notify",
                    "--input-json",
                    '["not-obj"]',
                ],
                None,
                None,
                1,
                "must be a JSON object",
            ),
        ],
        ids=[
            "ok-with-inputs-and-override",
            "remote-ok-false-human",
            "remote-ok-false-json",
            "bad-input-pair-no-leak",
            "bad-input-json-no-leak",
            "non-object-input-json",
        ],
    )
    def test_results_run_action(
        self, mock_client, args, api_resp, expected_call, expected_exit, expected_sub
    ):
        if api_resp is not None:
            mock_client.execute_job_action.return_value = api_resp
        res = _invoke(args)
        assert res.exit_code == expected_exit, res.output
        assert expected_sub in res.output
        assert "bad_pair_secret_pw" not in res.output
        assert "{bad-secret" not in res.output
        if expected_call is None:
            mock_client.execute_job_action.assert_not_called()
        else:
            mock_client.execute_job_action.assert_called_once_with(
                "job-1", args[args.index("run-action") + 2], **expected_call
            )

    @pytest.mark.parametrize(
        (
            "case",
            "extra_args",
            "stdin_text",
            "is_tty",
            "prompt_values",
            "expected_inputs",
            "expected_exit",
            "expected_sub",
            "forbidden_sub",
        ),
        [
            (
                "bool-inputs-and-string-inputs",
                [
                    "--bool-input",
                    "a=true",
                    "--bool-input",
                    "b=FALSE",
                    "--bool-input",
                    "c=1",
                    "--bool-input",
                    "d=0",
                    "--bool-input",
                    "e=Yes",
                    "--bool-input",
                    "f=no",
                    "--input",
                    "text_flag=true",
                ],
                None,
                False,
                None,
                {
                    "a": True,
                    "b": False,
                    "c": True,
                    "d": False,
                    "e": True,
                    "f": False,
                    "text_flag": "true",
                },
                0,
                "retrigger: OK",
                None,
            ),
            (
                "bool-input-invalid-value",
                ["--bool-input", "dry_run=maybe"],
                None,
                False,
                None,
                None,
                1,
                "Invalid --bool-input value",
                "maybe",
            ),
            (
                "bool-input-missing-equals",
                ["--bool-input", "dry_run"],
                None,
                False,
                None,
                None,
                1,
                "KEY=VALUE",
                None,
            ),
            (
                "secret-input-piped-stdin",
                ["--secret-input", "api_token", "--secret-input", "pin"],
                "super-secret-token\r\n1234\n",
                False,
                None,
                {"api_token": "super-secret-token", "pin": "1234"},
                0,
                "retrigger: OK",
                "super-secret-token",
            ),
            (
                "secret-input-tty-prompt",
                ["--secret-input", "api_token"],
                None,
                True,
                ["tty-secret-pw"],
                {"api_token": "tty-secret-pw"},
                0,
                "retrigger: OK",
                "tty-secret-pw",
            ),
            (
                "secret-input-rejects-key-value",
                ["--secret-input", "api_token=leaked-pw"],
                None,
                False,
                None,
                None,
                1,
                "only the input NAME",
                "leaked-pw",
            ),
            (
                "secret-input-invalid-name",
                ["--secret-input", "   "],
                None,
                False,
                None,
                None,
                1,
                "Invalid --secret-input name",
                None,
            ),
            (
                "secret-input-eof-on-stdin",
                ["--secret-input", "api_token"],
                "",
                False,
                None,
                None,
                1,
                "Missing stdin value",
                None,
            ),
            (
                "input-file-merge-precedence",
                [
                    "--input-file",
                    "{INPUT_FILE}",
                    "--input-json",
                    '{"from_json": "j", "override_me": "json", "bool_key": "str"}',
                    "--input",
                    "override_me=cli",
                    "--bool-input",
                    "bool_key=yes",
                    "--secret-input",
                    "secret_key",
                ],
                "top-secret-win\n",
                False,
                None,
                {
                    "base": 42,
                    "from_json": "j",
                    "override_me": "cli",
                    "bool_key": True,
                    "secret_key": "top-secret-win",  # pragma: allowlist secret
                },
                0,
                "retrigger: OK",
                "top-secret-win",
            ),
            (
                "input-file-stdin-dash",
                ["--input-file", "-"],
                '{"dry_run": true, "password": "stdin-json-secret"}',  # pragma: allowlist secret
                False,
                None,
                {
                    "dry_run": True,
                    "password": "stdin-json-secret",  # pragma: allowlist secret
                },
                0,
                "retrigger: OK",
                "stdin-json-secret",
            ),
            (
                "input-file-stdin-conflicts-with-secret-input",
                ["--input-file", "-", "--secret-input", "api_token"],
                "{}",
                False,
                None,
                None,
                1,
                "Cannot combine --input-file - with --secret-input",
                None,
            ),
            (
                "input-file-bad-json-no-leak",
                ["--input-file", "-"],
                "{bad-file-secret",
                False,
                None,
                None,
                1,
                "Invalid --input-file JSON",
                "bad-file-secret",
            ),
            (
                "input-file-non-object",
                ["--input-file", "-"],
                '["list-not-dict"]',
                False,
                None,
                None,
                1,
                "--input-file must contain a JSON object",
                None,
            ),
        ],
        ids=[
            "bool-inputs-and-string-inputs",
            "bool-input-invalid-value",
            "bool-input-missing-equals",
            "secret-input-piped-stdin",
            "secret-input-tty-prompt",
            "secret-input-rejects-key-value",
            "secret-input-invalid-name",
            "secret-input-eof-on-stdin",
            "input-file-merge-precedence",
            "input-file-stdin-dash",
            "input-file-stdin-conflicts-with-secret-input",
            "input-file-bad-json-no-leak",
            "input-file-non-object",
        ],
    )
    def test_results_run_action_typed_and_secret_inputs(
        self,
        mock_client,
        tmp_path,
        case,
        extra_args,
        stdin_text,
        is_tty,
        prompt_values,
        expected_inputs,
        expected_exit,
        expected_sub,
        forbidden_sub,
    ):
        del case
        mock_client.execute_job_action.return_value = {
            "ok": True,
            "action_id": "retrigger",
            "message": "Done",
            "links": [],
        }
        resolved_args = ["results", "run-action", "job-1", "retrigger"]
        for arg in extra_args:
            if arg == "{INPUT_FILE}":
                input_path = tmp_path / "inputs.json"
                input_path.write_text(
                    json.dumps(
                        {
                            "base": 42,
                            "override_me": "file",
                            "secret_key": "file-secret",  # pragma: allowlist secret
                        }
                    ),
                    encoding="utf-8",
                )
                resolved_args.append(str(input_path))
            else:
                resolved_args.append(arg)

        tty_patch = (
            patch(
                "rootcoz.cli.main.sys",
                SimpleNamespace(stdin=SimpleNamespace(isatty=lambda: True)),
            )
            if is_tty
            else nullcontext()
        )
        with (
            tty_patch,
            patch(
                "rootcoz.cli.main.typer.prompt",
                side_effect=prompt_values or [],
            ) as mock_prompt,
        ):
            res = _invoke(resolved_args, input=stdin_text)

        assert res.exit_code == expected_exit, res.output
        assert expected_sub in res.output
        if forbidden_sub:
            assert forbidden_sub not in res.output
        if expected_inputs is None:
            mock_client.execute_job_action.assert_not_called()
        else:
            mock_client.execute_job_action.assert_called_once_with(
                "job-1",
                "retrigger",
                inputs=expected_inputs,
                test_name="",
                child_job_name="",
                child_build_number=0,
            )
            if is_tty:
                mock_prompt.assert_called_once_with("api_token", hide_input=True)

    def test_admin_custom_actions_list_and_delete(self, mock_client):
        mock_client.admin_list_custom_actions.return_value = {
            "actions": [
                {
                    "id": "notify",
                    "label": "Notify",
                    "scope": "job",
                    "min_role": "reviewer",
                    "source": "db",
                    "has_secret": True,
                    "url": "https://hook.test/notify",
                }
            ]
        }
        listed = _invoke("admin custom-actions list")
        assert listed.exit_code == 0, listed.output
        assert "notify" in listed.output and "yes" in listed.output
        mock_client.admin_list_custom_actions.assert_called_once_with()

        mock_client.admin_delete_custom_action.return_value = {
            "ok": True,
            "deleted": "notify",
        }
        deleted = _invoke("admin custom-actions delete notify")
        assert (
            deleted.exit_code == 0
            and "Deleted custom action 'notify'" in deleted.output
        )
        mock_client.admin_delete_custom_action.assert_called_once_with("notify")

    @pytest.mark.parametrize(
        ("mode", "extra_args", "expected_secret", "expected_exit", "expected_sub"),
        [
            ("yaml", ["--secret", "s3cr3t"], "s3cr3t", 0, "has_secret=yes"),
            ("json_file", ["--clear-secret"], "", 0, "has_secret=no"),
            ("json_file_mismatched_id", [], None, 0, "Saved custom action 'hook1'"),
            ("inline_json", [], None, 0, "Saved custom action 'hook1'"),
            (
                "yaml",
                ["--secret", "a", "--clear-secret"],
                None,
                1,
                "Cannot combine --secret",
            ),
            ("both_sources", [], None, 1, "Cannot combine --file and --json-payload"),
            ("no_source", [], None, 1, "Provide either --file or --json-payload"),
        ],
        ids=[
            "yaml-with-secret",
            "json-file-clear-secret",
            "json-file-overrides-mismatched-id",
            "inline-json-preserve-secret",
            "conflict-secret-flags",
            "conflict-source-flags",
            "missing-source",
        ],
    )
    def test_admin_custom_actions_set(
        self,
        mock_client,
        tmp_path,
        mode,
        extra_args,
        expected_secret,
        expected_exit,
        expected_sub,
    ):
        action_def = {
            "label": "Hook One",
            "scope": "job",
            "url": "https://hook.test/one",
        }
        args = ["admin", "custom-actions", "set", "hook1"]
        if mode == "yaml":
            f = tmp_path / "action.yaml"
            f.write_text(
                "label: Hook One\nscope: job\nurl: https://hook.test/one\n",
                encoding="utf-8",
            )
            args.extend(["--file", str(f)])
        elif mode == "json_file":
            f = tmp_path / "action.json"
            f.write_text(json.dumps(action_def), encoding="utf-8")
            args.extend(["-f", str(f)])
        elif mode == "json_file_mismatched_id":
            f = tmp_path / "action_other_id.json"
            f.write_text(
                json.dumps({"id": "different-action-id", **action_def}),
                encoding="utf-8",
            )
            args.extend(["--file", str(f)])
        elif mode == "inline_json":
            args.extend(["--json-payload", json.dumps(action_def)])
        elif mode == "both_sources":
            f = tmp_path / "action.json"
            f.write_text(json.dumps(action_def), encoding="utf-8")
            args.extend(["--file", str(f), "--json-payload", json.dumps(action_def)])
        args.extend(extra_args)

        mock_client.admin_upsert_custom_action.return_value = {
            "id": "hook1",
            "scope": "job",
            "has_secret": bool(expected_secret),
        }
        res = _invoke(args)
        assert res.exit_code == expected_exit, res.output
        assert expected_sub in res.output
        if expected_exit != 0:
            mock_client.admin_upsert_custom_action.assert_not_called()
        else:
            called_id, called_payload = (
                mock_client.admin_upsert_custom_action.call_args.args
            )
            assert called_id == "hook1"
            assert called_payload["id"] == "hook1"
            assert called_payload["url"] == "https://hook.test/one"
            if expected_secret is None:
                assert "secret" not in called_payload
            else:
                assert called_payload["secret"] == expected_secret
            if expected_secret:
                assert expected_secret not in res.output
