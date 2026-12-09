"""Tests for rootcoz CLI commands using typer test runner."""

import json
import os
import re
import shlex
from collections.abc import Callable
from typing import ClassVar, Self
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


def _env_without_analyze_bindings() -> dict[str, str]:
    """Return the host allowlist, which contains no analyze env-var bindings.

    The analyze command binds its options to env vars (AI_PROVIDER, AI_MODEL,
    ...), all of them rootcoz variables. ``host_env()`` allowlists host
    variables only, so the analyze bindings cannot be inherited.
    """
    return host_env()


_TEST_SERVER = "http://test-server:8000"

# Fake credential constants used throughout tests.
_FAKE_JENKINS_PASSWORD = "cfg-jenkins-pw"  # pragma: allowlist secret
_FAKE_GITHUB_TOKEN = "ghp_cfg_token"
_FAKE_GITHUB_CLI_TOKEN = "ghp_tok"
_FAKE_GITHUB_CLI_OVERRIDE = "ghp_cli_override"  # pragma: allowlist secret
_FAKE_JIRA_CLI_TOKEN = "jira-tok"
_FAKE_GITHUB_TEST_TOKEN = "ghp_test"

#: The tracker-credential keys no CLI call may send: the account token saved in
#: Profile Settings is the server's to read.
_CREDENTIAL_KWARGS = ("github_token", "jira_token", "jira_email", "jira_sa_token")


@pytest.fixture
def mock_client():
    """Provide a mocked RootcozClient for all CLI tests.

    Sets ROOTCOZ_SERVER so the main_callback does not exit early,
    patches _get_client so no real HTTP calls are made,
    and stubs get_server_config to prevent local config.toml from
    injecting unexpected defaults.
    """
    with (
        patch.dict(
            os.environ,
            {
                "ROOTCOZ_SERVER": _TEST_SERVER,
            },
            clear=True,
        ),
        patch(
            "rootcoz.cli.main.get_server_config",
            return_value=ServerConfig(url=_TEST_SERVER),
        ),
        patch("rootcoz.cli.main._get_client") as mock_get,
    ):
        client = MagicMock()
        mock_get.return_value = client
        yield client


class TestRegisterCommand:
    def test_register_command(self, mock_client):
        mock_client.register.return_value = {
            "username": "testuser",
            "api_key": "rootcoz_abc123",  # pragma: allowlist secret
        }
        result = runner.invoke(app, ["register", "testuser"])
        assert result.exit_code == 0
        assert "rootcoz_abc123" in result.output
        assert "Save this API key" in result.output
        mock_client.register.assert_called_once_with(username="testuser")

    def test_register_command_missing_api_key(self, mock_client):
        mock_client.register.return_value = {
            "username": "testuser",
        }
        result = runner.invoke(app, ["register", "testuser"])
        assert result.exit_code == 1
        assert "failed" in result.output.lower() or "error" in result.output.lower()

    def test_register_command_json(self, mock_client):
        mock_client.register.return_value = {
            "username": "testuser",
            "api_key": "rootcoz_abc123",  # pragma: allowlist secret
        }
        result = runner.invoke(app, ["--json", "register", "testuser"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["username"] == "testuser"
        assert parsed["api_key"] == "rootcoz_abc123"  # pragma: allowlist secret

    def test_register_command_error(self, mock_client):
        mock_client.register.side_effect = RootCozError(
            status_code=400, detail="Username 'admin' is reserved"
        )
        result = runner.invoke(app, ["register", "admin"])
        assert result.exit_code == 1
        assert "400" in result.output or "reserved" in result.output


class TestRotateKeyCommand:
    def test_rotate_key_command(self, mock_client):
        mock_client.rotate_key.return_value = {
            "username": "testuser",
            "new_api_key": "rootcoz_newkey123",  # pragma: allowlist secret
        }
        result = runner.invoke(app, ["auth", "rotate-key"])
        assert result.exit_code == 0
        assert "rootcoz_newkey123" in result.output
        assert "Save this API key" in result.output
        mock_client.rotate_key.assert_called_once()

    def test_rotate_key_command_json(self, mock_client):
        mock_client.rotate_key.return_value = {
            "username": "testuser",
            "new_api_key": "rootcoz_newkey123",  # pragma: allowlist secret
        }
        result = runner.invoke(app, ["--json", "auth", "rotate-key"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["new_api_key"] == "rootcoz_newkey123"  # pragma: allowlist secret

    def test_rotate_key_missing_key_in_response(self, mock_client):
        mock_client.rotate_key.return_value = {
            "username": "testuser",
        }
        result = runner.invoke(app, ["auth", "rotate-key"])
        assert result.exit_code == 1


class TestHealthCommand:
    def test_health(self, mock_client):
        mock_client.health.return_value = {"status": "healthy"}
        result = runner.invoke(app, ["health"])
        assert result.exit_code == 0
        assert "healthy" in result.output

    def test_health_json(self, mock_client):
        mock_client.health.return_value = {"status": "healthy"}
        result = runner.invoke(app, ["--json", "health"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["status"] == "healthy"

    def test_version(self, mock_client):
        mock_client.version.return_value = {"version": "4.5.0"}
        result = runner.invoke(app, ["version"])
        assert result.exit_code == 0
        assert result.output.strip() == "RootCoz v4.5.0"

    def test_version_prints_build_label(self, mock_client):
        """#520: the CLI names the same build the sidebar footer shows."""
        mock_client.version.return_value = {
            "version": "4.5.0",
            "build": {
                "commit": "d6a1f3c",
                "ref": "latest",
                "label": "latest@d6a1f3c",
            },
        }
        result = runner.invoke(app, ["version"])
        assert result.exit_code == 0
        # The whole footer line, not just the suffix: #520 asks for the same line.
        assert result.output.strip() == "RootCoz v4.5.0 · latest@d6a1f3c"

    def test_version_json(self, mock_client):
        mock_client.version.return_value = {"version": "4.5.0"}
        result = runner.invoke(app, ["--json", "version"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["version"] == "4.5.0"


class TestResultsCommands:
    def test_results_list(self, mock_client):
        mock_client.list_results.return_value = [
            {
                "job_id": "abc-123",
                "status": "completed",
                "jenkins_url": "https://jenkins.example.com/job/test/1/",
                "created_at": "2026-03-18",
            },
        ]
        result = runner.invoke(app, ["results", "list"])
        assert result.exit_code == 0
        assert "abc-123" in result.output

    def test_results_list_analysis_state(self, mock_client):
        mock_client.list_results.return_value = []
        result = runner.invoke(
            app, ["results", "list", "--analysis-state", "submitted"]
        )
        assert result.exit_code == 0
        mock_client.list_results.assert_called_with(
            limit=50, analysis_state="submitted"
        )

    def test_results_show(self, mock_client):
        mock_client.get_result.return_value = {
            "job_id": "abc-123",
            "status": "completed",
            "result": {"summary": "1 failure analyzed"},
        }
        result = runner.invoke(app, ["results", "show", "abc-123"])
        assert result.exit_code == 0
        assert "abc-123" in result.output
        mock_client.get_result.assert_called_with("abc-123", fields=None)

    def test_results_show_graft_estimate_default_and_json(self, mock_client):
        mock_client.get_result.return_value = {
            "job_id": "abc-123",
            "status": "completed",
            "graft_estimated_tokens_saved": 42,
            "result": {"summary": "done"},
        }
        result = runner.invoke(app, ["results", "show", "abc-123"])
        assert result.exit_code == 0
        assert "graft estimated tokens saved" in result.output.lower()
        assert "42" in result.output
        result = runner.invoke(app, ["--json", "results", "show", "abc-123"])
        assert json.loads(result.output)["graft_estimated_tokens_saved"] == 42

    def test_results_show_with_fields(self, mock_client):
        mock_client.get_result.return_value = {
            "status": "completed",
            "result": {"summary": "x"},
        }
        result = runner.invoke(
            app, ["results", "show", "abc-123", "--fields", "status,result.summary"]
        )
        assert result.exit_code == 0
        mock_client.get_result.assert_called_with(
            "abc-123", fields="status,result.summary"
        )
        assert "completed" in result.output

    def test_results_show_reanalyzed_forward_link(self, mock_client):
        mock_client.get_result.return_value = {
            "job_id": "abc-123",
            "status": "completed",
            "reanalyzed_to_job_ids": ["new-1", "new-2"],
            "result": {"summary": "done"},
        }
        result = runner.invoke(app, ["results", "show", "abc-123"])
        assert result.exit_code == 0
        assert "Re-analyzed into: new-1, new-2" in result.output

    def test_results_fields(self, mock_client):
        mock_client.list_result_fields.return_value = {
            "fields": ["job_id", "status", "result.summary"]
        }
        result = runner.invoke(app, ["results", "fields"])
        assert result.exit_code == 0
        assert "job_id" in result.output
        assert "result.summary" in result.output
        mock_client.list_result_fields.assert_called_once()

    def test_results_incomplete(self, mock_client):
        mock_client.list_incomplete_analyses.return_value = [
            {
                "job_id": "abc-123",
                "job_name": "example",
                "build_number": 7,
                "incomplete_count": 2,
                "test_names": ["t1", "t2"],
            }
        ]
        result = runner.invoke(app, ["results", "incomplete", "--limit", "10"])
        assert result.exit_code == 0
        assert "abc-123" in result.output
        assert "example" in result.output
        assert "2" in result.output
        mock_client.list_incomplete_analyses.assert_called_once_with(limit=10)

    def test_results_incomplete_scan_ceiling_does_not_advise_raising_limit(
        self, mock_client
    ):
        """The ceiling, not ``limit``, stopped the scan: raising it cannot help."""
        mock_client.list_incomplete_analyses.return_value = {
            "jobs": [],
            "truncated": True,
            "truncated_by": "scan_ceiling",
            "scanned": 5000,
        }
        result = runner.invoke(app, ["results", "incomplete", "--limit", "500"])
        assert result.exit_code == 0
        assert "5000" in result.output
        assert "ceiling" in result.output
        assert "--limit" not in result.output

    def test_results_incomplete_limit_truncation_advises_raising_limit(
        self, mock_client
    ):
        mock_client.list_incomplete_analyses.return_value = {
            "jobs": [],
            "truncated": True,
            "truncated_by": "limit",
            "scanned": 42,
        }
        result = runner.invoke(app, ["results", "incomplete", "--limit", "10"])
        assert result.exit_code == 0
        assert "42" in result.output
        assert "raise --limit" in result.output

    def test_results_incomplete_above_the_cap_does_not_advise_raising_limit(
        self, mock_client
    ):
        """The server clamps the limit, so a bigger value cannot return more."""
        mock_client.list_incomplete_analyses.return_value = {
            "jobs": [],
            "truncated": True,
            "truncated_by": "limit",
            "scanned": 500,
        }
        result = runner.invoke(app, ["results", "incomplete", "--limit", "5000"])
        assert result.exit_code == 0
        assert "raise --limit" not in result.output
        assert "cap of 500" in result.output

    def test_results_incomplete_json_includes_test_names(self, mock_client):
        mock_client.list_incomplete_analyses.return_value = [
            {
                "job_id": "abc-123",
                "job_name": "example",
                "build_number": 7,
                "incomplete_count": 2,
                "test_names": ["t1", "t2"],
            }
        ]
        result = runner.invoke(app, ["--json", "results", "incomplete"])
        assert result.exit_code == 0
        rows = json.loads(result.output)
        assert rows[0]["job_id"] == "abc-123"
        assert rows[0]["incomplete_count"] == 2
        assert rows[0]["test_names"] == ["t1", "t2"]
        mock_client.list_incomplete_analyses.assert_called_once_with(limit=100)

    def test_results_delete(self, mock_client):
        mock_client.delete_job.return_value = {"status": "deleted", "job_id": "abc-123"}
        result = runner.invoke(app, ["results", "delete", "abc-123"])
        assert result.exit_code == 0
        assert "deleted" in result.output.lower()

    def test_results_delete_bulk(self, mock_client):
        mock_client.delete_jobs_bulk.return_value = {
            "deleted": ["abc", "def"],
            "failed": [],
            "total": 2,
        }
        result = runner.invoke(app, ["results", "delete", "abc", "def"])
        assert result.exit_code == 0
        assert "Deleted 2 of 2 jobs" in result.output
        mock_client.delete_jobs_bulk.assert_called_once_with(["abc", "def"])

    def test_results_delete_bulk_with_failures(self, mock_client):
        mock_client.delete_jobs_bulk.return_value = {
            "deleted": ["abc"],
            "failed": [{"job_id": "def", "reason": "not found"}],
            "total": 2,
        }
        result = runner.invoke(app, ["results", "delete", "abc", "def"])
        assert result.exit_code == 0
        assert "Deleted 1 of 2 jobs" in result.output
        assert "Failed: def" in result.output

    def test_results_delete_all(self, mock_client):
        mock_client.dashboard.return_value = [
            {"job_id": "a"},
            {"job_id": "b"},
            {"job_id": "c"},
        ]
        mock_client.delete_jobs_bulk.return_value = {
            "deleted": ["a", "b", "c"],
            "failed": [],
            "total": 3,
        }
        result = runner.invoke(app, ["results", "delete", "--all", "--confirm"])
        assert result.exit_code == 0
        assert "Deleted 3 of 3 jobs" in result.output

    def test_results_delete_all_empty(self, mock_client):
        mock_client.dashboard.return_value = []
        result = runner.invoke(app, ["results", "delete", "--all", "--confirm"])
        assert result.exit_code == 0
        assert "No jobs to delete" in result.output

    def test_results_tests(self, mock_client):
        mock_client.get_test_entries.return_value = {
            "entries": [
                {"test_name": "test_a", "duration": 0.1, "status": "passed"},
                {"test_name": "test_b", "duration": 0.5, "status": "failed"},
            ],
            "total": 2,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }
        result = runner.invoke(app, ["results", "tests", "abc-123"])
        assert result.exit_code == 0
        assert "Test entries" in result.output
        assert "test_a" in result.output
        mock_client.get_test_entries.assert_called_once_with(
            "abc-123",
            status=None,
            child_job_name=None,
            child_build_number=None,
            offset=0,
            limit=50,
        )

    def test_results_tests_with_status_filter(self, mock_client):
        mock_client.get_test_entries.return_value = {
            "entries": [
                {"test_name": "test_a", "duration": 0.1, "status": "passed"},
            ],
            "total": 1,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }
        result = runner.invoke(
            app, ["results", "tests", "abc-123", "--status", "passed"]
        )
        assert result.exit_code == 0
        assert "test_a" in result.output
        mock_client.get_test_entries.assert_called_once_with(
            "abc-123",
            status=["passed"],
            child_job_name=None,
            child_build_number=None,
            offset=0,
            limit=50,
        )

    def test_results_tests_json_output(self, mock_client):
        sample = {
            "entries": [{"test_name": "t", "duration": 0.0, "status": "passed"}],
            "total": 1,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }
        mock_client.get_test_entries.return_value = sample
        result = runner.invoke(app, ["results", "tests", "abc-123", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["total"] == 1
        mock_client.get_test_entries.assert_called_once_with(
            "abc-123",
            status=None,
            child_job_name=None,
            child_build_number=None,
            offset=0,
            limit=50,
        )

    def test_results_tests_empty(self, mock_client):
        mock_client.get_test_entries.return_value = {
            "entries": [],
            "total": 0,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }
        result = runner.invoke(app, ["results", "tests", "abc-123"])
        assert result.exit_code == 0
        assert "No test entries" in result.output
        mock_client.get_test_entries.assert_called_once_with(
            "abc-123",
            status=None,
            child_job_name=None,
            child_build_number=None,
            offset=0,
            limit=50,
        )


class TestResultsFullCommand:
    def test_results_full(self, mock_client):
        mock_client.get_full_result.return_value = {
            "job": {
                "job_id": "abc-123",
                "job_name": "pipe",
                "build_number": 42,
                "status": "completed",
                "analysis_state": "analyzed",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "counts": {"passed": 10, "skipped": 1, "failed": 2},
            "failures": [
                {
                    "test_name": "test_a",
                    "classification": "CODE ISSUE",
                    "pattern": "NEW",
                    "error": "boom",
                    "error_signature": "sig",
                    "child_job_name": "",
                    "child_build_number": 0,
                    "reviewed": True,
                    "reviewed_by": "alice",
                }
            ],
            "summary": {
                "total_failures": 1,
                "reviewed_count": 1,
                "classifications": {"CODE ISSUE": 1},
            },
            "tests": {
                "entries": [{"test_name": "t1", "duration": 0.1, "status": "passed"}],
                "total": 1,
                "offset": 0,
                "limit": 50,
                "has_more": False,
            },
            "comments": [{"username": "carol", "test_name": "test_a", "comment": "hi"}],
            "tracked_in": {},
        }
        result = runner.invoke(app, ["results", "full", "abc-123"])
        assert result.exit_code == 0
        assert "pipe #42" in result.output
        assert "10 passed" in result.output
        assert "test_a" in result.output
        assert "carol" in result.output
        mock_client.get_full_result.assert_called_once_with(
            "abc-123",
            status=None,
            child_job_name=None,
            child_build_number=None,
            offset=0,
            limit=50,
        )

    def test_results_full_with_filters(self, mock_client):
        mock_client.get_full_result.return_value = {
            "job": {
                "job_id": "abc-123",
                "job_name": "pipe",
                "build_number": 42,
                "status": "completed",
                "analysis_state": "analyzed",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "counts": {"passed": 10, "skipped": 1, "failed": 2},
            "failures": [
                {
                    "test_name": "test_a",
                    "classification": "CODE ISSUE",
                    "pattern": "NEW",
                    "error": "boom",
                    "error_signature": "sig",
                    "child_job_name": "",
                    "child_build_number": 0,
                    "reviewed": True,
                    "reviewed_by": "alice",
                }
            ],
            "summary": {
                "total_failures": 1,
                "reviewed_count": 1,
                "classifications": {"CODE ISSUE": 1},
            },
            "tests": {
                "entries": [{"test_name": "t1", "duration": 0.1, "status": "passed"}],
                "total": 1,
                "offset": 0,
                "limit": 50,
                "has_more": False,
            },
            "comments": [{"username": "carol", "test_name": "test_a", "comment": "hi"}],
            "tracked_in": {},
        }
        result = runner.invoke(
            app,
            [
                "results",
                "full",
                "abc-123",
                "--status",
                "failed",
                "--child-job",
                "runner",
                "--child-build",
                "7",
                "--offset",
                "10",
                "--limit",
                "25",
            ],
        )
        assert result.exit_code == 0
        mock_client.get_full_result.assert_called_once_with(
            "abc-123",
            status=["failed"],
            child_job_name="runner",
            child_build_number=7,
            offset=10,
            limit=25,
        )

    def test_results_full_json_output(self, mock_client):
        mock_client.get_full_result.return_value = {
            "job": {
                "job_id": "abc-123",
                "job_name": "pipe",
                "build_number": 42,
                "status": "completed",
                "analysis_state": "analyzed",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "counts": {"passed": 10, "skipped": 1, "failed": 2},
            "failures": [
                {
                    "test_name": "test_a",
                    "classification": "CODE ISSUE",
                    "pattern": "NEW",
                    "error": "boom",
                    "error_signature": "sig",
                    "child_job_name": "",
                    "child_build_number": 0,
                    "reviewed": True,
                    "reviewed_by": "alice",
                }
            ],
            "summary": {
                "total_failures": 1,
                "reviewed_count": 1,
                "classifications": {"CODE ISSUE": 1},
            },
            "tests": {
                "entries": [{"test_name": "t1", "duration": 0.1, "status": "passed"}],
                "total": 1,
                "offset": 0,
                "limit": 50,
                "has_more": False,
            },
            "comments": [{"username": "carol", "test_name": "test_a", "comment": "hi"}],
            "tracked_in": {},
        }
        result = runner.invoke(app, ["results", "full", "abc-123", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["job"]["job_id"] == "abc-123"
        assert parsed["summary"]["total_failures"] == 1

    def test_results_full_renders_tracked_in(self, mock_client):
        sample = {
            "job": {
                "job_id": "abc-123",
                "job_name": "p",
                "build_number": 1,
                "status": "completed",
                "analysis_state": "analyzed",
                "created_at": "",
            },
            "counts": {"passed": 0, "skipped": 0, "failed": 1},
            "failures": [],
            "summary": {
                "total_failures": 0,
                "reviewed_count": 0,
                "classifications": {},
            },
            "tests": {
                "entries": [],
                "total": 0,
                "offset": 0,
                "limit": 50,
                "has_more": False,
            },
            "comments": [],
            "tracked_in": {
                "test_a": [
                    {
                        "tracked_in_url": "https://github.com/o/r/issues/9",
                        "tracked_in_type": "github",
                        "tracked_in_by": "alice",
                    }
                ]
            },
        }
        mock_client.get_full_result.return_value = sample
        result = runner.invoke(app, ["results", "full", "abc-123"])
        assert result.exit_code == 0
        assert "Tracked In:" in result.output
        assert "test_a: https://github.com/o/r/issues/9" in result.output
        assert "(github)" in result.output
        assert "by alice" in result.output

    def test_results_full_has_more_hint(self, mock_client):
        sample = {
            "job": {
                "job_id": "abc-123",
                "job_name": "pipe",
                "build_number": 42,
                "status": "completed",
                "analysis_state": "analyzed",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "counts": {"passed": 10, "skipped": 1, "failed": 2},
            "failures": [
                {
                    "test_name": "test_a",
                    "classification": "CODE ISSUE",
                    "pattern": "NEW",
                    "error": "boom",
                    "error_signature": "sig",
                    "child_job_name": "",
                    "child_build_number": 0,
                    "reviewed": True,
                    "reviewed_by": "alice",
                }
            ],
            "summary": {
                "total_failures": 1,
                "reviewed_count": 1,
                "classifications": {"CODE ISSUE": 1},
            },
            "tests": {
                "entries": [{"test_name": "t1", "duration": 0.1, "status": "passed"}],
                "total": 1,
                "offset": 0,
                "limit": 50,
                "has_more": False,
            },
            "comments": [{"username": "carol", "test_name": "test_a", "comment": "hi"}],
            "tracked_in": {},
        }
        sample["tests"] = {
            "entries": [{"test_name": "t1", "duration": 0.1, "status": "passed"}],
            "total": 3,
            "offset": 0,
            "limit": 1,
            "has_more": True,
        }
        mock_client.get_full_result.return_value = sample
        result = runner.invoke(app, ["results", "full", "abc-123", "--limit", "1"])
        assert result.exit_code == 0
        assert "--offset 1" in result.output

    @staticmethod
    def _batch_job(job_id: str) -> dict:
        """One batch item: the single-job payload minus the tests section."""
        return {
            "job": {
                "job_id": job_id,
                "job_name": "pipe",
                "build_number": 42,
                "status": "completed",
                "analysis_state": "analyzed",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "counts": {"passed": 10, "skipped": 1, "failed": 2},
            "failures": [
                {
                    "test_name": "test_a",
                    "classification": "CODE ISSUE",
                    "pattern": "NEW",
                    "error": "boom",
                    "error_signature": "sig",
                    "child_job_name": "",
                    "child_build_number": 0,
                    "reviewed": False,
                    "reviewed_by": "",
                }
            ],
            "summary": {
                "total_failures": 1,
                "reviewed_count": 0,
                "classifications": {"CODE ISSUE": 1},
            },
            "comments": [],
            "tracked_in": {},
        }

    def test_results_full_multiple_ids_uses_batch(self, mock_client):
        mock_client.get_full_results.return_value = {
            "jobs": [self._batch_job("a"), self._batch_job("b")],
            "missing": [],
            "forbidden": [],
        }
        result = runner.invoke(app, ["results", "full", "a", "b"])
        assert result.exit_code == 0
        mock_client.get_full_results.assert_called_once_with(["a", "b"])
        mock_client.get_full_result.assert_not_called()
        assert "Job a " in result.output
        assert "Job b " in result.output

    def test_results_full_job_ids_option(self, mock_client):
        mock_client.get_full_results.return_value = {
            "jobs": [],
            "missing": ["a", "b"],
            "forbidden": [],
        }
        result = runner.invoke(
            app, ["results", "full", "--job-ids", "a", "--job-ids", "b"]
        )
        assert result.exit_code == 0
        mock_client.get_full_results.assert_called_once_with(["a", "b"])

    def test_results_full_job_ids_comma_form(self, mock_client):
        mock_client.get_full_results.return_value = {
            "jobs": [],
            "missing": ["a", "b"],
            "forbidden": [],
        }
        result = runner.invoke(app, ["results", "full", "--job-ids", "a,b"])
        assert result.exit_code == 0
        mock_client.get_full_results.assert_called_once_with(["a", "b"])

    def test_results_full_positional_comma_is_not_split(self, mock_client):
        mock_client.get_full_result.return_value = self._batch_job("a,b")
        mock_client.get_full_result.return_value["tests"] = {
            "entries": [],
            "total": 0,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }
        result = runner.invoke(app, ["results", "full", "a,b"])
        assert result.exit_code == 0
        mock_client.get_full_result.assert_called_once_with(
            "a,b",
            status=None,
            child_job_name=None,
            child_build_number=None,
            offset=0,
            limit=50,
        )
        mock_client.get_full_results.assert_not_called()

    def test_results_full_positionals_and_option_dedupe_in_order(self, mock_client):
        mock_client.get_full_results.return_value = {
            "jobs": [],
            "missing": ["a", "b", "c"],
            "forbidden": [],
        }
        result = runner.invoke(app, ["results", "full", "a", "b", "--job-ids", "b,c"])
        assert result.exit_code == 0
        mock_client.get_full_results.assert_called_once_with(["a", "b", "c"])

    def test_results_full_multiple_ids_rejects_tests_flags(self, mock_client):
        result = runner.invoke(app, ["results", "full", "a", "b", "--limit", "1"])
        assert result.exit_code == 1
        assert "--limit" in result.output
        mock_client.get_full_results.assert_not_called()

    @pytest.mark.parametrize(
        "flag",
        [
            ["--status", "passed"],
            ["--child-job", "child"],
            ["--child-build", "0"],
            ["--offset", "0"],
            ["--limit", "50"],
        ],
        ids=lambda flag: flag[0],
    )
    def test_results_full_multiple_ids_rejects_explicit_default_filters(
        self, mock_client, flag
    ):
        """A flag equal to its default is still intent and must not be ignored."""
        result = runner.invoke(app, ["results", "full", "a", "b", *flag])
        assert result.exit_code == 1
        assert flag[0] in result.output
        mock_client.get_full_results.assert_not_called()

    def test_results_full_multiple_ids_json_envelope(self, mock_client):
        mock_client.get_full_results.return_value = {
            "jobs": [self._batch_job("a"), self._batch_job("b")],
            "missing": ["c"],
            "forbidden": [],
        }
        result = runner.invoke(app, ["results", "full", "a", "b", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert set(parsed) == {"jobs", "missing", "forbidden"}
        assert [item["job"]["job_id"] for item in parsed["jobs"]] == ["a", "b"]

    def test_results_full_with_no_ids_errors(self, mock_client):
        result = runner.invoke(app, ["results", "full"])
        assert result.exit_code == 1
        assert "job id" in result.output.lower()
        mock_client.get_full_result.assert_not_called()
        mock_client.get_full_results.assert_not_called()

    def test_results_full_batch_renders_each_job_like_the_single_id_path(
        self, mock_client
    ):
        mock_client.get_full_results.return_value = {
            "jobs": [self._batch_job("a"), self._batch_job("b")],
            "missing": ["gone-1"],
            "forbidden": [],
        }
        result = runner.invoke(app, ["results", "full", "a", "b"])
        assert result.exit_code == 0
        assert result.output.count("10 passed") == 2
        assert result.output.count("Classifications: CODE ISSUE: 1") == 2
        assert "Tests (" not in result.output
        assert "Missing ids: gone-1" in result.output


class TestReviewStatusCommand:
    def test_review_status(self, mock_client):
        mock_client.get_review_status.return_value = {
            "total_failures": 5,
            "reviewed_count": 3,
            "comment_count": 2,
        }
        result = runner.invoke(app, ["results", "review-status", "job-1"])
        assert result.exit_code == 0
        mock_client.get_review_status.assert_called_once_with("job-1")

    def test_review_status_json(self, mock_client):
        mock_client.get_review_status.return_value = {
            "total_failures": 5,
            "reviewed_count": 3,
            "comment_count": 2,
        }
        result = runner.invoke(app, ["--json", "results", "review-status", "job-1"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["total_failures"] == 5


class TestSetReviewedCommand:
    def test_set_reviewed(self, mock_client):
        mock_client.set_reviewed.return_value = {
            "status": "ok",
            "reviewed_by": "alice",
        }
        result = runner.invoke(
            app,
            [
                "results",
                "set-reviewed",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--reviewed",
            ],
        )
        assert result.exit_code == 0
        assert "reviewed" in result.output.lower()
        mock_client.set_reviewed.assert_called_once_with(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            reviewed=True,
            child_job_name="",
            child_build_number=0,
        )

    def test_set_not_reviewed(self, mock_client):
        mock_client.set_reviewed.return_value = {
            "status": "ok",
            "reviewed_by": "alice",
        }
        result = runner.invoke(
            app,
            [
                "results",
                "set-reviewed",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--not-reviewed",
            ],
        )
        assert result.exit_code == 0
        assert "not reviewed" in result.output.lower()
        kwargs = mock_client.set_reviewed.call_args[1]
        assert kwargs["reviewed"] is False

    def test_set_reviewed_json(self, mock_client):
        mock_client.set_reviewed.return_value = {
            "status": "ok",
            "reviewed_by": "alice",
        }
        result = runner.invoke(
            app,
            [
                "--json",
                "results",
                "set-reviewed",
                "job-1",
                "--test",
                "test_foo",
                "--reviewed",
            ],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["status"] == "ok"

    def test_set_reviewed_with_child(self, mock_client):
        mock_client.set_reviewed.return_value = {
            "status": "ok",
            "reviewed_by": "bob",
        }
        result = runner.invoke(
            app,
            [
                "results",
                "set-reviewed",
                "job-1",
                "--test",
                "test_foo",
                "--reviewed",
                "--child-job",
                "child-runner",
                "--child-build",
                "5",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.set_reviewed.call_args[1]
        assert kwargs["child_job_name"] == "child-runner"
        assert kwargs["child_build_number"] == 5


class TestReviewAttributionCommand:
    """``reviewed_at`` in the human output (#566)."""

    def test_set_reviewed_shows_the_first_review_timestamp(self, mock_client):
        mock_client.set_reviewed.return_value = {
            "status": "ok",
            "reviewed_by": "alice",
            "reviewed_at": "2026-01-02T03:04:05.000006Z",
        }
        result = runner.invoke(
            app,
            ["results", "set-reviewed", "job-1", "--test", "test_a", "--reviewed"],
        )
        assert result.exit_code == 0
        assert (
            "Marked as reviewed (alice, first reviewed 2026-01-02T03:04:05.000006Z)"
            in result.output
        )

    def test_set_unreviewed_omits_the_timestamp(self, mock_client):
        mock_client.set_reviewed.return_value = {
            "status": "ok",
            "reviewed_by": "",
            "reviewed_at": None,
        }
        result = runner.invoke(
            app,
            ["results", "set-reviewed", "job-1", "--test", "test_a", "--not-reviewed"],
        )
        assert result.exit_code == 0
        assert "not reviewed" in result.output
        assert " on " not in result.output

    def test_results_full_shows_the_first_review_timestamp(self, mock_client):
        job = {
            "job": {
                "job_id": "a",
                "job_name": "pipe",
                "build_number": 1,
                "status": "completed",
                "analysis_state": "analyzed",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "counts": {"passed": 1, "skipped": 0, "failed": 1},
            "failures": [
                {
                    "test_name": "test_a",
                    "classification": "CODE ISSUE",
                    "pattern": "NEW",
                    "error": "boom",
                    "error_signature": "sig",
                    "child_job_name": "",
                    "child_build_number": 0,
                    "reviewed": True,
                    "reviewed_by": "alice",
                    "reviewed_at": "2026-01-02T03:04:05.000006Z",
                }
            ],
            "summary": {
                "total_failures": 1,
                "reviewed_count": 1,
                "classifications": {"CODE ISSUE": 1},
            },
            "comments": [],
            "tracked_in": {},
        }
        mock_client.get_full_result.return_value = job
        result = runner.invoke(app, ["results", "full", "a"])
        assert result.exit_code == 0
        assert "by alice, first reviewed 2026-01-02T03:04:05.000006Z" in result.output

        mock_client.get_full_results.return_value = {
            "jobs": [job, dict(job, job=dict(job["job"], job_id="b"))],
            "missing": [],
            "forbidden": [],
        }
        batch = runner.invoke(app, ["results", "full", "a", "b"])
        assert batch.exit_code == 0
        assert (
            batch.output.count("by alice, first reviewed 2026-01-02T03:04:05.000006Z")
            == 2
        )

    def test_results_show_fields_passes_reviewed_at_through(self, mock_client):
        mock_client.get_result.return_value = {
            "job_id": "job-1",
            "result": {
                "failures": [
                    {
                        "test_name": "test_a",
                        "reviewed": True,
                        "reviewed_by": "alice",
                        "reviewed_at": "2026-01-02T03:04:05.000006Z",
                    }
                ]
            },
        }
        result = runner.invoke(
            app,
            [
                "results",
                "show",
                "job-1",
                "--fields",
                "result.failures.test_name,result.failures.reviewed_at",
            ],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert (
            parsed["result"]["failures"][0]["reviewed_at"]
            == "2026-01-02T03:04:05.000006Z"
        )
        mock_client.get_result.assert_called_once_with(
            "job-1",
            fields="result.failures.test_name,result.failures.reviewed_at",
        )


class TestEnrichCommentsCommand:
    # Real shape: GET /results/{job_id}/enrich-comments ->
    # {"enrichments": {comment_id: [badges]}, "failed": bool}
    _PAYLOAD: ClassVar[dict] = {
        "enrichments": {
            "comment-1": [{"kind": "pr", "state": "merged"}],
            "comment-2": [{"kind": "ticket", "status": "Done"}],
            "comment-3": [
                {"kind": "pr", "state": "open"},
                {"kind": "ticket", "status": "In Progress"},
            ],
        },
        "failed": False,
    }

    def test_enrich_comments(self, mock_client):
        mock_client.enrich_comments.return_value = self._PAYLOAD
        result = runner.invoke(app, ["results", "enrich-comments", "job-1"])
        assert result.exit_code == 0
        assert result.output.split("\n")[:2] == [
            "Enriched 3 comment(s).",
            "Status badges: 4.",
        ]
        assert "Some lookups failed" not in result.output
        mock_client.enrich_comments.assert_called_once_with("job-1")

    def test_enrich_comments_empty(self, mock_client):
        mock_client.enrich_comments.return_value = {"enrichments": {}, "failed": False}
        result = runner.invoke(app, ["results", "enrich-comments", "job-1"])
        assert result.exit_code == 0
        assert result.output.split("\n")[:2] == [
            "Enriched 0 comment(s).",
            "Status badges: 0.",
        ]

    def test_enrich_comments_failed_lookup(self, mock_client):
        mock_client.enrich_comments.return_value = {"enrichments": {}, "failed": True}
        result = runner.invoke(app, ["results", "enrich-comments", "job-1"])
        assert result.exit_code == 0
        assert result.output.split("\n")[:3] == [
            "Enriched 0 comment(s).",
            "Status badges: 0.",
            "Some lookups failed; these counts may be incomplete.",
        ]

    def test_enrich_comments_missing_failed_field(self, mock_client):
        """An older server sends no `failed`: no warning is invented."""
        mock_client.enrich_comments.return_value = {
            "enrichments": {"comment-1": [{"kind": "pr", "state": "merged"}]}
        }
        result = runner.invoke(app, ["results", "enrich-comments", "job-1"])
        assert result.exit_code == 0
        assert result.output.split("\n")[:2] == [
            "Enriched 1 comment(s).",
            "Status badges: 1.",
        ]
        assert "Some lookups failed" not in result.output

    def test_enrich_comments_json(self, mock_client):
        mock_client.enrich_comments.return_value = self._PAYLOAD
        result = runner.invoke(app, ["--json", "results", "enrich-comments", "job-1"])
        assert result.exit_code == 0
        assert json.loads(result.output) == self._PAYLOAD


class TestDashboardSubmittersCommand:
    def test_results_submitters(self, mock_client):
        mock_client.dashboard_submitters.return_value = ["Yuli", "myakove"]
        result = runner.invoke(app, ["results", "submitters"])
        assert result.exit_code == 0
        assert result.output.split("\n")[:2] == ["Yuli", "myakove"]
        mock_client.dashboard_submitters.assert_called_once_with()

    def test_results_submitters_json(self, mock_client):
        mock_client.dashboard_submitters.return_value = ["Yuli"]
        result = runner.invoke(app, ["results", "submitters", "--json"])
        assert result.exit_code == 0
        assert json.loads(result.output) == ["Yuli"]

    def test_dashboard_submitted_by_alone_uses_filtered_endpoint(self, mock_client):
        """--submitted-by alone must flip use_filtered, not hit /api/dashboard."""

        def handler(request):
            assert request.url.path == "/api/dashboard/filtered"
            assert request.url.params.get_list("submitted_by") == ["Yuli"]
            return httpx.Response(200, json={"jobs": [], "total": 0})

        real_client = make_test_client(handler)
        with patch("rootcoz.cli.main._get_client", return_value=real_client):
            result = runner.invoke(
                app, ["results", "dashboard", "--submitted-by", "Yuli"]
            )
        assert result.exit_code == 0
        mock_client.dashboard.assert_not_called()

    def test_dashboard_submitted_by_repeatable(self, mock_client):
        def handler(request):
            assert request.url.params.get_list("submitted_by") == ["Yuli", "mya"]
            return httpx.Response(200, json={"jobs": [], "total": 0})

        real_client = make_test_client(handler)
        with patch("rootcoz.cli.main._get_client", return_value=real_client):
            result = runner.invoke(
                app,
                [
                    "results",
                    "dashboard",
                    "--submitted-by",
                    "Yuli",
                    "--submitted-by",
                    "mya",
                ],
            )
        assert result.exit_code == 0

    def test_dashboard_submitted_by_with_label_uses_filtered(self, mock_client):
        mock_client.dashboard_filtered.return_value = {"jobs": [], "total": 0}
        result = runner.invoke(
            app,
            [
                "results",
                "dashboard",
                "--submitted-by",
                "Yuli",
                "--label",
                "nightly",
            ],
        )
        assert result.exit_code == 0
        mock_client.dashboard.assert_not_called()
        mock_client.dashboard_filtered.assert_called_once_with(
            labels=["nightly"],
            exclude_labels=None,
            search="",
            review_status="all",
            analysis_state="",
            test_result="all",
            submitted_by=["Yuli"],
            test_name="",
            test_name_mode="contains",
            limit=500,
        )


class TestDashboardCommand:
    def test_dashboard_default(self, mock_client):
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
        result = runner.invoke(app, ["results", "dashboard"])
        assert result.exit_code == 0
        assert "test-job" in result.output

    def test_dashboard_json(self, mock_client):
        mock_client.dashboard.return_value = []
        result = runner.invoke(app, ["results", "dashboard", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed == []
        mock_client.dashboard.assert_called_once()

    def test_dashboard_called_without_args(self, mock_client):
        mock_client.dashboard.return_value = []
        result = runner.invoke(app, ["results", "dashboard"])
        assert result.exit_code == 0
        mock_client.dashboard.assert_called_once_with(limit=500)

    def test_dashboard_test_name_uses_filtered(self, mock_client):
        """--test-name flips the filtered endpoint and reaches it (#546)."""
        mock_client.dashboard_filtered.return_value = {"jobs": [], "total": 0}
        result = runner.invoke(
            app,
            [
                "results",
                "dashboard",
                "--test-name",
                "login",
                "--test-name-mode",
                "exact",
            ],
        )
        assert result.exit_code == 0, result.output
        kwargs = mock_client.dashboard_filtered.call_args.kwargs
        assert kwargs["test_name"] == "login"
        assert kwargs["test_name_mode"] == "exact"

    def test_dashboard_test_name_mode_alone_keeps_unfiltered(self, mock_client):
        """A mode with no name is not a filter and must not flip the gate."""
        mock_client.dashboard.return_value = {"jobs": [], "total": 0}
        result = runner.invoke(
            app, ["results", "dashboard", "--test-name-mode", "exact"]
        )
        assert result.exit_code == 0, result.output
        mock_client.dashboard_filtered.assert_not_called()
        mock_client.dashboard.assert_called_once()

    def test_results_test_names(self, mock_client):
        """results test-names prints name + count rows."""
        mock_client.failed_test_names.return_value = [
            {"test_name": "tests.login.test_one", "failure_count": 3}
        ]
        result = runner.invoke(app, ["results", "test-names", "--query", "login"])
        assert result.exit_code == 0, result.output
        assert "tests.login.test_one" in result.output
        assert "3" in result.output
        mock_client.failed_test_names.assert_called_once_with(q="login", limit=20)

    def test_dashboard_exclude_tag(self, mock_client):
        mock_client.dashboard_filtered.return_value = {
            "jobs": [
                {
                    "job_id": "kept-1",
                    "job_name": "pr-check-job",
                    "status": "completed",
                    "failure_count": 2,
                    "reviewed_count": 1,
                    "comment_count": 0,
                    "created_at": "2024-01-15T10:00:00",
                }
            ],
            "total": 1,
        }
        result = runner.invoke(
            app, ["results", "dashboard", "--exclude-tag", "nightly"]
        )
        assert result.exit_code == 0
        mock_client.dashboard_filtered.assert_called_once_with(
            labels=None,
            exclude_labels=["nightly"],
            search="",
            review_status="all",
            analysis_state="",
            test_result="all",
            submitted_by=None,
            test_name="",
            test_name_mode="contains",
            limit=500,
        )
        assert "pr-check-job" in result.output

    def test_dashboard_exclude_tag_multiple(self, mock_client):
        mock_client.dashboard_filtered.return_value = {
            "jobs": [
                {
                    "job_id": "kept-2",
                    "job_name": "unit-test-job",
                    "status": "completed",
                    "failure_count": 1,
                    "reviewed_count": 0,
                    "comment_count": 0,
                    "created_at": "2024-01-15T11:00:00",
                }
            ],
            "total": 1,
        }
        result = runner.invoke(
            app,
            [
                "results",
                "dashboard",
                "--exclude-tag",
                "nightly",
                "--exclude-tag",
                "smoke",
            ],
        )
        assert result.exit_code == 0
        mock_client.dashboard_filtered.assert_called_once_with(
            labels=None,
            exclude_labels=["nightly", "smoke"],
            search="",
            review_status="all",
            analysis_state="",
            test_result="all",
            submitted_by=None,
            test_name="",
            test_name_mode="contains",
            limit=500,
        )
        assert "unit-test-job" in result.output

    def test_dashboard_test_result_uses_filtered(self, mock_client):
        mock_client.dashboard_filtered.return_value = {"jobs": [], "total": 0}
        result = runner.invoke(
            app, ["results", "dashboard", "--test-result", "has_failures"]
        )
        assert result.exit_code == 0, result.output
        mock_client.dashboard.assert_not_called()
        mock_client.dashboard_filtered.assert_called_once_with(
            labels=None,
            exclude_labels=None,
            search="",
            review_status="all",
            analysis_state="",
            test_result="has_failures",
            submitted_by=None,
            test_name="",
            test_name_mode="contains",
            limit=500,
        )

    def test_dashboard_test_result_all_keeps_unfiltered(self, mock_client):
        mock_client.dashboard.return_value = []
        result = runner.invoke(app, ["results", "dashboard", "--test-result", "all"])
        assert result.exit_code == 0, result.output
        mock_client.dashboard_filtered.assert_not_called()
        mock_client.dashboard.assert_called_once_with(limit=500)

    def test_dashboard_review_status_not_reviewed_help_and_passthrough(
        self, mock_client
    ):
        help_res = runner.invoke(app, ["results", "dashboard", "--help"])
        assert help_res.exit_code == 0, help_res.output
        normalized_help = re.sub(r"(?:\x1b\[[0-9;]*m|[│\s])+", " ", help_res.output)
        assert "not_reviewed" in normalized_help
        assert "jobs with failures and no reviews yet" in normalized_help

        mock_client.dashboard_filtered.return_value = {"jobs": [], "total": 0}
        result = runner.invoke(
            app, ["results", "dashboard", "--review-status", "not_reviewed"]
        )
        assert result.exit_code == 0, result.output
        mock_client.dashboard.assert_not_called()
        mock_client.dashboard_filtered.assert_called_once_with(
            labels=None,
            exclude_labels=None,
            search="",
            review_status="not_reviewed",
            analysis_state="",
            test_result="all",
            submitted_by=None,
            test_name="",
            test_name_mode="contains",
            limit=500,
        )


class TestAnalyzeCommand:
    def test_analyze_async(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "new-1",
            "message": "Analysis job queued.",
        }
        result = runner.invoke(
            app, ["analyze", "--job-name", "my-job", "--build-number", "42"]
        )
        assert result.exit_code == 0
        assert "queued" in result.output.lower() or "new-1" in result.output

    def test_submit_async(self, mock_client):
        mock_client.submit.return_value = {
            "status": "queued",
            "job_id": "sub-1",
            "message": "Submit job queued.",
        }
        result = runner.invoke(
            app, ["submit", "--job-name", "my-job", "--build-number", "42"]
        )
        assert result.exit_code == 0
        mock_client.submit.assert_called_once()
        assert not mock_client.analyze.called

    def test_analyze_passes_team_tier_version(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "meta-a1",
            "message": "Analysis job queued.",
        }
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "42",
                "--team",
                "storage-platform",
                "--tier",
                "2",
                "--version",
                "5.1",
            ],
        )
        assert result.exit_code == 0, result.output
        _, kwargs = mock_client.analyze.call_args
        assert kwargs["team"] == "storage-platform"
        assert kwargs["tier"] == "2"
        assert kwargs["version"] == "5.1"

    def test_submit_passes_team_tier_version_for_raw_and_file(
        self, mock_client, tmp_path
    ):
        mock_client.submit.return_value = {"status": "queued", "job_id": "meta-s1"}
        res_raw = runner.invoke(
            app,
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
            ],
        )
        assert res_raw.exit_code == 0, res_raw.output
        _, raw_kwargs = mock_client.submit.call_args
        assert raw_kwargs["team"] == "storage-platform"
        assert raw_kwargs["tier"] == "2"
        assert raw_kwargs["version"] == "5.1"

        xml_path = tmp_path / "junit.xml"
        xml_path.write_text("<testsuites/>", encoding="utf-8")
        mock_client.submit_file.return_value = {"status": "queued", "job_id": "meta-f1"}
        res_file = runner.invoke(
            app,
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
            ],
        )
        assert res_file.exit_code == 0, res_file.output
        _, file_kwargs = mock_client.submit_file.call_args
        assert file_kwargs["team"] == "storage-platform"
        assert file_kwargs["tier"] == "2"
        assert file_kwargs["version"] == "5.1"


class TestResultsAnalyzeCommand:
    def test_results_analyze(self, mock_client):
        mock_client.analyze_submitted.return_value = {
            "status": "queued",
            "job_id": "job-1",
            "result_url": "/results/job-1",
        }
        result = runner.invoke(app, ["results", "analyze", "job-1"])
        assert result.exit_code == 0
        mock_client.analyze_submitted.assert_called_once_with("job-1")


class TestStatusCommand:
    def test_status(self, mock_client):
        mock_client.get_result.return_value = {
            "job_id": "abc-123",
            "status": "running",
        }
        result = runner.invoke(app, ["status", "abc-123"])
        assert result.exit_code == 0
        assert "running" in result.output.lower()

    def test_status_shows_reanalyzed_from(self, mock_client):
        mock_client.get_result.return_value = {
            "job_id": "new-job",
            "status": "completed",
            "reanalyzed_from_job_id": "old-job",
            "origin_job_name": "Original Job",
        }
        result = runner.invoke(app, ["status", "new-job"])
        assert result.exit_code == 0
        assert "Reanalyzed from:" in result.output
        assert "old-job" in result.output
        assert "Original Job" in result.output

    def test_status_shows_why_a_queued_job_is_waiting(self, mock_client):
        """T18: the CLI carries the wait the API reports, exit 0."""
        mock_client.get_result.return_value = {
            "job_id": "queued-job",
            "status": "pending",
            "queue": {
                "position": 1,
                "running": 1,
                "limit": 1,
                "message": "waiting for a free analysis slot (1 running, limit 1)",
            },
        }
        result = runner.invoke(app, ["status", "queued-job"])
        assert result.exit_code == 0
        assert "pending" in result.output.lower()
        assert "waiting for a free analysis slot (1 running, limit 1)" in result.output

    def test_status_no_reanalyzed_from_for_normal_jobs(self, mock_client):
        mock_client.get_result.return_value = {
            "job_id": "normal-job",
            "status": "completed",
        }
        result = runner.invoke(app, ["status", "normal-job"])
        assert result.exit_code == 0
        assert "Reanalyzed from" not in result.output

    def test_status_prints_the_queue_line_for_a_queued_job_answering_202(
        self, mock_client
    ):
        """GET /results answers 202 while queued; status must still print, exit 0."""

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

        real_client = make_test_client(handler)
        with patch("rootcoz.cli.main._get_client", return_value=real_client):
            result = runner.invoke(app, ["status", "queued-job"])
        assert result.exit_code == 0
        assert (
            "Queue: waiting for a free analysis slot (1 running, limit 1)"
            in result.output
        )


class TestHistoryCommands:
    def test_history_test(self, mock_client):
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
        result = runner.invoke(app, ["history", "test", "tests.TestA.test_one"])
        assert result.exit_code == 0
        assert "tests.TestA.test_one" in result.output
        assert "Total runs: 5" in result.output
        assert "Passes: 2" in result.output
        assert "Failures: 3" in result.output
        assert "Skipped:" not in result.output
        assert "Consecutive failures: 2" in result.output

    def test_history_test_shows_skipped_when_nonzero(self, mock_client):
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
        result = runner.invoke(app, ["history", "test", "tests.TestA.test_skip"])
        assert result.exit_code == 0
        assert "Total runs: 4" in result.output
        assert "Passes: 4" in result.output
        assert "Skipped: 2" in result.output
        assert "Failure rate: 0.0%" in result.output
        assert "Consecutive failures: 0" in result.output
        assert "Last classification: N/A" in result.output

    def test_history_search(self, mock_client):
        mock_client.search_by_signature.return_value = {
            "signature": "sig-abc",
            "total_occurrences": 5,
            "unique_tests": 2,
            "tests": [{"test_name": "tests.TestA.test_one", "occurrences": 3}],
        }
        result = runner.invoke(app, ["history", "search", "--signature", "sig-abc"])
        assert result.exit_code == 0
        assert "sig-abc" in result.output or "tests.TestA" in result.output

    def test_history_stats(self, mock_client):
        mock_client.get_job_stats.return_value = {
            "job_name": "ocp-e2e",
            "total_builds_analyzed": 10,
            "builds_with_failures": 3,
        }
        result = runner.invoke(app, ["history", "stats", "ocp-e2e"])
        assert result.exit_code == 0
        assert "ocp-e2e" in result.output

    def test_history_failures(self, mock_client):
        mock_client.get_all_failures.return_value = {
            "failures": [
                {
                    "test_name": "tests.TestA.test_one",
                    "classification": "PRODUCT BUG",
                    "job_name": "ocp-e2e",
                },
            ],
            "total": 1,
            "limit": 50,
            "offset": 0,
        }
        result = runner.invoke(app, ["history", "failures"])
        assert result.exit_code == 0
        assert "tests.TestA" in result.output


class TestClassifyCommand:
    def test_classify(self, mock_client):
        mock_client.classify_test.return_value = {"id": 1}
        result = runner.invoke(
            app,
            [
                "classify",
                "tests.TestA.test_one",
                "--type",
                "FLAKY",
                "--reason",
                "intermittent DNS",
                "--job-id",
                "job-123",
            ],
        )
        assert result.exit_code == 0
        assert "1" in result.output or "classified" in result.output.lower()


class TestClassificationsCommand:
    def test_classifications_list(self, mock_client):
        mock_client.get_classifications.return_value = {
            "classifications": [
                {
                    "test_name": "tests.TestA.test_one",
                    "classification": "FLAKY",
                    "reason": "DNS",
                },
            ],
        }
        result = runner.invoke(app, ["classifications", "list"])
        assert result.exit_code == 0
        assert "FLAKY" in result.output

    def test_classifications_list_provenance_and_signatures_table(self, mock_client):
        sig_v1 = "a" * 64
        sig_v2 = "b" * 64
        mock_client.get_classifications.return_value = {
            "classifications": [
                {
                    "test_name": "tests.TestA.test_direct",
                    "classification": "PRODUCT BUG",
                    "reason": "User override",
                    "created_by": "alice",
                    "created_at": "2026-12-01",
                    "error_signature": sig_v1,
                    "error_signature_v2": sig_v2,
                    "is_carried_forward": False,
                },
                {
                    "test_name": "tests.TestA.test_cf",
                    "classification": "PRODUCT BUG",
                    "reason": "Carried forward from user override by alice",
                    "created_by": "alice",
                    "created_at": "2026-12-02",
                    "error_signature": "legacy-v1-only",
                    "error_signature_v2": None,
                    "is_carried_forward": True,
                },
            ],
        }
        result = runner.invoke(app, ["classifications", "list"])
        assert result.exit_code == 0
        assert "CARRIED FORWARD" in result.output
        assert "SIGNATURE V2" in result.output
        assert sig_v1 in result.output
        assert sig_v2 in result.output
        assert "legacy-v1-only" in result.output
        assert "None" not in result.output
        # Verify yes/no provenance labels appear on the respective rows
        lines = result.output.splitlines()
        direct_line = next(line for line in lines if "test_direct" in line)
        cf_line = next(line for line in lines if "test_cf" in line)
        assert " no " in f" {direct_line} "
        assert " yes " in f" {cf_line} "

    def test_classifications_list_json_preserves_types(self, mock_client):
        mock_client.get_classifications.return_value = {
            "classifications": [
                {
                    "test_name": "tests.TestA.test_one",
                    "classification": "PRODUCT BUG",
                    "reason": "User override",
                    "created_by": "alice",
                    "created_at": "2026-12-02",
                    "error_signature": "sig-v1",
                    "error_signature_v2": None,
                    "is_carried_forward": True,
                },
            ],
        }
        result = runner.invoke(app, ["classifications", "list", "--json"])
        assert result.exit_code == 0
        payload = json.loads(result.output)
        row = payload["classifications"][0]
        assert row["error_signature"] == "sig-v1"
        assert row["error_signature_v2"] is None
        assert row["is_carried_forward"] is True
        assert type(row["is_carried_forward"]) is bool


class TestCommentsCommands:
    def test_comments_list(self, mock_client):
        mock_client.get_comments.return_value = {
            "comments": [
                {
                    "id": 1,
                    "test_name": "tests.TestA.test_one",
                    "comment": "Fixed in PR #42",
                    "username": "alice",
                    "created_at": "2026-03-18",
                },
            ],
            "reviews": {},
        }
        result = runner.invoke(app, ["comments", "list", "job-1"])
        assert result.exit_code == 0
        assert "Fixed in PR #42" in result.output or "tests.TestA" in result.output

    def test_comments_add(self, mock_client):
        mock_client.add_comment.return_value = {"id": 42}
        result = runner.invoke(
            app,
            [
                "comments",
                "add",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "-m",
                "Opened JIRA-123",
            ],
        )
        assert result.exit_code == 0
        assert "42" in result.output or "added" in result.output.lower()

    def test_comments_delete(self, mock_client):
        mock_client.delete_comment.return_value = {"status": "deleted"}
        result = runner.invoke(app, ["comments", "delete", "job-1", "42"])
        assert result.exit_code == 0
        assert "deleted" in result.output.lower()


class TestServerFlag:
    def test_custom_server(self):
        with (
            patch("rootcoz.cli.main._get_client") as mock_get,
            patch("rootcoz.cli.main._state", {}) as mock_state,
        ):
            client = MagicMock()
            client.health.return_value = {"status": "healthy"}
            mock_get.return_value = client
            result = runner.invoke(app, ["--server", "http://custom:9000", "health"])
            assert result.exit_code == 0
            mock_get.assert_called_once()
            # Verify the server URL was stored in state by the callback
            assert mock_state.get("server_url") == "http://custom:9000"

    def test_missing_server(self):
        """CLI exits with error when no server is configured."""
        env = host_env()
        with (
            patch("rootcoz.cli.main._state", {}),
            patch.dict(os.environ, env, clear=True),
            patch("rootcoz.cli.main.get_server_config", return_value=None),
        ):
            result = runner.invoke(app, ["health"])
            assert result.exit_code == 1
            assert "No server specified" in result.output


class TestErrorHandling:
    def test_connection_error(self, mock_client):
        mock_client.health.side_effect = RootCozError(
            status_code=0, detail="Connection refused"
        )
        result = runner.invoke(app, ["health"])
        assert result.exit_code != 0
        assert "Connection refused" in result.output

    def test_health_unreachable(self, mock_client):
        """Non-RootCozError exceptions show clean 'unreachable' status."""
        mock_client.health.side_effect = ConnectionError("server down")
        result = runner.invoke(app, ["health"])
        assert result.exit_code != 0
        assert "unreachable" in result.output

    def test_http_error(self, mock_client):
        mock_client.get_result.side_effect = RootCozError(
            status_code=404, detail="Job not found"
        )
        result = runner.invoke(app, ["results", "show", "nonexistent"])
        assert result.exit_code != 0
        assert "404" in result.output or "not found" in result.output.lower()

    def test_401_error_hints_about_api_key_flag(self, mock_client):
        """_handle_error should hint about --api-key when server returns 401."""
        mock_client.delete_job.side_effect = RootCozError(
            status_code=401, detail="Please register a username first"
        )
        result = runner.invoke(app, ["results", "delete", "job-123"])
        assert result.exit_code == 1
        assert "--api-key" in result.output
        assert "ROOTCOZ_API_KEY" in result.output

    def test_403_error_hints_about_admin_access(self, mock_client):
        """_handle_error should hint about admin access when server returns 403."""
        mock_client.delete_job.side_effect = RootCozError(
            status_code=403, detail="Admin access required"
        )
        result = runner.invoke(app, ["results", "delete", "job-123"])
        assert result.exit_code == 1
        assert "admin access" in result.output.lower()
        assert "--api-key" in result.output

    def test_403_allow_list_hints_about_allow_list(self, mock_client):
        """_handle_error should hint about allow list when detail mentions it."""
        mock_client.add_comment.side_effect = RootCozError(
            status_code=403,
            detail="User not allowed. Contact an administrator to be added to the allow list.",
        )
        result = runner.invoke(
            app,
            ["comments", "add", "job-1", "--test", "test_foo", "-m", "my comment"],
        )
        assert result.exit_code == 1
        assert "allow list" in result.output.lower()
        # Should NOT hint about --api-key for allow list errors
        assert "--api-key" not in result.output

    def test_403_can_view_reports_hints_about_flag(self, mock_client):
        """_handle_error should hint about can_view_reports, not admin key."""
        mock_client.report_totals.side_effect = RootCozError(
            status_code=403,
            detail="Reports access required. Ask an administrator to grant can_view_reports.",
        )
        result = runner.invoke(app, ["reports", "totals"])
        assert result.exit_code == 1
        assert "can_view_reports" in result.output
        assert "set-can-view-reports" in result.output
        assert "--api-key" not in result.output


class TestNullFieldHandling:
    def test_history_test_with_null_failure_rate(self, mock_client):
        """history test should handle None failure_rate without crashing."""
        mock_client.get_test_history.return_value = {
            "test_name": "tests.TestFoo.test_bar",
            "total_runs": 10,
            "failures": 3,
            "passes": None,
            "failure_rate": None,
            "first_seen": "2026-03-01",
            "last_seen": "2026-03-17",
            "last_classification": "PRODUCT BUG",
            "classifications": {"PRODUCT BUG": 3},
            "recent_runs": [],
            "consecutive_failures": 3,
            "note": "estimated",
        }
        result = runner.invoke(app, ["history", "test", "tests.TestFoo.test_bar"])
        assert result.exit_code == 0
        assert "test_bar" in result.output or "TestFoo" in result.output
        assert "Passes:" not in result.output
        assert "Failure rate: N/A" in result.output

    def test_history_stats_with_null_failure_rate(self, mock_client):
        """history stats should handle None overall_failure_rate without crashing."""
        mock_client.get_job_stats.return_value = {
            "job_name": "ocp-e2e",
            "total_builds_analyzed": 0,
            "builds_with_failures": 0,
            "overall_failure_rate": None,
            "most_common_failures": [],
        }
        result = runner.invoke(app, ["history", "stats", "ocp-e2e"])
        assert result.exit_code == 0
        assert "ocp-e2e" in result.output


class TestClassifyWithChildContext:
    def test_classify_with_child_context(self, mock_client):
        """classify should accept --child-job and --child-build."""
        mock_client.classify_test.return_value = {"id": 1}
        result = runner.invoke(
            app,
            [
                "classify",
                "test_foo",
                "--type",
                "REGRESSION",
                "--reason",
                "test",
                "--job-id",
                "job-1",
                "--child-job",
                "child-runner",
                "--child-build",
                "14",
            ],
        )
        assert result.exit_code == 0
        mock_client.classify_test.assert_called_once()
        kwargs = mock_client.classify_test.call_args.kwargs
        assert kwargs["child_build_number"] == 14


class TestJsonOnMutationCommands:
    def test_delete_result_json_mode(self, mock_client):
        """results delete --json should print raw API response."""
        mock_client.delete_job.return_value = {"status": "deleted", "job_id": "job-1"}
        result = runner.invoke(app, ["--json", "results", "delete", "job-1"])
        assert result.exit_code == 0
        assert '"status"' in result.output
        assert '"deleted"' in result.output

    def test_classify_json_mode(self, mock_client):
        """classify --json should print raw API response."""
        mock_client.classify_test.return_value = {"id": 42}
        result = runner.invoke(
            app,
            [
                "--json",
                "classify",
                "test_foo",
                "--type",
                "REGRESSION",
                "--job-id",
                "j1",
            ],
        )
        assert result.exit_code == 0
        assert '"id"' in result.output

    def test_comments_add_json_mode(self, mock_client):
        """comments add --json should print raw API response."""
        mock_client.add_comment.return_value = {"id": 10}
        result = runner.invoke(
            app,
            ["--json", "comments", "add", "job-1", "--test", "test_foo", "-m", "msg"],
        )
        assert result.exit_code == 0
        assert '"id"' in result.output


class TestAnalyzeFlags:
    def test_analyze_with_provider_and_model(self, mock_client):
        """analyze should accept --provider and --model flags."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "27",
                "--provider",
                "claude",
                "--model",
                "opus-4",
                "--jira",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["ai_provider"] == "claude"
        assert kwargs["ai_model"] == "opus-4"


class TestClassifyForwardsChildJob:
    def test_classify_forwards_child_job_name(self, mock_client):
        """classify should forward --child-job as job_name to the client."""
        mock_client.classify_test.return_value = {"id": 1}
        result = runner.invoke(
            app,
            [
                "classify",
                "test_foo",
                "--type",
                "REGRESSION",
                "--job-id",
                "j1",
                "--child-job",
                "child-runner",
                "--child-build",
                "14",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.classify_test.call_args[1]
        assert kwargs["job_name"] == "child-runner"  # NOT empty string
        assert kwargs["child_build_number"] == 14


class TestAnalyzeJiraField:
    def test_analyze_jira_flag_correct_field(self, mock_client):
        """--jira should send enable_jira=True, not jira_enabled=True."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        result = runner.invoke(
            app, ["analyze", "--job-name", "my-job", "--build-number", "27", "--jira"]
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert "enable_jira" in kwargs
        assert kwargs["enable_jira"] is True

    def test_analyze_no_jira_flag_sends_false(self, mock_client):
        """--no-jira should send enable_jira=False."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        result = runner.invoke(
            app,
            ["analyze", "--job-name", "my-job", "--build-number", "27", "--no-jira"],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["enable_jira"] is False

    def test_analyze_jira_omitted_not_in_extras(self, mock_client):
        """When neither --jira nor --no-jira is given, enable_jira is not sent."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "27"],
            )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert "enable_jira" not in kwargs


class TestHistoryExcludeJobId:
    def test_history_test_exclude_job_id(self, mock_client):
        mock_client.get_test_history.return_value = {
            "test_name": "t",
            "failures": 0,
            "failure_rate": None,
            "last_classification": None,
            "recent_runs": [],
            "comments": [],
        }
        result = runner.invoke(
            app,
            ["history", "test", "t", "--exclude-job-id", "job-99"],
        )
        assert result.exit_code == 0
        kwargs = mock_client.get_test_history.call_args[1]
        assert kwargs["exclude_job_id"] == "job-99"

    def test_history_search_exclude_job_id(self, mock_client):
        mock_client.search_by_signature.return_value = {
            "signature": "s",
            "total_occurrences": 0,
            "unique_tests": 0,
            "tests": [],
        }
        result = runner.invoke(
            app,
            ["history", "search", "--signature", "s", "--exclude-job-id", "job-99"],
        )
        assert result.exit_code == 0
        kwargs = mock_client.search_by_signature.call_args[1]
        assert kwargs["exclude_job_id"] == "job-99"

    def test_history_stats_exclude_job_id(self, mock_client):
        mock_client.get_job_stats.return_value = {
            "job_name": "j",
            "total_builds_analyzed": 0,
            "builds_with_failures": 0,
        }
        result = runner.invoke(
            app,
            ["history", "stats", "j", "--exclude-job-id", "job-99"],
        )
        assert result.exit_code == 0
        kwargs = mock_client.get_job_stats.call_args[1]
        assert kwargs["exclude_job_id"] == "job-99"


class TestClassificationsParentJobName:
    def test_classifications_list_parent_job_name(self, mock_client):
        mock_client.get_classifications.return_value = {"classifications": []}
        result = runner.invoke(
            app,
            ["classifications", "list", "--parent-job-name", "parent-job"],
        )
        assert result.exit_code == 0
        kwargs = mock_client.get_classifications.call_args[1]
        assert kwargs["parent_job_name"] == "parent-job"


class TestAnalyzeAllOptions:
    """Verify that all AnalyzeRequest fields are forwarded via CLI options."""

    _ANALYZE_RESPONSE: ClassVar[dict] = {"status": "queued", "job_id": "j1"}

    @pytest.mark.parametrize(
        "cli_flag,cli_value,body_key,expected_value",
        [
            (
                "--jenkins-url",
                "https://jenkins.local",
                "jenkins_url",
                "https://jenkins.local",
            ),
            ("--jenkins-user", "admin", "jenkins_user", "admin"),
            (
                "--jenkins-password",
                _FAKE_JENKINS_PASSWORD,
                "jenkins_password",
                _FAKE_JENKINS_PASSWORD,
            ),
            (
                "--tests-repo-url",
                "https://github.com/org/tests",
                "tests_repo_url",
                "https://github.com/org/tests",
            ),
            ("--jira-project-key", "PROJ", "jira_project_key", "PROJ"),
            (
                "--github-token",
                _FAKE_GITHUB_CLI_TOKEN,
                "github_token",
                _FAKE_GITHUB_CLI_TOKEN,
            ),
            ("--raw-prompt", "extra instructions", "raw_prompt", "extra instructions"),
            (
                "--issue-prompt",
                "custom issue prompt",
                "issue_prompt",
                "custom issue prompt",
            ),
        ],
    )
    def test_string_options(
        self, mock_client, cli_flag, cli_value, body_key, expected_value
    ):
        """String options should be forwarded to client.analyze as kwargs."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                cli_flag,
                cli_value,
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs[body_key] == expected_value

    @pytest.mark.parametrize(
        "removed_flag",
        ["--jira-email", "--jira-api-token", "--jira-pat", "--jira-sa-token"],
    )
    def test_jira_credential_options_removed(self, mock_client, removed_flag):
        """Jira credentials are Server Settings only — no analyze flags exist."""
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                removed_flag,
                "some-value",
            ],
        )
        assert result.exit_code != 0
        assert "No such option" in result.output

    @pytest.mark.parametrize(
        "cli_flag,cli_value,body_key,expected_value",
        [
            ("--jira-max-results", "25", "jira_max_results", 25),
            ("--ai-call-timeout", "10", "ai_call_timeout", 10),
            (
                "--jenkins-artifacts-max-size-mb",
                "50",
                "jenkins_artifacts_max_size_mb",
                50,
            ),
            ("--jenkins-timeout", "60", "jenkins_timeout", 60),
        ],
    )
    def test_int_options(
        self, mock_client, cli_flag, cli_value, body_key, expected_value
    ):
        """Integer options should be forwarded to client.analyze as kwargs."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                cli_flag,
                cli_value,
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs[body_key] == expected_value

    @pytest.mark.parametrize(
        "cli_flags,body_key,expected_value",
        [
            (["--jenkins-ssl-verify"], "jenkins_ssl_verify", True),
            (["--no-jenkins-ssl-verify"], "jenkins_ssl_verify", False),
            (["--get-job-artifacts"], "get_job_artifacts", True),
            (["--no-get-job-artifacts"], "get_job_artifacts", False),
        ],
    )
    def test_bool_options(self, mock_client, cli_flags, body_key, expected_value):
        """Boolean flag options should be forwarded to client.analyze as kwargs."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app, ["analyze", "--job-name", "my-job", "--build-number", "1", *cli_flags]
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs[body_key] == expected_value

    def test_max_concurrent_option(self, mock_client):
        """--max-concurrent should be forwarded as max_concurrent_ai_calls."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--max-concurrent",
                "5",
            ],
        )
        assert result.exit_code == 0, result.output
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["max_concurrent_ai_calls"] == 5

    def test_max_concurrent_zero_not_forwarded(self, mock_client):
        """--max-concurrent 0 (default) should not forward the field."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            ["analyze", "--job-name", "my-job", "--build-number", "1"],
        )
        assert result.exit_code == 0, result.output
        kwargs = mock_client.analyze.call_args[1]
        assert "max_concurrent_ai_calls" not in kwargs

    def test_passed_and_skipped_tests_forwarded(self, mock_client):
        """--passed-tests / --skipped-tests JSON lists are parsed into extras."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        passed = '[{"test_name": "t_pass", "duration": 0.1, "status": "passed"}]'
        skipped = '[{"test_name": "t_skip", "duration": 0.0, "status": "skipped"}]'
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--passed-tests",
                passed,
                "--skipped-tests",
                skipped,
            ],
        )
        assert result.exit_code == 0, result.output
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["passed_tests"] == [
            {"test_name": "t_pass", "duration": 0.1, "status": "passed"}
        ]
        assert kwargs["skipped_tests"] == [
            {"test_name": "t_skip", "duration": 0.0, "status": "skipped"}
        ]

    def test_passed_tests_invalid_json(self, mock_client):
        """Invalid --passed-tests JSON exits with error."""
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--passed-tests",
                "not-json",
            ],
        )
        assert result.exit_code == 1
        assert "--passed-tests must be valid JSON" in result.output

    def test_skipped_tests_invalid_json(self, mock_client):
        """Invalid --skipped-tests JSON exits with error."""
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--skipped-tests",
                "{bad",
            ],
        )
        assert result.exit_code == 1
        assert "--skipped-tests must be valid JSON" in result.output

    def test_no_optional_fields_when_not_provided(self, mock_client):
        """When no optional flags are given and no env vars set, extras should be empty."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            result = runner.invoke(
                app, ["analyze", "--job-name", "my-job", "--build-number", "1"]
            )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        # Only job_name and build_number should be present as required options.
        assert "jenkins_url" not in kwargs
        assert "jira_url" not in kwargs
        assert "github_token" not in kwargs
        assert "jenkins_ssl_verify" not in kwargs

    def test_multiple_options_combined(self, mock_client):
        """Multiple options should all be forwarded together."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--provider",
                "gemini",
                "--jenkins-url",
                "https://jenkins.local",
                "--jira-max-results",
                "50",
                "--no-jenkins-ssl-verify",
                "--github-token",
                _FAKE_GITHUB_CLI_TOKEN,
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["ai_provider"] == "gemini"
        assert kwargs["jenkins_url"] == "https://jenkins.local"
        assert kwargs["jira_max_results"] == 50
        assert kwargs["jenkins_ssl_verify"] is False
        assert kwargs["github_token"] == _FAKE_GITHUB_CLI_TOKEN


class TestCapabilitiesCommand:
    def test_capabilities(self, mock_client):
        mock_client.capabilities.return_value = {
            "github_issues_enabled": True,
            "jira_issues_enabled": False,
        }
        result = runner.invoke(app, ["capabilities", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["github_issues_enabled"] is True
        assert data["jira_issues_enabled"] is False
        mock_client.capabilities.assert_called_once()


class TestAiModelsCommand:
    def test_ai_models_with_provider(self, mock_client):
        mock_client.list_ai_models.return_value = {
            "provider": "claude",
            "models": [
                {"id": "claude-sonnet-4", "name": "Claude Sonnet 4"},
                {"id": "claude-opus-4-6", "name": "Claude Opus 4 6"},
            ],
        }
        result = runner.invoke(app, ["ai-models", "--provider", "claude"])
        assert result.exit_code == 0
        mock_client.list_ai_models.assert_called_once_with(provider="claude")
        assert "claude-sonnet-4" in result.output
        assert "claude-opus-4-6" in result.output

    def test_ai_models_no_provider(self, mock_client):
        mock_client.list_ai_models.return_value = {
            "providers": {
                "claude": [{"id": "claude-sonnet-4", "name": "Claude Sonnet 4"}],
                "cursor": [],
                "gemini": [{"id": "gemini-2.5-pro", "name": "Gemini 2.5 Pro"}],
            }
        }
        result = runner.invoke(app, ["ai-models"])
        assert result.exit_code == 0
        mock_client.list_ai_models.assert_called_once_with(provider="")
        assert "claude" in result.output
        assert "gemini" in result.output

    def test_ai_models_json(self, mock_client):
        mock_client.list_ai_models.return_value = {
            "provider": "claude",
            "models": [{"id": "claude-sonnet-4", "name": "Claude Sonnet 4"}],
        }
        result = runner.invoke(app, ["ai-models", "--provider", "claude", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["provider"] == "claude"
        assert len(parsed["models"]) == 1

    def test_ai_models_empty_provider(self, mock_client):
        mock_client.list_ai_models.return_value = {
            "provider": "cursor",
            "models": [],
        }
        result = runner.invoke(app, ["ai-models", "--provider", "cursor"])
        assert result.exit_code == 0
        assert "No models found" in result.output

    def test_ai_models_unverified_manual(self, mock_client):
        mock_client.list_ai_models.return_value = {
            "provider": "xai",
            "models": [],
            "modelListingSupported": False,
        }
        result = runner.invoke(app, ["ai-models", "--provider", "xai"])
        assert result.exit_code == 0
        assert "Enter a model ID manually" in result.output
        assert "unverified" in result.output

    def test_ai_models_table_shows_session_support(self, mock_client):
        """The documented way to pick an id must not recommend an unusable one.

        The three rendered cells are what matters: a dict-only assertion would
        still pass if the column rendered nothing. ``--json`` bypasses the mapped
        rows, so the reason is pinned there.
        """
        mock_client.list_ai_models.return_value = {
            "providers": {
                "EnMaaS": [
                    {
                        "id": "gemini-3.1-pro-preview",
                        "name": "Gemini",
                        "session_supported": False,
                        "session_unsupported_reason": (
                            "AI session refused: this model is listed by the provider"
                            " but is not declared in that provider's models[] and the"
                            " listing reports no token limits. Declare it in the"
                            " agent-dir models.json models[] — limits are optional"
                            " there, pi's defaults apply — or pick a model that is"
                            " declared or lists both limits."
                        ),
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
        result = runner.invoke(app, ["ai-models"])
        assert result.exit_code == 0
        rows = {
            line.split()[0]: line
            for line in result.output.splitlines()
            if line.startswith(
                ("gemini-3.1-pro-preview", "rits/zai-org/glm-5-3", "gpt-5.6-luna")
            )
        }
        assert "SESSION" in result.output
        assert " no" in rows["gemini-3.1-pro-preview"]
        assert " yes" in rows["rits/zai-org/glm-5-3"]
        assert " unknown" in rows["gpt-5.6-luna"]

        json_result = runner.invoke(app, ["ai-models", "--json"])
        assert json_result.exit_code == 0
        payload = json.loads(json_result.output)
        reason = payload["providers"]["EnMaaS"][0]["session_unsupported_reason"]
        assert reason.startswith("AI session refused: ")
        assert "models.json" in reason

    def test_ai_models_empty_all(self, mock_client):
        mock_client.list_ai_models.return_value = {"providers": {}}
        result = runner.invoke(app, ["ai-models"])
        assert result.exit_code == 0
        assert "No models found" in result.output

    def test_ai_models_error(self, mock_client):
        from rootcoz.cli.client import RootCozError

        mock_client.list_ai_models.side_effect = RootCozError(
            status_code=500, detail="Server error"
        )
        result = runner.invoke(app, ["ai-models"])
        assert result.exit_code == 1
        assert "Error" in result.output


class TestMentionableUsersCommand:
    def test_mentionable_users(self, mock_client):
        mock_client.get_mentionable_users.return_value = {
            "usernames": ["alice", "bob", "charlie"]
        }
        result = runner.invoke(app, ["mentionable-users"])
        assert result.exit_code == 0
        assert "alice" in result.output
        assert "bob" in result.output
        assert "charlie" in result.output
        mock_client.get_mentionable_users.assert_called_once()

    def test_mentionable_users_json(self, mock_client):
        mock_client.get_mentionable_users.return_value = {"usernames": ["alice", "bob"]}
        result = runner.invoke(app, ["--json", "mentionable-users"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["usernames"] == ["alice", "bob"]

    def test_mentionable_users_empty(self, mock_client):
        mock_client.get_mentionable_users.return_value = {"usernames": []}
        result = runner.invoke(app, ["mentionable-users"])
        assert result.exit_code == 0
        assert "No mentionable users found" in result.output


class TestMentionsCommand:
    def test_mentions_command(self, mock_client):
        mock_client.get_mentions.return_value = {
            "mentions": [
                {
                    "id": 1,
                    "job_id": "job-1",
                    "test_name": "test_one",
                    "comment": "Hey @testuser",
                    "username": "bob",
                    "is_read": False,
                    "created_at": "2026-01-01T00:00:00",
                }
            ],
            "total": 1,
            "unread_count": 1,
        }
        result = runner.invoke(app, ["mentions"])
        assert result.exit_code == 0
        assert "1 mention(s)" in result.output
        assert "1 unread" in result.output
        mock_client.get_mentions.assert_called_once_with(
            limit=50, offset=0, unread_only=False
        )

    def test_mentions_unread_flag(self, mock_client):
        mock_client.get_mentions.return_value = {
            "mentions": [],
            "total": 0,
            "unread_count": 0,
        }
        result = runner.invoke(app, ["mentions", "--unread"])
        assert result.exit_code == 0
        mock_client.get_mentions.assert_called_once_with(
            limit=50, offset=0, unread_only=True
        )

    def test_mentions_empty(self, mock_client):
        mock_client.get_mentions.return_value = {
            "mentions": [],
            "total": 0,
            "unread_count": 0,
        }
        result = runner.invoke(app, ["mentions"])
        assert result.exit_code == 0
        assert "No mentions found" in result.output

    def test_mentions_json_output(self, mock_client):
        payload = {
            "mentions": [{"id": 1, "comment": "@user"}],
            "total": 1,
            "unread_count": 0,
        }
        mock_client.get_mentions.return_value = payload
        result = runner.invoke(app, ["--json", "mentions"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["total"] == 1

    def test_mentions_with_offset(self, mock_client):
        mock_client.get_mentions.return_value = {
            "mentions": [],
            "total": 0,
            "unread_count": 0,
        }
        result = runner.invoke(app, ["mentions", "--offset", "10"])
        assert result.exit_code == 0
        mock_client.get_mentions.assert_called_once_with(
            limit=50, offset=10, unread_only=False
        )


class TestMentionsMarkReadCommand:
    def test_mentions_mark_read_command(self, mock_client):
        mock_client.mark_mentions_read.return_value = {"ok": True}
        result = runner.invoke(app, ["mentions-mark-read", "--ids", "1,2,3"])
        assert result.exit_code == 0
        mock_client.mark_mentions_read.assert_called_once_with([1, 2, 3])

    def test_mentions_mark_read_invalid_ids(self, mock_client):
        result = runner.invoke(app, ["mentions-mark-read", "--ids", "1,foo"])
        assert result.exit_code == 1
        assert "invalid ID" in result.output

    def test_mentions_mark_read_negative_id(self, mock_client):
        result = runner.invoke(app, ["mentions-mark-read", "--ids", "-1"])
        assert result.exit_code == 1
        assert "invalid ID" in result.output

    def test_mentions_mark_read_json(self, mock_client):
        mock_client.mark_mentions_read.return_value = {"ok": True}
        result = runner.invoke(app, ["--json", "mentions-mark-read", "--ids", "5"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["ok"] is True


class TestMentionsMarkAllReadCommand:
    def test_mentions_mark_all_read_command(self, mock_client):
        mock_client.mark_all_mentions_read.return_value = {"marked_read": 3}
        result = runner.invoke(app, ["mentions-mark-all-read"])
        assert result.exit_code == 0

    def test_mentions_mark_all_read_json(self, mock_client):
        mock_client.mark_all_mentions_read.return_value = {"marked_read": 3}
        result = runner.invoke(app, ["--json", "mentions-mark-all-read"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["marked_read"] == 3


class TestPreviewIssueCommand:
    def test_preview_github(self, mock_client):
        mock_client.preview_github_issue.return_value = {
            "title": "Fix: login handler",
            "body": "## Details...",
            "similar_issues": [],
        }
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "github",
            ],
        )
        assert result.exit_code == 0
        assert "Fix: login handler" in result.output

    def test_preview_jira(self, mock_client):
        mock_client.preview_jira_bug.return_value = {
            "title": "DNS timeout",
            "body": "h2. Summary...",
            "similar_issues": [],
        }
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "jira",
            ],
        )
        assert result.exit_code == 0
        assert "DNS timeout" in result.output

    def test_preview_invalid_type(self, mock_client):
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "invalid",
            ],
        )
        assert result.exit_code == 1

    def test_preview_with_ai_config(self, mock_client):
        mock_client.preview_github_issue.return_value = {
            "title": "Fix: login handler",
            "body": "## Details...",
            "similar_issues": [],
        }
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "github",
                "--ai-provider",
                "claude",
                "--ai-model",
                "opus-4",
            ],
        )
        assert result.exit_code == 0
        assert "Fix: login handler" in result.output
        kwargs = mock_client.preview_github_issue.call_args[1]
        assert kwargs["ai_provider"] == "claude"
        assert kwargs["ai_model"] == "opus-4"

    def test_preview_with_similar_issues(self, mock_client):
        mock_client.preview_github_issue.return_value = {
            "title": "Fix: login handler",
            "body": "## Details...",
            "similar_issues": [
                {
                    "number": 42,
                    "key": "",
                    "title": "Similar bug",
                    "url": "https://github.com/org/repo/issues/42",
                }
            ],
        }
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "github",
            ],
        )
        assert result.exit_code == 0
        assert "Similar issues (1)" in result.output

    def test_preview_github_sends_the_destination_choices(self, mock_client):
        """The command sends the repo choice and no credential."""
        mock_client.preview_github_issue.return_value = {
            "title": "Fix: login handler",
            "body": "## Details...",
            "similar_issues": [],
        }
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "github",
                "--github-repo-url",
                "https://github.com/org/repo",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.preview_github_issue.call_args[1]
        assert kwargs["github_repo_url"] == "https://github.com/org/repo"
        for absent in _CREDENTIAL_KWARGS:
            assert absent not in kwargs

    def test_preview_jira_sends_the_destination_choices(self, mock_client):
        """The command sends the Jira choices and no credential."""
        mock_client.preview_jira_bug.return_value = {
            "title": "DNS timeout",
            "body": "h2. Summary...",
            "similar_issues": [],
        }
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "jira",
                "--jira-project-key",
                "PROJ",
                "--jira-security-level",
                "Internal",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.preview_jira_bug.call_args[1]
        assert kwargs["jira_project_key"] == "PROJ"
        assert kwargs["jira_security_level"] == "Internal"
        for absent in _CREDENTIAL_KWARGS:
            assert absent not in kwargs

    def test_preview_with_issue_prompt(self, mock_client):
        mock_client.preview_github_issue.return_value = {
            "title": "Fix",
            "body": "Body",
            "similar_issues": [],
        }
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "github",
                "--issue-prompt",
                "Include product version",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.preview_github_issue.call_args[1]
        assert kwargs["issue_prompt"] == "Include product version"

    def test_preview_jira_with_issue_prompt(self, mock_client):
        mock_client.preview_jira_bug.return_value = {
            "title": "Bug",
            "body": "Desc",
            "similar_issues": [],
        }
        result = runner.invoke(
            app,
            [
                "preview-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "jira",
                "--issue-prompt",
                "Include OCP version",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.preview_jira_bug.call_args[1]
        assert kwargs["issue_prompt"] == "Include OCP version"


class TestGetIssuePromptCommand:
    def test_get_issue_prompt_with_content(self, mock_client):
        mock_client.get_issue_prompt.return_value = {
            "prompt": "Include product version"
        }
        result = runner.invoke(app, ["get-issue-prompt", "job-1"])
        assert result.exit_code == 0
        assert "Include product version" in result.output
        mock_client.get_issue_prompt.assert_called_once_with(job_id="job-1")

    def test_get_issue_prompt_empty(self, mock_client):
        mock_client.get_issue_prompt.return_value = {"prompt": ""}
        result = runner.invoke(app, ["get-issue-prompt", "job-1"])
        assert result.exit_code == 0
        assert "No issue prompt found" in result.output
        mock_client.get_issue_prompt.assert_called_once_with(job_id="job-1")

    def test_get_issue_prompt_json(self, mock_client):
        expected = {"prompt": "Include product version"}
        mock_client.get_issue_prompt.return_value = expected
        result = runner.invoke(app, ["get-issue-prompt", "job-1", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed == expected
        mock_client.get_issue_prompt.assert_called_once_with(job_id="job-1")


class TestCreateIssueCommand:
    def test_create_github(self, mock_client):
        mock_client.create_github_issue.return_value = {
            "url": "https://github.com/org/repo/issues/99",
            "key": "",
            "title": "Bug fix",
            "comment_id": 42,
        }
        result = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "github",
                "--title",
                "Bug fix",
                "--body",
                "Details...",
            ],
        )
        assert result.exit_code == 0
        assert "github.com" in result.output or "99" in result.output

    def test_create_jira(self, mock_client):
        mock_client.create_jira_bug.return_value = {
            "url": "https://jira.example.com/browse/PROJ-456",
            "key": "PROJ-456",
            "title": "DNS timeout",
            "comment_id": 43,
        }
        result = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "jira",
                "--title",
                "DNS timeout",
                "--body",
                "Description...",
            ],
        )
        assert result.exit_code == 0
        assert "PROJ-456" in result.output

    def test_create_invalid_type(self, mock_client):
        result = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "invalid",
                "--title",
                "X",
                "--body",
                "Y",
            ],
        )
        assert result.exit_code == 1

    def test_create_github_sends_the_destination_choices(self, mock_client):
        """The command sends the repo choice and no credential."""
        mock_client.create_github_issue.return_value = {
            "url": "https://github.com/org/repo/issues/99",
            "key": "",
            "title": "Bug fix",
            "comment_id": 42,
        }
        result = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "github",
                "--title",
                "Bug fix",
                "--body",
                "Details...",
                "--github-repo-url",
                "https://github.com/org/repo",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.create_github_issue.call_args[1]
        assert kwargs["github_repo_url"] == "https://github.com/org/repo"
        for absent in _CREDENTIAL_KWARGS:
            assert absent not in kwargs

    def test_create_jira_sends_the_destination_choices(self, mock_client):
        """The command sends the Jira choices and no credential."""
        mock_client.create_jira_bug.return_value = {
            "url": "https://jira.example.com/browse/PROJ-456",
            "key": "PROJ-456",
            "title": "DNS timeout",
            "comment_id": 43,
        }
        result = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--type",
                "jira",
                "--title",
                "DNS timeout",
                "--body",
                "Description...",
                "--jira-project-key",
                "PROJ",
                "--jira-issue-type",
                "Task",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.create_jira_bug.call_args[1]
        assert kwargs["jira_project_key"] == "PROJ"
        assert kwargs["jira_issue_type"] == "Task"
        for absent in _CREDENTIAL_KWARGS:
            assert absent not in kwargs


class TestCreateChatIssueCommand:
    def test_create_chat_issue(self, mock_client):
        mock_client.create_chat_issue.return_value = {
            "url": "https://github.com/org/repo/issues/99",
            "number": 99,
            "key": "",
            "title": "Bug fix",
        }
        result = runner.invoke(
            app,
            [
                "create-chat-issue",
                "--target",
                "github",
                "--title",
                "Bug fix",
                "--body",
                "Details...",
                "--confirmation-id",
                "draft-1",
                "--confirmation-code",
                "ABC234",
            ],
        )
        assert result.exit_code == 0
        assert "#99" in result.output
        assert "github.com/org/repo/issues/99" in result.output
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

    def test_create_chat_issue_rejects_an_unknown_target(self, mock_client):
        result = runner.invoke(
            app,
            [
                "create-chat-issue",
                "--target",
                "invalid",
                "--title",
                "X",
                "--body",
                "Y",
                "--confirmation-id",
                "draft-1",
                "--confirmation-code",
                "ABC234",
            ],
        )
        assert result.exit_code == 1
        assert "--target" in result.output
        mock_client.create_chat_issue.assert_not_called()

    def test_propose_chat_issue_prints_the_draft_to_approve(self, mock_client):
        """The command files nothing: it prints the text and the next command."""
        mock_client.propose_chat_issue.return_value = {
            "confirmation_id": "draft-1",
            "confirmation_code": "ABC234",
            "title": "Bug fix",
            "body": "Details...",
        }
        result = runner.invoke(
            app,
            [
                "propose-chat-issue",
                "--target",
                "github",
                "--title",
                "Bug fix",
                "--body",
                "Details...",
            ],
        )
        assert result.exit_code == 0
        assert "draft-1" in result.output
        assert "ABC234" in result.output
        assert "Details..." in result.output
        assert "create-chat-issue" in result.output
        mock_client.create_chat_issue.assert_not_called()

    def test_the_proposed_command_can_actually_run(self, mock_client):
        """Every option `create-chat-issue` requires is in the command it prints."""
        mock_client.propose_chat_issue.return_value = {
            "confirmation_id": "draft-1",
            "confirmation_code": "ABC234",
            "title": "Bug fix",
            "body": "Details...",
        }
        result = runner.invoke(
            app,
            [
                "propose-chat-issue",
                "--target",
                "github",
                "--title",
                "Bug fix",
                "--body",
                "Details...",
                "--repo",
                "org/tests",
                "--job-id",
                "job-1",
            ],
        )
        assert result.exit_code == 0
        command = result.output.split("file it with: ", 1)[1].strip()
        for option in (
            "--target github",
            "--confirmation-id draft-1",
            "--confirmation-code ABC234",
            "--title " + shlex.quote("Bug fix"),
            "--body " + shlex.quote("Details..."),
            "--repo org/tests",
            "--job-id job-1",
        ):
            assert option in command
        # And it names the same destination the draft was proposed for.
        assert mock_client.propose_chat_issue.call_args[1]["repo"] == "org/tests"
        assert mock_client.propose_chat_issue.call_args[1]["job_id"] == "job-1"

    def test_create_chat_issue_exposes_no_token_options(self, mock_client):
        """A command that could take a token could file under a server token."""
        result = runner.invoke(app, ["create-chat-issue", "--help"])
        assert result.exit_code == 0
        assert "--github-token" not in result.output
        assert "--jira-token" not in result.output
        assert "--jira-sa-token" not in result.output


class TestOverrideClassificationCommand:
    def test_override(self, mock_client):
        mock_client.override_classification.return_value = {
            "status": "ok",
            "classification": "PRODUCT BUG",
        }
        result = runner.invoke(
            app,
            [
                "override-classification",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--classification",
                "PRODUCT BUG",
            ],
        )
        assert result.exit_code == 0
        assert "PRODUCT BUG" in result.output

    def test_override_json_mode(self, mock_client):
        mock_client.override_classification.return_value = {
            "status": "ok",
            "classification": "CODE ISSUE",
        }
        result = runner.invoke(
            app,
            [
                "--json",
                "override-classification",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--classification",
                "CODE ISSUE",
            ],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["classification"] == "CODE ISSUE"


class TestOverridePatternCommand:
    def test_override(self, mock_client):
        mock_client.override_pattern.return_value = {
            "status": "ok",
            "pattern": "REGRESSION",
        }
        result = runner.invoke(
            app,
            [
                "override-pattern",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--pattern",
                "REGRESSION",
            ],
        )
        assert result.exit_code == 0
        assert "REGRESSION" in result.output

    def test_override_json_mode(self, mock_client):
        mock_client.override_pattern.return_value = {
            "status": "ok",
            "pattern": "FLAKY",
        }
        result = runner.invoke(
            app,
            [
                "--json",
                "override-pattern",
                "job-1",
                "--test",
                "tests.TestA.test_one",
                "--pattern",
                "FLAKY",
            ],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["pattern"] == "FLAKY"


class TestStatusJsonFull:
    def test_status_json_returns_full_response(self, mock_client):
        """status --json should return full API response, not trimmed."""
        mock_client.get_result.return_value = {
            "job_id": "j1",
            "status": "completed",
            "result": {"summary": "5 failures"},
            "jenkins_url": "http://jenkins/job/1",
        }
        result = runner.invoke(app, ["--json", "status", "j1"])
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert "result" in output  # Full response, not just job_id+status
        assert "jenkins_url" in output


class TestNoVerifySSL:
    def test_no_verify_ssl_flag_accepted(self, mock_client):
        """--no-verify-ssl flag should be accepted without error."""
        mock_client.health.return_value = {"status": "healthy"}
        result = runner.invoke(app, ["--no-verify-ssl", "health"])
        assert result.exit_code == 0
        assert "healthy" in result.output

    def test_no_verify_ssl_passes_to_client(self):
        """--no-verify-ssl should cause _get_client to create client with verify_ssl=False."""
        with (
            patch.dict(
                os.environ,
                {"ROOTCOZ_SERVER": _TEST_SERVER, "ROOTCOZ_USERNAME": ""},
                clear=True,
            ),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=_TEST_SERVER),
            ),
            patch("rootcoz.cli.main.RootCozClient") as mock_cls,
        ):
            mock_instance = MagicMock()
            mock_instance.health.return_value = {"status": "healthy"}
            mock_cls.return_value = mock_instance
            result = runner.invoke(app, ["--no-verify-ssl", "health"])
            assert result.exit_code == 0
            mock_cls.assert_called_once_with(
                server_url=_TEST_SERVER, username="", verify_ssl=False, api_key=""
            )

    def test_without_no_verify_ssl_flag(self):
        """Without --no-verify-ssl, client should be created with verify_ssl=True."""
        with (
            patch("rootcoz.cli.main._state", {}),
            patch.dict(
                os.environ,
                {"ROOTCOZ_SERVER": _TEST_SERVER, "ROOTCOZ_USERNAME": ""},
                clear=True,
            ),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=_TEST_SERVER),
            ),
            patch("rootcoz.cli.main.RootCozClient") as mock_cls,
        ):
            mock_instance = MagicMock()
            mock_instance.health.return_value = {"status": "healthy"}
            mock_cls.return_value = mock_instance
            result = runner.invoke(app, ["health"])
            assert result.exit_code == 0
            mock_cls.assert_called_once_with(
                server_url=_TEST_SERVER, username="", verify_ssl=True, api_key=""
            )

    def test_no_verify_ssl_env_var(self):
        """ROOTCOZ_NO_VERIFY_SSL env var should enable SSL skip."""
        with (
            patch.dict(
                os.environ,
                {
                    "ROOTCOZ_SERVER": _TEST_SERVER,
                    "ROOTCOZ_NO_VERIFY_SSL": "true",
                    "ROOTCOZ_USERNAME": "",
                },
                clear=True,
            ),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=_TEST_SERVER),
            ),
            patch("rootcoz.cli.main.RootCozClient") as mock_cls,
        ):
            mock_instance = MagicMock()
            mock_instance.health.return_value = {"status": "healthy"}
            mock_cls.return_value = mock_instance
            result = runner.invoke(app, ["health"])
            assert result.exit_code == 0
            mock_cls.assert_called_once_with(
                server_url=_TEST_SERVER, username="", verify_ssl=False, api_key=""
            )


class TestConfigCompletion:
    def test_completion_zsh(self):
        result = runner.invoke(app, ["config", "completion", "zsh"])
        assert result.exit_code == 0
        assert "~/.zshrc" in result.output
        assert "--show-completion" in result.output

    def test_completion_bash(self):
        result = runner.invoke(app, ["config", "completion", "bash"])
        assert result.exit_code == 0
        assert "~/.bashrc" in result.output
        assert "--show-completion" in result.output

    def test_completion_default_is_zsh(self):
        result = runner.invoke(app, ["config", "completion"])
        assert result.exit_code == 0
        assert "~/.zshrc" in result.output

    def test_completion_unsupported_shell(self):
        result = runner.invoke(app, ["config", "completion", "fish"])
        assert result.exit_code == 1
        assert "Unsupported shell" in result.output


class TestJsonPerCommand:
    def test_json_flag_after_subcommand(self, mock_client):
        """--json should work when placed after the subcommand."""
        mock_client.health.return_value = {"status": "healthy"}
        result = runner.invoke(app, ["health", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["status"] == "healthy"

    def test_json_flag_after_nested_subcommand(self, mock_client):
        """--json should work after a nested subcommand like 'results list'."""
        mock_client.list_results.return_value = [
            {
                "job_id": "abc-123",
                "status": "completed",
                "jenkins_url": "https://jenkins.example.com/job/test/1/",
                "created_at": "2026-03-18",
            },
        ]
        result = runner.invoke(app, ["results", "list", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert isinstance(parsed, list)
        assert parsed[0]["job_id"] == "abc-123"


class TestAnalyzeConfigDefaults:
    """Config file values are used as defaults when CLI flags are not provided."""

    _ANALYZE_RESPONSE: ClassVar[dict] = {"status": "queued", "job_id": "j1"}

    _FULL_CONFIG = ServerConfig(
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
        # jira_project_key is a destination choice and stays a config field;
        # a tracker credential never is one (the account token is read by the
        # server), and no analyze payload carries either.
        jira_project_key="CFG",
        jira_max_results=40,
        enable_jira=True,
        github_token=_FAKE_GITHUB_TOKEN,
    )

    def _invoke_analyze(self, cli_args: list[str], cfg: ServerConfig | None = None):
        """Invoke the analyze command with the given config and CLI args."""
        config = cfg or self._FULL_CONFIG
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=config,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(app, cli_args)
            return result, client

    def test_config_string_fields_used_as_defaults(self):
        """String config fields are sent when CLI flags are absent."""
        result, client = self._invoke_analyze(
            ["analyze", "--job-name", "my-job", "--build-number", "1"]
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["jenkins_url"] == "https://jenkins.cfg.local"
        assert kwargs["jenkins_user"] == "cfg-jenkins-user"
        assert kwargs["jenkins_password"] == _FAKE_JENKINS_PASSWORD
        assert kwargs["tests_repo_url"] == "https://github.com/cfg/tests"
        assert kwargs["ai_provider"] == "gemini"
        assert kwargs["ai_model"] == "2.5-pro"
        assert kwargs["jira_project_key"] == "CFG"
        assert kwargs["github_token"] == _FAKE_GITHUB_TOKEN
        # Jira credentials are Server Settings only — never request fields.
        for absent in (
            "jira_email",
            "jira_api_token",
            "jira_pat",
            "jira_oauth_access_token",
        ):
            assert absent not in kwargs

    def test_config_integer_fields_used_as_defaults(self):
        """Integer config fields are sent when CLI flags are absent."""
        result, client = self._invoke_analyze(
            ["analyze", "--job-name", "my-job", "--build-number", "1"]
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["ai_call_timeout"] == 20
        assert kwargs["max_concurrent_ai_calls"] == 5
        assert kwargs["jira_max_results"] == 40
        assert kwargs["jenkins_timeout"] == 45

    def test_config_boolean_fields_used_as_defaults(self):
        """Boolean config fields are sent when CLI flags are absent."""
        result, client = self._invoke_analyze(
            ["analyze", "--job-name", "my-job", "--build-number", "1"]
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["enable_jira"] is True
        assert kwargs["jenkins_ssl_verify"] is False

    def test_cli_flags_override_config_string_fields(self):
        """CLI flags take precedence over config values."""
        result, client = self._invoke_analyze(
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--provider",
                "claude",
                "--model",
                "opus-4",
                "--jenkins-url",
                "https://jenkins.cli.local",
                "--github-token",
                _FAKE_GITHUB_CLI_OVERRIDE,
            ]
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["ai_provider"] == "claude"
        assert kwargs["ai_model"] == "opus-4"
        assert kwargs["jenkins_url"] == "https://jenkins.cli.local"
        assert kwargs["github_token"] == _FAKE_GITHUB_CLI_OVERRIDE
        # Non-overridden fields still come from config.
        assert kwargs["jenkins_user"] == "cfg-jenkins-user"

    def test_cli_flags_override_config_int_fields(self):
        """CLI int flags override config int values."""
        result, client = self._invoke_analyze(
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--ai-call-timeout",
                "99",
                "--jira-max-results",
                "5",
            ]
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["ai_call_timeout"] == 99
        assert kwargs["jira_max_results"] == 5

    def test_cli_flags_override_config_bool_fields(self):
        """CLI boolean flags override config boolean values."""
        result, client = self._invoke_analyze(
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--jenkins-ssl-verify",
            ]
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["jenkins_ssl_verify"] is True

    def test_no_config_means_no_defaults(self):
        """When no config is available, analyze sends only CLI-provided fields."""
        cfg = ServerConfig(url="http://localhost:8000")
        result, client = self._invoke_analyze(
            ["analyze", "--job-name", "my-job", "--build-number", "1"], cfg=cfg
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert "jenkins_url" not in kwargs
        assert "ai_provider" not in kwargs
        assert "enable_jira" not in kwargs
        assert "github_token" not in kwargs

    def test_config_wait_for_completion_used_as_default(self):
        """wait_for_completion from config is sent when CLI flag is absent."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            wait_for_completion=True,
        )
        result, client = self._invoke_analyze(
            ["analyze", "--job-name", "my-job", "--build-number", "1"], cfg=cfg
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["wait_for_completion"] is True

    def test_config_poll_interval_used_as_default(self):
        """poll_interval_minutes from config is sent when CLI flag is absent."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            poll_interval_minutes=7,
        )
        result, client = self._invoke_analyze(
            ["analyze", "--job-name", "my-job", "--build-number", "1"], cfg=cfg
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["poll_interval_minutes"] == 7

    def test_config_max_wait_used_as_default(self):
        """max_wait_minutes from config is sent when CLI flag is absent."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            max_wait_minutes=90,
        )
        result, client = self._invoke_analyze(
            ["analyze", "--job-name", "my-job", "--build-number", "1"], cfg=cfg
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["max_wait_minutes"] == 90

    def test_config_labels_used_as_default(self):
        """labels from config are sent when --label is absent."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            labels="Nightly,CNV",
        )
        result, client = self._invoke_analyze(
            ["analyze", "--job-name", "my-job", "--build-number", "1"], cfg=cfg
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["labels"] == ["Nightly", "CNV"]

    def test_cli_label_overrides_config_labels(self):
        """CLI --label replaces config labels (does not merge)."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            labels="Nightly,CNV",
        )
        result, client = self._invoke_analyze(
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--label",
                "OnlyCLI",
            ],
            cfg=cfg,
        )
        assert result.exit_code == 0
        kwargs = client.analyze.call_args[1]
        assert kwargs["labels"] == ["OnlyCLI"]


class TestAnalyzePeerFlags:
    """Tests for --peers and --peer-analysis-max-rounds CLI flags."""

    _ANALYZE_RESPONSE: ClassVar[dict] = {"status": "queued", "job_id": "j1"}

    def test_peers_flag_parsed_and_sent(self, mock_client):
        """--peers should parse and send peer_ai_configs list in request body."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--peers",
                "cursor:gpt-5.4-xhigh,gemini:gemini-2.5-pro",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["peer_ai_configs"] == [
            {"ai_provider": "cursor", "ai_model": "gpt-5.4-xhigh"},
            {"ai_provider": "gemini", "ai_model": "gemini-2.5-pro"},
        ]

    def test_peers_flag_invalid_format_exits(self, mock_client):
        """--peers with invalid format should print error and exit 1."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--peers",
                "invalid-no-colon",
            ],
        )
        assert result.exit_code == 1
        assert "invalid" in result.output.lower() or "Error" in result.output

    def test_peer_analysis_max_rounds_sent(self, mock_client):
        """--peer-analysis-max-rounds should send peer_analysis_max_rounds in body."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--peers",
                "cursor:gpt-5,gemini:2.5-pro",
                "--peer-analysis-max-rounds",
                "5",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["peer_analysis_max_rounds"] == 5

    def test_no_peers_flag_omits_peer_ai_configs(self, mock_client):
        """When --peers is not given and config has no peers, peer_ai_configs is not sent."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert "peer_ai_configs" not in kwargs

    def test_whitespace_only_peers_config_omits_peer_ai_configs(self):
        """Whitespace-only config peers should be treated as 'unset', not 'disable'."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            peers="   ",
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
            assert result.exit_code == 0
            kwargs = client.analyze.call_args[1]
            assert "peer_ai_configs" not in kwargs

    def test_peers_from_config_used_as_default(self):
        """Config peers should be used when --peers is not given on CLI."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            peers="cursor:gpt-5,gemini:2.5-pro",
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
            assert result.exit_code == 0
            kwargs = client.analyze.call_args[1]
            assert kwargs["peer_ai_configs"] == [
                {"ai_provider": "cursor", "ai_model": "gpt-5"},
                {"ai_provider": "gemini", "ai_model": "2.5-pro"},
            ]

    def test_cli_peers_overrides_config_peers(self):
        """CLI --peers should override config peers value."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            peers="cursor:gpt-5,gemini:2.5-pro",
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(
                app,
                [
                    "analyze",
                    "--job-name",
                    "my-job",
                    "--build-number",
                    "1",
                    "--peers",
                    "claude:opus-4",
                ],
            )
            assert result.exit_code == 0
            kwargs = client.analyze.call_args[1]
            assert kwargs["peer_ai_configs"] == [
                {"ai_provider": "claude", "ai_model": "opus-4"},
            ]

    def test_whitespace_only_cli_peers_falls_through_to_config(self):
        """CLI --peers with only whitespace should fall through to config default."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            peers="cursor:gpt-5,gemini:2.5-pro",
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(
                app,
                [
                    "analyze",
                    "--job-name",
                    "my-job",
                    "--build-number",
                    "1",
                    "--peers",
                    "   ",
                ],
            )
            assert result.exit_code == 0
            kwargs = client.analyze.call_args[1]
            # Whitespace-only --peers should not block config fallback
            assert kwargs["peer_ai_configs"] == [
                {"ai_provider": "cursor", "ai_model": "gpt-5"},
                {"ai_provider": "gemini", "ai_model": "2.5-pro"},
            ]

    def test_peer_analysis_max_rounds_from_config(self):
        """Config peer_analysis_max_rounds should be used when CLI flag is absent."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            peer_analysis_max_rounds=7,
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
            assert result.exit_code == 0
            kwargs = client.analyze.call_args[1]
            assert kwargs["peer_analysis_max_rounds"] == 7

    def test_peer_analysis_max_rounds_cli_too_low(self, mock_client):
        """--peer-analysis-max-rounds below 1 should exit with error."""
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--peer-analysis-max-rounds",
                "0",
            ],
        )
        assert result.exit_code == 1
        assert "must be between 1 and 10" in result.output

    def test_peer_analysis_max_rounds_cli_too_high(self, mock_client):
        """--peer-analysis-max-rounds above 10 should exit with error."""
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--peer-analysis-max-rounds",
                "11",
            ],
        )
        assert result.exit_code == 1
        assert "must be between 1 and 10" in result.output

    def test_peer_analysis_max_rounds_config_too_low(self):
        """Config peer_analysis_max_rounds below 1 should exit with error."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            peer_analysis_max_rounds=-1,
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
            assert result.exit_code == 1
            assert "must be between 1 and 10" in result.output

    def test_peer_analysis_max_rounds_config_too_high(self):
        """Config peer_analysis_max_rounds above 10 should exit with error."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            peer_analysis_max_rounds=11,
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
            assert result.exit_code == 1
            assert "must be between 1 and 10" in result.output


class TestAnalyzeProwCommand:
    """Tests for analyze --source prow."""

    _PROW_BASE: ClassVar[list[str]] = ["analyze", "--source", "prow"]

    def test_analyze_prow_basic(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "prow-1",
            "result_url": "/results/prow-1",
        }
        result = runner.invoke(
            app,
            [
                *self._PROW_BASE,
                "--job-name",
                "periodic-ci-e2e-aws",
                "--build-number",
                "1234567890",
            ],
        )
        assert result.exit_code == 0
        assert "prow-1" in result.output
        mock_client.analyze.assert_called_once()
        call_kwargs = mock_client.analyze.call_args[1]
        assert call_kwargs["type"] == "prow"
        assert call_kwargs["prow_job_name"] == "periodic-ci-e2e-aws"
        assert call_kwargs["build_id"] == "1234567890"

    def test_analyze_prow_with_name(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "prow-2",
            "result_url": "/results/prow-2",
        }
        result = runner.invoke(
            app,
            [
                *self._PROW_BASE,
                "--job-name",
                "my-job",
                "--build-number",
                "42",
                "--name",
                "my-prow-analysis",
            ],
        )
        assert result.exit_code == 0
        call_kwargs = mock_client.analyze.call_args[1]
        assert call_kwargs["name"] == "my-prow-analysis"

    def test_analyze_prow_with_custom_url_and_bucket(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "prow-3",
            "result_url": "/results/prow-3",
        }
        result = runner.invoke(
            app,
            [
                *self._PROW_BASE,
                "--job-name",
                "my-job",
                "--build-number",
                "42",
                "--prow-url",
                "https://prow.custom.org",
                "--gcs-bucket",
                "custom-bucket",
            ],
        )
        assert result.exit_code == 0
        call_kwargs = mock_client.analyze.call_args[1]
        assert call_kwargs["prow_url"] == "https://prow.custom.org"
        assert call_kwargs["gcs_bucket"] == "custom-bucket"

    def test_analyze_prow_gcs_prefix_cli_only_not_config(self, mock_client):
        """gcs_prefix is per-request only; only the CLI flag is sent."""
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "prow-prefix",
            "result_url": "/results/prow-prefix",
        }
        cfg = ServerConfig(
            url=_TEST_SERVER,
            prow_url="https://prow.example.org",
            gcs_bucket="prow-artifacts",
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client", return_value=mock_client),
            patch.dict(os.environ, {}, clear=True),
        ):
            result = runner.invoke(
                app,
                [
                    *self._PROW_BASE,
                    "--job-name",
                    "my-job",
                    "--build-number",
                    "42",
                ],
            )
        assert result.exit_code == 0
        call_kwargs = mock_client.analyze.call_args[1]
        assert "gcs_prefix" not in call_kwargs
        assert call_kwargs["prow_url"] == "https://prow.example.org"
        assert call_kwargs["gcs_bucket"] == "prow-artifacts"

        result = runner.invoke(
            app,
            [
                *self._PROW_BASE,
                "--job-name",
                "my-job",
                "--build-number",
                "42",
                "--gcs-prefix",
                "pr-logs/pull/org_repo/99/my-job/42",
            ],
        )
        assert result.exit_code == 0
        call_kwargs = mock_client.analyze.call_args[1]
        assert call_kwargs["gcs_prefix"] == "pr-logs/pull/org_repo/99/my-job/42"

    def test_analyze_prow_with_provider_and_model(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "prow-4",
            "result_url": "/results/prow-4",
        }
        result = runner.invoke(
            app,
            [
                *self._PROW_BASE,
                "--job-name",
                "my-job",
                "--build-number",
                "42",
                "--provider",
                "gemini",
                "--model",
                "gemini-2.5-pro",
            ],
        )
        assert result.exit_code == 0
        call_kwargs = mock_client.analyze.call_args[1]
        assert call_kwargs.get("ai_provider") == "gemini"
        assert call_kwargs.get("ai_model") == "gemini-2.5-pro"

    def test_analyze_prow_json_output(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "prow-5",
        }
        result = runner.invoke(
            app,
            [
                *self._PROW_BASE,
                "--job-name",
                "my-job",
                "--build-number",
                "42",
                "--json",
            ],
        )
        assert result.exit_code == 0
        import json

        output = json.loads(result.output)
        assert output["job_id"] == "prow-5"

    def test_analyze_prow_with_tags(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "prow-6",
            "result_url": "/results/prow-6",
        }
        result = runner.invoke(
            app,
            [
                *self._PROW_BASE,
                "--job-name",
                "my-job",
                "--build-number",
                "42",
                "--tag",
                "nightly",
                "--tag",
                "regression",
            ],
        )
        assert result.exit_code == 0
        call_kwargs = mock_client.analyze.call_args[1]
        assert "nightly" in call_kwargs.get("tags", [])
        assert "regression" in call_kwargs.get("tags", [])

    def test_analyze_prow_with_labels(self, mock_client):
        mock_client.analyze.return_value = {
            "status": "queued",
            "job_id": "prow-labels",
            "result_url": "/results/prow-labels",
        }
        result = runner.invoke(
            app,
            [
                *self._PROW_BASE,
                "--job-name",
                "my-job",
                "--build-number",
                "42",
                "--label",
                "Nightly",
                "--label",
                "CNV",
                "--tag",
                "regression",
            ],
        )
        assert result.exit_code == 0
        call_kwargs = mock_client.analyze.call_args[1]
        assert call_kwargs.get("labels") == ["Nightly", "CNV"]
        assert "regression" in call_kwargs.get("tags", [])

    def test_analyze_prow_missing_job_name(self, mock_client):
        result = runner.invoke(
            app,
            [*self._PROW_BASE, "--build-number", "42"],
        )
        assert result.exit_code == 1
        assert "--job-name is required" in result.output

    def test_analyze_prow_missing_build_number(self, mock_client):
        result = runner.invoke(
            app,
            [*self._PROW_BASE, "--job-name", "my-job"],
        )
        assert result.exit_code == 1
        assert "--build-number is required" in result.output


class TestAnalyzeSourceFlag:
    """Tests for the unified analyze command with --source flag."""

    _ANALYZE_RESPONSE: ClassVar[dict] = {"status": "queued", "job_id": "j1"}

    def test_analyze_source_jenkins_works(self, mock_client):
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "jenkins",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
            ],
        )
        assert result.exit_code == 0
        assert "j1" in result.output
        mock_client.analyze.assert_called_once()

    def test_analyze_source_file_works(self, mock_client, tmp_path):
        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.analyze_file.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            ["analyze", "--source", "file", "--file", str(xml_file)],
        )
        assert result.exit_code == 0
        assert "j1" in result.output
        mock_client.analyze_file.assert_called_once()
        kwargs = mock_client.analyze_file.call_args
        assert kwargs[0][0] == "<testsuites/>"

    def test_analyze_source_file_forwards_job_name(self, mock_client, tmp_path):
        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.analyze_file.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "file",
                "--file",
                str(xml_file),
                "--job-name",
                "my-junit-suite",
            ],
        )
        assert result.exit_code == 0
        assert mock_client.analyze_file.call_args.kwargs["job_name"] == "my-junit-suite"

    def test_submit_source_file_forwards_job_name(self, mock_client, tmp_path):
        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.submit_file.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "submit",
                "--source",
                "file",
                "--file",
                str(xml_file),
                "--job-name",
                "my-junit-suite",
            ],
        )
        assert result.exit_code == 0
        assert mock_client.submit_file.call_args.kwargs["job_name"] == "my-junit-suite"

    def test_analyze_source_file_rejects_hostile_job_name(self, mock_client, tmp_path):
        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "file",
                "--file",
                str(xml_file),
                "--job-name",
                "../evil",
            ],
        )
        assert result.exit_code == 1
        assert "invalid job name" in result.output
        mock_client.analyze_file.assert_not_called()

    def test_analyze_source_file_without_file_errors(self, mock_client):
        result = runner.invoke(
            app,
            ["analyze", "--source", "file"],
        )
        assert result.exit_code == 1
        assert "--file" in result.output

    def test_analyze_source_jenkins_without_job_name_errors(self, mock_client):
        result = runner.invoke(
            app,
            ["analyze", "--source", "jenkins", "--build-number", "1"],
        )
        assert result.exit_code == 1
        assert "--job-name" in result.output

    def test_analyze_source_jenkins_without_build_number_errors(self, mock_client):
        result = runner.invoke(
            app,
            ["analyze", "--source", "jenkins", "--job-name", "my-job"],
        )
        assert result.exit_code == 1

    def test_analyze_source_raw_works(self, mock_client):
        """Regression for #298: raw is selectable and carries failure entries."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "raw",
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
            ],
        )
        assert result.exit_code == 0
        assert "j1" in result.output
        kwargs = mock_client.analyze.call_args.kwargs
        assert kwargs["type"] == "raw"
        assert kwargs["failures"] == [{"test_name": "t.Foo", "error_message": "boom"}]

    def test_analyze_source_raw_forwards_job_name(self, mock_client):
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "raw",
                "--job-name",
                "my-raw-job",
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
            ],
        )
        assert result.exit_code == 0
        assert mock_client.analyze.call_args.kwargs["job_name"] == "my-raw-job"
        assert mock_client.analyze.call_args.kwargs["type"] == "raw"

    def test_submit_source_raw_forwards_job_name(self, mock_client):
        mock_client.submit.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "submit",
                "--source",
                "raw",
                "--job-name",
                "my-raw-job",
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
            ],
        )
        assert result.exit_code == 0
        assert mock_client.submit.call_args.kwargs["job_name"] == "my-raw-job"
        assert mock_client.submit.call_args.kwargs["type"] == "raw"

    def test_analyze_source_raw_rejects_hostile_job_name(self, mock_client):
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "raw",
                "--job-name",
                "../bad",
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
            ],
        )
        assert result.exit_code == 1
        assert "invalid job name" in result.output
        assert "../bad" not in result.output
        mock_client.analyze.assert_not_called()

    @pytest.mark.parametrize("blank_name", ["", "   "])
    def test_analyze_source_raw_rejects_blank_job_name(
        self, mock_client, blank_name: str
    ):
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "raw",
                "--job-name",
                blank_name,
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
            ],
        )
        assert result.exit_code == 1
        assert "invalid job name" in result.output
        mock_client.analyze.assert_not_called()

    def test_analyze_source_raw_accepts_passed_and_skipped_tests(self, mock_client):
        """Regression for #298: --passed-tests/--skipped-tests are reachable on raw."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "raw",
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
                "--passed-tests",
                '[{"test_name": "t.Bar", "duration": 0.1, "status": "passed"}]',
                "--skipped-tests",
                '[{"test_name": "t.Baz", "duration": 0.0, "status": "skipped"}]',
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args.kwargs
        assert kwargs["passed_tests"][0]["test_name"] == "t.Bar"
        assert kwargs["skipped_tests"][0]["test_name"] == "t.Baz"

    def test_analyze_source_raw_without_any_test_list_errors(self, mock_client):
        result = runner.invoke(app, ["analyze", "--source", "raw"])
        assert result.exit_code == 1
        assert "--failures" in result.output
        mock_client.analyze.assert_not_called()

    def test_analyze_source_raw_with_passed_tests_only_works(self, mock_client):
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "raw",
                "--passed-tests",
                '[{"test_name": "t.Bar", "status": "passed"}]',
            ],
        )
        assert result.exit_code == 0
        assert mock_client.analyze.call_args.kwargs["type"] == "raw"

    def test_analyze_source_raw_bad_json_errors(self, mock_client):
        result = runner.invoke(
            app, ["analyze", "--source", "raw", "--failures", "not-json"]
        )
        assert result.exit_code == 1
        assert "--failures must be valid JSON" in result.output

    def test_analyze_source_raw_strips_jenkins_and_prow_fields(self, mock_client):
        """raw must not carry source-specific fields the model rejects."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "raw",
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
                "--jenkins-url",
                "https://jenkins.example",
                "--prow-url",
                "https://prow.example",
                "--gcs-bucket",
                "some-bucket",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args.kwargs
        assert "jenkins_url" not in kwargs
        assert "prow_url" not in kwargs
        assert "gcs_bucket" not in kwargs

    def test_submit_source_raw_works(self, mock_client):
        """submit shares the analyze command; raw must work there too."""
        mock_client.submit.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "submit",
                "--source",
                "raw",
                "--failures",
                '[{"test_name": "t.Foo", "error_message": "boom"}]',
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.submit.call_args.kwargs
        assert kwargs["type"] == "raw"

    def test_analyze_source_prow_keeps_get_job_artifacts(self, mock_client):
        """Regression: Prow honours --get-job-artifacts; only file/raw strip it."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--source",
                "prow",
                "--job-name",
                "some-job",
                "--build-number",
                "42",
                "--no-get-job-artifacts",
            ],
        )
        assert result.exit_code == 0
        assert mock_client.analyze.call_args.kwargs["get_job_artifacts"] is False

    def test_analyze_source_file_strips_get_job_artifacts(self, mock_client, tmp_path):
        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.analyze_file.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            ["analyze", "--source", "file", "--file", str(xml_file)],
        )
        assert result.exit_code == 0
        assert "get_job_artifacts" not in mock_client.analyze_file.call_args.kwargs

    def test_analyze_failures_help_uses_error_message(self, mock_client):
        """Regression: FailedTest's field is error_message, not error.

        mock_client stubs the server resolution. Without it the group callback
        calls _resolve_server, which exits before help renders when no server
        is configured, so this test passed only on machines that happened to
        have a rootcoz config.toml.
        """
        result = runner.invoke(app, ["analyze", "--help"])
        assert '"error_message"' in result.output

    def test_analyze_source_mentions_raw_in_help(self, mock_client):
        result = runner.invoke(app, ["analyze", "--help"])
        assert "raw" in result.output
        assert "--build-number" in result.output

    def test_analyze_source_file_missing_file_errors(self, mock_client):
        result = runner.invoke(
            app,
            ["analyze", "--source", "file", "--file", "/nonexistent.xml"],
        )
        assert result.exit_code == 1
        assert "not found" in result.output.lower()

    def test_analyze_invalid_source_errors(self, mock_client):
        result = runner.invoke(
            app,
            ["analyze", "--source", "invalid"],
        )
        assert result.exit_code == 1
        assert "--source" in result.output

    def test_analyze_source_file_json_output(self, mock_client, tmp_path):
        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.analyze_file.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            ["--json", "analyze", "--source", "file", "--file", str(xml_file)],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["job_id"] == "j1"

    def test_analyze_default_source_is_jenkins(self, mock_client):
        """When --source is omitted, it defaults to jenkins."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            ["analyze", "--job-name", "my-job", "--build-number", "1"],
        )
        assert result.exit_code == 0
        mock_client.analyze.assert_called_once()


class TestAnalyzeAdditionalReposFlags:
    """Tests for --additional-repos CLI flag."""

    _ANALYZE_RESPONSE: ClassVar[dict] = {"status": "queued", "job_id": "j1"}

    def test_additional_repos_flag_parsed_and_sent(self, mock_client):
        """--additional-repos should parse and send additional_repos list."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--additional-repos",
                "infra:https://github.com/org/infra,product:https://github.com/org/product",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["additional_repos"] == [
            {"name": "infra", "url": "https://github.com/org/infra", "ref": ""},
            {"name": "product", "url": "https://github.com/org/product", "ref": ""},
        ]

    def test_additional_repos_flag_invalid_format_exits(self, mock_client):
        """--additional-repos with invalid format should print error and exit 1."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--additional-repos",
                "invalid-no-colon",
            ],
        )
        assert result.exit_code == 1
        assert "Error" in result.output

    def test_no_additional_repos_flag_omits_field(self, mock_client):
        """When --additional-repos is not given, additional_repos is not sent."""
        mock_client.analyze.return_value = self._ANALYZE_RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert "additional_repos" not in kwargs

    def test_additional_repos_from_config(self):
        """Config additional_repos should be used when CLI flag is absent."""
        cfg = ServerConfig(
            url="http://localhost:8000",
            additional_repos="infra:https://github.com/org/infra",
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main._get_client") as mock_client_fn,
            patch.dict(os.environ, {}, clear=True),
        ):
            client = MagicMock()
            client.analyze.return_value = self._ANALYZE_RESPONSE
            mock_client_fn.return_value = client
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
            assert result.exit_code == 0
            kwargs = client.analyze.call_args[1]
            assert kwargs["additional_repos"] == [
                {"name": "infra", "url": "https://github.com/org/infra", "ref": ""},
            ]


class TestAnalyzeWaitFlags:
    """Tests for --wait/--no-wait, --poll-interval, --max-wait CLI flags."""

    def test_wait_flag(self, mock_client):
        """--wait should send wait_for_completion=True."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        result = runner.invoke(
            app,
            ["analyze", "--job-name", "my-job", "--build-number", "1", "--wait"],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["wait_for_completion"] is True

    def test_no_wait_flag(self, mock_client):
        """--no-wait should send wait_for_completion=False."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        result = runner.invoke(
            app,
            ["analyze", "--job-name", "my-job", "--build-number", "1", "--no-wait"],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["wait_for_completion"] is False

    def test_poll_interval_flag(self, mock_client):
        """--poll-interval should send poll_interval_minutes."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--poll-interval",
                "5",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["poll_interval_minutes"] == 5

    def test_max_wait_flag(self, mock_client):
        """--max-wait should send max_wait_minutes."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--max-wait",
                "30",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["max_wait_minutes"] == 30

    def test_wait_omitted_not_in_extras(self, mock_client):
        """When --wait/--no-wait is not given, wait_for_completion is not sent."""
        mock_client.analyze.return_value = {"status": "queued", "job_id": "j1"}
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            result = runner.invoke(
                app,
                ["analyze", "--job-name", "my-job", "--build-number", "1"],
            )
        assert result.exit_code == 0
        kwargs = mock_client.analyze.call_args[1]
        assert "wait_for_completion" not in kwargs


class TestValidateTokenCommand:
    def test_validate_token_valid(self, mock_client):
        mock_client.validate_token.return_value = {
            "valid": True,
            "username": "testuser",
            "message": "Authenticated as testuser",
        }
        result = runner.invoke(
            app, ["validate-token", "github", "--token", _FAKE_GITHUB_TEST_TOKEN]
        )
        assert result.exit_code == 0
        assert "Valid" in result.output
        mock_client.validate_token.assert_called_once_with(
            token_type="github",
            token=_FAKE_GITHUB_TEST_TOKEN,
            email="",
        )

    def test_validate_token_invalid(self, mock_client):
        mock_client.validate_token.return_value = {
            "valid": False,
            "username": "",
            "message": "Invalid token (HTTP 401)",
        }
        result = runner.invoke(app, ["validate-token", "github", "--token", "bad"])
        assert result.exit_code == 1
        assert "Invalid" in result.output

    def test_validate_token_json(self, mock_client):
        mock_client.validate_token.return_value = {
            "valid": True,
            "username": "testuser",
            "message": "Authenticated as testuser",
        }
        result = runner.invoke(
            app,
            ["--json", "validate-token", "github", "--token", _FAKE_GITHUB_TEST_TOKEN],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["valid"] is True

    def test_validate_token_with_email(self, mock_client):
        mock_client.validate_token.return_value = {
            "valid": True,
            "username": "User",
            "message": "Authenticated as User",
        }
        result = runner.invoke(
            app,
            [
                "validate-token",
                "jira",
                "--token",
                _FAKE_JIRA_CLI_TOKEN,
                "--email",
                "user@example.com",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.validate_token.call_args[1]
        assert kwargs["token_type"] == "jira"
        assert kwargs["token"] == _FAKE_JIRA_CLI_TOKEN
        assert kwargs["email"] == "user@example.com"


class TestJiraProjectsCommand:
    def test_jira_projects(self, mock_client):
        mock_client.jira_projects.return_value = [
            {"key": "PROJ", "name": "My Project"},
        ]
        result = runner.invoke(app, ["jira-projects"])
        assert result.exit_code == 0
        assert "PROJ" in result.output

    def test_credential_flags_are_gone(self, mock_client):
        """A removed credential flag fails loudly instead of being ignored."""
        for flag in ("--github-token", "--jira-token", "--jira-email"):
            result = runner.invoke(
                app,
                [
                    "create-issue",
                    "job-1",
                    "--test",
                    "t",
                    "--type",
                    "github",
                    "--title",
                    "T",
                    "--body",
                    "B",
                    flag,
                    "x",
                ],
            )
            assert result.exit_code == 2, (flag, result.output)
            assert "no such option" in result.output.lower()
        result = runner.invoke(
            app, ["jira-projects", "--jira-sa-token", "ATST-cli-token"]
        )
        assert result.exit_code == 2
        assert "no such option" in result.output.lower()

    def test_jira_projects_json(self, mock_client):
        mock_client.jira_projects.return_value = [
            {"key": "PROJ", "name": "My Project"},
        ]
        result = runner.invoke(app, ["--json", "jira-projects"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]["key"] == "PROJ"

    def test_jira_projects_empty(self, mock_client):
        mock_client.jira_projects.return_value = []
        result = runner.invoke(app, ["jira-projects"])
        assert result.exit_code == 0


class TestJiraSecurityLevelsCommand:
    def test_jira_security_levels(self, mock_client):
        mock_client.jira_security_levels.return_value = [
            {"id": "10", "name": "Internal", "description": "Internal only"},
        ]
        result = runner.invoke(app, ["jira-security-levels", "PROJ"])
        assert result.exit_code == 0
        assert "Internal" in result.output

    def test_jira_security_levels_json(self, mock_client):
        mock_client.jira_security_levels.return_value = [
            {"id": "10", "name": "Internal", "description": "Internal only"},
        ]
        result = runner.invoke(app, ["--json", "jira-security-levels", "PROJ"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]["name"] == "Internal"

    def test_jira_security_levels_empty(self, mock_client):
        mock_client.jira_security_levels.return_value = []
        result = runner.invoke(app, ["jira-security-levels", "PROJ"])
        assert result.exit_code == 0
        assert "No security levels found" in result.output


class TestReAnalyzeCommand:
    def test_re_analyze(self, mock_client):
        mock_client.re_analyze.return_value = {
            "status": "queued",
            "job_id": "new-1",
            "result_url": "/results/new-1",
        }
        result = runner.invoke(app, ["re-analyze", "old-job-1"])
        assert result.exit_code == 0
        assert "new-1" in result.output
        assert "queued" in result.output.lower()
        mock_client.re_analyze.assert_called_once_with("old-job-1")

    def test_re_analyze_json(self, mock_client):
        mock_client.re_analyze.return_value = {
            "status": "queued",
            "job_id": "new-1",
            "result_url": "/results/new-1",
        }
        result = runner.invoke(app, ["--json", "re-analyze", "old-job-1"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["status"] == "queued"
        assert parsed["job_id"] == "new-1"

    def test_re_analyze_error(self, mock_client):
        mock_client.re_analyze.side_effect = RootCozError(
            status_code=404, detail="Job not found"
        )
        result = runner.invoke(app, ["re-analyze", "nonexistent"])
        assert result.exit_code != 0
        assert "404" in result.output or "not found" in result.output.lower()


class TestFailureCommands:
    def test_failure_show(self, mock_client):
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
            },
            "child_job_name": "",
            "child_build_number": 0,
        }
        result = runner.invoke(app, ["failure", "show", "uuid-1"])
        assert result.exit_code == 0
        assert "job-1" in result.output
        assert "tests.TestFoo.test_bar" in result.output
        mock_client.get_failure.assert_called_once_with("uuid-1")

    def test_failure_show_json(self, mock_client):
        mock_client.get_failure.return_value = {
            "job_id": "job-1",
            "failure": {"id": "uuid-1", "test_name": "test_x"},
        }
        result = runner.invoke(app, ["--json", "failure", "show", "uuid-1"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["job_id"] == "job-1"

    def test_failure_show_renders_peer_debate_diagnostics(self, mock_client):
        """#569: peer failure causes and turn warnings reach the CLI, one line each."""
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
                            "details": "looks right",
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
        result = runner.invoke(app, ["failure", "show", "uuid-1"])
        assert result.exit_code == 0
        assert "Peer Debate:" in result.output
        assert "Agrees" in result.output
        assert "Turn warning" in result.output
        assert "Warning: 503 Service Unavailable" in result.output
        assert "Failed" in result.output
        assert "Error: HTTP 503: upstream refused second line" in result.output
        assert "\x1b" not in result.output

    def test_failure_show_json_exposes_peer_diagnostics(self, mock_client):
        peer_debate = {
            "consensus_reached": True,
            "rounds_used": 1,
            "max_rounds": 1,
            "rounds": [
                {
                    "round": 1,
                    "role": "peer",
                    "ai_provider": "gemini",
                    "ai_model": "pro",
                    "classification": "CODE ISSUE",
                    "agrees_with_orchestrator": True,
                    "error": None,
                    "warning": "503 Service Unavailable",
                }
            ],
        }
        mock_client.get_failure.return_value = {
            "job_id": "job-1",
            "failure": {"id": "uuid-1", "test_name": "t", "peer_debate": peer_debate},
        }
        result = runner.invoke(app, ["--json", "failure", "show", "uuid-1"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        rounds = parsed["failure"]["peer_debate"]["rounds"]
        assert rounds[0]["warning"] == "503 Service Unavailable"
        assert rounds[0]["error"] is None

    def test_failure_show_not_found(self, mock_client):
        mock_client.get_failure.side_effect = RootCozError(
            status_code=404, detail="Failure not found"
        )
        result = runner.invoke(app, ["failure", "show", "nonexistent"])
        assert result.exit_code != 0

    def test_failure_re_analyze(self, mock_client):
        mock_client.re_analyze_failure.return_value = {
            "status": "queued",
            "job_id": "new-1",
            "result_url": "/results/new-1",
        }
        result = runner.invoke(app, ["failure", "re-analyze", "uuid-1"])
        assert result.exit_code == 0
        assert "new-1" in result.output
        assert "queued" in result.output.lower()
        mock_client.re_analyze_failure.assert_called_once_with("uuid-1")

    def test_failure_re_analyze_json(self, mock_client):
        mock_client.re_analyze_failure.return_value = {
            "status": "queued",
            "job_id": "new-1",
            "result_url": "/results/new-1",
        }
        result = runner.invoke(app, ["--json", "failure", "re-analyze", "uuid-1"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["status"] == "queued"

    def test_failure_re_analyze_error(self, mock_client):
        mock_client.re_analyze_failure.side_effect = RootCozError(
            status_code=404, detail="Failure not found"
        )
        result = runner.invoke(app, ["failure", "re-analyze", "nonexistent"])
        assert result.exit_code != 0


class TestAbortCommand:
    def test_abort(self, mock_client):
        mock_client.abort_job.return_value = {"status": "aborted", "job_id": "job-123"}
        result = runner.invoke(app, ["abort", "job-123"])
        assert result.exit_code == 0
        assert "aborted" in result.output
        mock_client.abort_job.assert_called_once_with(job_id="job-123")

    def test_abort_already_completed(self, mock_client):
        mock_client.abort_job.return_value = {
            "status": "completed",
            "message": "Job already completed",
        }
        result = runner.invoke(app, ["abort", "job-123"])
        assert result.exit_code == 0
        assert "completed" in result.output

    def test_abort_error(self, mock_client):
        mock_client.abort_job.side_effect = RootCozError(
            status_code=404, detail="Job not found"
        )
        result = runner.invoke(app, ["abort", "job-123"])
        assert result.exit_code == 1

    def test_abort_json(self, mock_client):
        mock_client.abort_job.return_value = {"status": "aborted", "job_id": "job-123"}
        result = runner.invoke(app, ["--json", "abort", "job-123"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["status"] == "aborted"


class TestPushRpCommand:
    def test_push_rp(self, mock_client):
        mock_client.push_reportportal.return_value = {
            "pushed": 3,
            "unmatched": [],
            "errors": [],
            "launch_id": 42,
        }
        result = runner.invoke(app, ["push-rp", "job-123"])
        assert result.exit_code == 0
        assert "3" in result.output
        mock_client.push_reportportal.assert_called_once_with(
            "job-123",
            child_job_name=None,
            child_build_number=None,
        )

    def test_push_rp_json(self, mock_client):
        mock_client.push_reportportal.return_value = {
            "pushed": 3,
            "unmatched": [],
            "errors": [],
            "launch_id": 42,
        }
        result = runner.invoke(app, ["--json", "push-rp", "job-123"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["pushed"] == 3
        assert parsed["launch_id"] == 42

    def test_push_rp_error(self, mock_client):
        mock_client.push_reportportal.side_effect = RootCozError(
            status_code=400, detail="Report Portal is disabled"
        )
        result = runner.invoke(app, ["push-rp", "job-123"])
        assert result.exit_code != 0
        assert "400" in result.output or "disabled" in result.output.lower()

    def test_push_rp_reports_to_investigate_fallbacks(self, mock_client):
        """A pushed-under-TO_INVESTIGATE item must not read as a clean push."""
        mock_client.push_reportportal.return_value = {
            "pushed": 2,
            "unmatched": [],
            "defaulted": ["test_a (classification: none)"],
            "errors": [],
            "launch_id": 42,
        }
        result = runner.invoke(app, ["push-rp", "job-123"])
        assert result.exit_code == 0
        assert (
            "Pushed as TO INVESTIGATE: test_a (classification: none)" in result.output
        )

    def test_push_rp_with_errors(self, mock_client):
        mock_client.push_reportportal.return_value = {
            "pushed": 1,
            "unmatched": ["test_unmatched"],
            "errors": ["Failed to update RP item 99"],
            "launch_id": 42,
        }
        result = runner.invoke(app, ["push-rp", "job-123"])
        assert result.exit_code == 0
        assert "1" in result.output
        assert "test_unmatched" in result.output
        assert "Errors: 1" in result.output

    def test_push_rp_child_job_flags(self, mock_client):
        mock_client.push_reportportal.return_value = {
            "pushed": 2,
            "unmatched": [],
            "errors": [],
            "launch_id": 55,
        }
        result = runner.invoke(
            app,
            [
                "push-rp",
                "job-123",
                "--child-job-name",
                "my-child",
                "--child-build-number",
                "42",
            ],
        )
        assert result.exit_code == 0
        assert "2" in result.output
        mock_client.push_reportportal.assert_called_once_with(
            "job-123",
            child_job_name="my-child",
            child_build_number=42,
        )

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


class TestPushCommand:
    def test_push_help_documents_greenwave_defaults_and_optional_comment(self):
        """CLI help and client docstring document Greenwave fallbacks and optional comment.

        The option help is read from the click command: the rendered panel is
        wrapped and clipped to the terminal width, so asserting on it would
        test Rich's layout instead of the wording.
        """
        command = get_command(app).commands["push"]
        help_by_option = {param.name: param.help or "" for param in command.params}

        subject_help = " ".join(help_by_option["subject_identifier"].split())
        assert "resolves from GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER" in subject_help
        assert "{tag}, {ver} from built-in build-tag extraction" in subject_help
        assert "failing closed with HTTP 422" in subject_help
        assert "only when that template is unset" in subject_help
        assert "matched build tag (built-in or GREENWAVE_TAG_PATTERN)" in subject_help
        assert "GREENWAVE_TAG_PATTERN" in subject_help
        assert "<job_name>-<build_number>" in subject_help
        assert "Greenwave pushes" in subject_help

        pv_help = " ".join(help_by_option["product_version"].split())
        assert "resolves from GREENWAVE_DEFAULT_PRODUCT_VERSION" in pv_help
        assert "{tag}, {ver} from built-in build-tag extraction" in pv_help
        assert "failing closed with HTTP 422" in pv_help
        assert "only when that template is unset" in pv_help
        assert "job_metadata.version" in pv_help
        assert "Greenwave pushes" in pv_help

        tc_help = " ".join(help_by_option["testcase"].split())
        assert "resolves from GREENWAVE_DEFAULT_TESTCASE" in tc_help
        assert "{tag}, {ver} from built-in build-tag extraction" in tc_help
        assert "failing closed with HTTP 422" in tc_help
        assert "only when that template is unset" in tc_help
        assert "scoped job_name" in tc_help
        assert "Greenwave pushes" in tc_help

        comment_help = " ".join(help_by_option["waiver_comment"].split())
        assert (
            "Optional extra note appended on a new line below the 3-line base "
            "RootCoz WaiverDB comment" in comment_help
        )
        assert "multi-line" in comment_help
        assert "\\n preserved" in comment_help
        assert "greenwave_waiver_comment from config.toml" in comment_help
        assert "GREENWAVE_DEFAULT_WAIVER_COMMENT" in comment_help
        assert "{tag}, {ver} from built-in build-tag extraction" in comment_help
        assert "suppress defaults and send only the base comment" in comment_help

        plugin_help = help_by_option["plugin"]
        for plugin in ("reportportal", "datadog", "greenwave"):
            assert plugin in plugin_help

        client_doc = " ".join((RootCozClient.push_to_exporter.__doc__ or "").split())
        assert "GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER" in client_doc
        assert "GREENWAVE_TAG_PATTERN" in client_doc
        assert "job_metadata.version" in client_doc
        assert (
            "Optional extra note appended on a new line below the 3-line base "
            "RootCoz WaiverDB comment" in client_doc
        )

    def test_push(self, mock_client):
        mock_client.push_to_exporter.return_value = {
            "pushed": 3,
            "errors": [],
            "message": "Pushed 3 item(s) to reportportal",
        }
        result = runner.invoke(app, ["push", "job-123", "--plugin", "reportportal"])
        assert result.exit_code == 0
        assert "Pushed 3 item(s) to reportportal" in result.output
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "reportportal",
            child_job_name=None,
            child_build_number=None,
            subject_identifier=None,
            waiver_comment=None,
            product_version=None,
            testcase=None,
        )

    def test_push_json(self, mock_client):
        mock_client.push_to_exporter.return_value = {
            "pushed": 3,
            "errors": [],
            "message": "Pushed 3 item(s)",
        }
        result = runner.invoke(app, ["--json", "push", "job-123", "-p", "reportportal"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["pushed"] == 3

    def test_push_reports_to_investigate_fallbacks(self, mock_client):
        """The generic push names the fallbacks, like push-reportportal does."""
        mock_client.push_to_exporter.return_value = {
            "pushed": 2,
            "errors": [],
            "defaulted": ["test_a (classification: none)"],
            "message": "Pushed 2 item(s)",
        }
        result = runner.invoke(app, ["push", "job-123", "--plugin", "reportportal"])
        assert result.exit_code == 0
        assert (
            "Pushed as TO INVESTIGATE: test_a (classification: none)" in result.output
        )

    def test_push_with_errors(self, mock_client):
        mock_client.push_to_exporter.return_value = {
            "pushed": 1,
            "errors": ["Failed to update item 99"],
            "message": "Pushed 1 item(s)",
        }
        result = runner.invoke(app, ["push", "job-123", "--plugin", "reportportal"])
        assert result.exit_code == 0
        assert "Errors: 1" in result.output
        assert "Failed to update item 99" in result.output

    def test_push_child_job_flags(self, mock_client):
        mock_client.push_to_exporter.return_value = {
            "pushed": 2,
            "errors": [],
            "message": "Pushed 2 item(s)",
        }
        result = runner.invoke(
            app,
            [
                "push",
                "job-123",
                "--plugin",
                "reportportal",
                "--child-job-name",
                "my-child",
                "--child-build-number",
                "42",
            ],
        )
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "reportportal",
            child_job_name="my-child",
            child_build_number=42,
            subject_identifier=None,
            waiver_comment=None,
            product_version=None,
            testcase=None,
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
            subject_identifier=None,
            waiver_comment=None,
            product_version=None,
            testcase=None,
        )

    def test_push_greenwave_flags(self, mock_client):
        mock_client.push_to_exporter.return_value = {
            "pushed": 1,
            "skipped": 0,
            "waived": 1,
            "errors": [],
            "message": "Pushed 1 result(s) to ResultsDB, 1 waiver(s)",
        }
        result = runner.invoke(
            app,
            [
                "push",
                "job-123",
                "--plugin",
                "greenwave",
                "--subject-identifier",
                "pkg-1.0-1.el10",
                "--waiver-comment",
                "known flake",
            ],
        )
        assert result.exit_code == 0
        assert "Pushed 1 result(s) to ResultsDB" in result.output
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            subject_identifier="pkg-1.0-1.el10",
            waiver_comment="known flake",
            product_version=None,
            testcase=None,
        )

    def test_push_greenwave_override_flags(self, mock_client):
        override_pv = "hco-bundle-registry-container-v4.23.0"
        override_tc = (
            "cnv-qe.product-build.fresh-install.tier-2."
            "test-pytest-cnv-423-network-gating"
        )
        subject_id = "hco-bundle-registry-container-v4.23.0.rhel9-146"
        mock_client.push_to_exporter.return_value = {
            "pushed": 1,
            "skipped": 0,
            "waived": 1,
            "errors": [],
            "message": "Pushed 1 result(s) to ResultsDB, 1 waiver(s)",
        }
        result = runner.invoke(
            app,
            [
                "push",
                "job-123",
                "--plugin",
                "greenwave",
                "--subject-identifier",
                subject_id,
                "--product-version",
                override_pv,
                "--testcase",
                override_tc,
                "--waiver-comment",
                "known flake",
            ],
        )
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            subject_identifier=subject_id,
            waiver_comment="known flake",
            product_version=override_pv,
            testcase=[override_tc],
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
            ],
        )
        assert result.exit_code == 0
        assert "Submitted 2 waivers to Greenwave" in result.output
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            subject_identifier=None,
            waiver_comment=None,
            product_version=None,
            testcase=["suite.tc-a", "suite.tc-b"],
        )

    @staticmethod
    def _invoke_push_with_saved_waiver_comment(
        mock_client: MagicMock,
        plugin: str = "greenwave",
        subject_identifier: str | None = "flag-nvr-3.0",
        extra_args: list[str] | None = None,
        saved_comment: str = "cfg comment",
    ):
        mock_client.push_to_exporter.return_value = {
            "pushed": 1,
            "errors": [],
            "message": "Pushed 1 result(s) to ResultsDB",
        }
        args = ["--server", "mygw", "push", "job-123", "-p", plugin]
        if subject_identifier is not None:
            args.extend(["--subject-identifier", subject_identifier])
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
        """Only the waiver comment falls back to ServerConfig — the subject
        identifier is per-build and must come from the CLI flag."""
        result = self._invoke_push_with_saved_waiver_comment(mock_client)
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            subject_identifier="flag-nvr-3.0",
            waiver_comment="cfg comment",
            product_version=None,
            testcase=None,
        )

    def test_push_greenwave_no_subject_config_fallback(self, mock_client):
        """No --subject-identifier and no config fallback: nothing is sent.

        A stored default NVR would silently waive the wrong build, so the
        config file cannot supply the subject identifier.
        """
        result = self._invoke_push_with_saved_waiver_comment(
            mock_client, subject_identifier=None
        )
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "greenwave",
            child_job_name=None,
            child_build_number=None,
            subject_identifier=None,
            waiver_comment="cfg comment",
            product_version=None,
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
        """Explicit --waiver-comment trims or forwards '' to suppress server/profile templates."""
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
            subject_identifier="flag-nvr-3.0",
            waiver_comment=expected,
            product_version=None,
            testcase=None,
        )

    def test_push_non_greenwave_ignores_greenwave_waiver_comment_profile(
        self, mock_client
    ):
        """Non-greenwave plugins ignore greenwave_waiver_comment from config."""
        result = self._invoke_push_with_saved_waiver_comment(
            mock_client,
            plugin="reportportal",
            subject_identifier=None,
        )
        assert result.exit_code == 0
        mock_client.push_to_exporter.assert_called_once_with(
            "job-123",
            "reportportal",
            child_job_name=None,
            child_build_number=None,
            subject_identifier=None,
            waiver_comment=None,
            product_version=None,
            testcase=None,
        )


class TestExportersCommand:
    def test_exporters(self, mock_client):
        mock_client.list_exporters.return_value = [
            {
                "name": "reportportal",
                "display_name": "Report Portal",
                "enabled": True,
            },
            {
                "name": "other",
                "display_name": "Other",
                "enabled": False,
            },
        ]
        result = runner.invoke(app, ["exporters"])
        assert result.exit_code == 0
        assert "reportportal: Report Portal [enabled]" in result.output
        assert "other: Other [disabled]" in result.output
        mock_client.list_exporters.assert_called_once_with()

    def test_exporters_empty(self, mock_client):
        mock_client.list_exporters.return_value = []
        result = runner.invoke(app, ["exporters"])
        assert result.exit_code == 0
        assert "No exporters available." in result.output

    def test_exporters_json(self, mock_client):
        mock_client.list_exporters.return_value = [
            {
                "name": "reportportal",
                "display_name": "Report Portal",
                "enabled": True,
            }
        ]
        result = runner.invoke(app, ["--json", "exporters"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed[0]["name"] == "reportportal"


class TestAiKeysCommands:
    def test_list_redacts_unexpected_keys(self, mock_client):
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
        result = runner.invoke(app, ["auth", "ai-keys", "list", "--json"])
        assert result.exit_code == 0
        assert json.loads(result.output) == {
            "providers": [
                {"provider": "acpx/a", "configured": True, "supports_user_keys": True}
            ]
        }
        assert "secret-key" not in result.output

    def test_list_tolerates_legacy_two_field_payload(self, mock_client):
        """Older servers predate supports_user_keys; the list must still work."""
        mock_client.list_ai_credentials.return_value = {
            "providers": [{"provider": "acpx/a", "configured": True}]
        }
        result = runner.invoke(app, ["auth", "ai-keys", "list", "--json"])
        assert result.exit_code == 0
        assert json.loads(result.output) == {
            "providers": [
                {"provider": "acpx/a", "configured": True, "supports_user_keys": True}
            ]
        }

    @pytest.mark.parametrize(
        "outcome,exit_code", [("accepted", 0), ("rejected", 1), ("inconclusive", 1)]
    )
    def test_set_verification_outcome(self, mock_client, outcome, exit_code):
        mock_client.set_ai_credential.return_value = {"outcome": outcome}
        result = runner.invoke(
            app,
            [
                "auth",
                "ai-keys",
                "set",
                "openai",
                "--model",
                "gpt-4o",
                "--stdin",
                "--json",
            ],
            input="secret-key\n",
        )
        assert result.exit_code == exit_code
        assert outcome in result.output
        if outcome == "rejected":
            assert "Check the key" in result.output
        if outcome == "inconclusive":
            assert "Try again" in result.output
        assert "secret-key" not in result.output
        mock_client.set_ai_credential.assert_called_once_with(
            "openai", "secret-key", "gpt-4o"
        )

    def test_set_stdin_and_redaction(self, mock_client):
        mock_client.set_ai_credential.return_value = {"outcome": "accepted"}
        result = runner.invoke(
            app,
            ["auth", "ai-keys", "set", "acpx/a", "--model", "m", "--stdin", "--json"],
            input="secret-key\n",
        )
        assert result.exit_code == 0
        assert json.loads(result.output) == {"status": "accepted"}
        assert "secret-key" not in result.output
        mock_client.set_ai_credential.assert_called_once_with(
            "acpx/a", "secret-key", "m"
        )

    def test_set_interactive_hidden(self, mock_client):
        mock_client.set_ai_credential.return_value = {"outcome": "accepted"}
        result = runner.invoke(
            app,
            ["auth", "ai-keys", "set", "vertex", "--model", "m"],
            input="secret-key\n",
        )
        assert result.exit_code == 0
        assert "secret-key" not in result.output
        mock_client.set_ai_credential.assert_called_once_with(
            "vertex", "secret-key", "m"
        )

    def test_set_rejects_empty_key(self, mock_client):
        result = runner.invoke(
            app,
            ["auth", "ai-keys", "set", "vertex", "--model", "m", "--stdin"],
            input="\n",
        )
        assert result.exit_code == 1
        mock_client.set_ai_credential.assert_not_called()

    def test_set_error_redacts_key(self, mock_client):
        mock_client.set_ai_credential.side_effect = RootCozError(400, "Bad secret-key")
        result = runner.invoke(
            app,
            ["auth", "ai-keys", "set", "vertex", "--model", "m", "--stdin"],
            input="secret-key\n",
        )
        assert result.exit_code == 1
        assert "secret-key" not in result.output
        assert "[REDACTED]" in result.output

    def test_delete(self, mock_client):
        mock_client.delete_ai_credential.return_value = {
            "api_key": "secret-key"  # pragma: allowlist secret
        }
        result = runner.invoke(app, ["auth", "ai-keys", "delete", "acpx/a"])
        assert result.exit_code == 0
        assert "secret-key" not in result.output
        mock_client.delete_ai_credential.assert_called_once_with("acpx/a")


class TestAuthLoginCommand:
    def test_auth_login(self, mock_client):
        mock_client.login.return_value = {
            "username": "admin",
            "role": "admin",
            "is_admin": True,
        }
        result = runner.invoke(
            app,
            ["auth", "login", "--username", "admin", "--api-key", "test-key"],
        )
        assert result.exit_code == 0
        assert "Logged in as admin" in result.output
        assert "admin: True" in result.output
        mock_client.login.assert_called_once_with("admin", "test-key")

    def test_auth_sso_prints_the_code_and_the_token(self, mock_client, monkeypatch):
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", lambda _s: None)
        mock_client.sso_providers.return_value = {
            "providers": [{"name": "google", "display_name": "Google"}]
        }
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://rootcoz.example/login/device",
            "expires_in": 600,
            "interval": 5,
        }
        mock_client.sso_device_poll.return_value = {
            "status": "approved",
            "token": "session-token",  # pragma: allowlist secret
            "username": "alice",
        }
        result = runner.invoke(app, ["auth", "sso", "--provider", "google"])
        assert result.exit_code == 0
        assert "ABCD-EFGH" in result.output
        assert "Signed in as alice" in result.output
        assert "session-token" in result.output
        # It never rewrites the user's configuration.
        assert "config.toml" in result.output

    def test_auth_sso_backs_off_when_the_server_says_slow_down(
        self, mock_client, monkeypatch
    ):
        slept: list[float] = []
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", slept.append)
        mock_client.sso_providers.return_value = {"providers": []}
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
        result = runner.invoke(app, ["auth", "sso"])
        assert result.exit_code == 0
        # 5, then +5 after slow_down, then 10: it widened rather than hammered.
        assert slept == [5, 10, 10]

    def test_auth_sso_polls_even_when_the_interval_outlasts_the_code(
        self, mock_client, monkeypatch
    ):
        slept: list[float] = []
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", slept.append)
        mock_client.sso_providers.return_value = {"providers": []}
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "CODE",
            "verification_uri": "/login/device",
            "expires_in": 10,
            "interval": 30,
        }
        mock_client.sso_device_poll.return_value = {
            "status": "approved",
            "token": "session-token",  # pragma: allowlist secret
            "username": "alice",
        }
        result = runner.invoke(app, ["auth", "sso"])
        assert result.exit_code == 0
        assert "Signed in as alice" in result.output
        assert "session-token" in result.output
        # The first wait was clamped to the code's lifetime instead of outlasting
        # it, so the code was still live when the poll went out.
        assert len(slept) == 1
        assert slept[0] < 10

    def test_auth_sso_never_sleeps_the_whole_remaining_lifetime(
        self, mock_client, monkeypatch
    ):
        slept: list[float] = []
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", slept.append)
        mock_client.sso_providers.return_value = {"providers": []}
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "CODE",
            "verification_uri": "/login/device",
            "expires_in": 600,
            "interval": 600,
        }
        mock_client.sso_device_poll.return_value = {
            "status": "approved",
            "token": "t",
            "username": "alice",
        }
        result = runner.invoke(app, ["auth", "sso"])
        assert result.exit_code == 0
        assert slept and sum(slept) < 600

    def test_auth_sso_times_out_when_never_approved(self, mock_client, monkeypatch):
        now = [1000.0]

        def _fake_sleep(seconds: float) -> None:
            now[0] += seconds

        monkeypatch.setattr("rootcoz.cli.main.time.sleep", _fake_sleep)
        monkeypatch.setattr("rootcoz.cli.main.time.monotonic", lambda: now[0])
        mock_client.sso_providers.return_value = {"providers": []}
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "CODE",
            "verification_uri": "/login/device",
            "expires_in": 20,
            "interval": 5,
        }
        mock_client.sso_device_poll.return_value = {"status": "pending"}
        result = runner.invoke(app, ["auth", "sso"])
        assert result.exit_code == 1
        assert "Timed out waiting for approval." in result.output
        # 5, 5, 5 then the remaining 4: every poll landed while the code lived.
        assert mock_client.sso_device_poll.call_count == 4
        assert now[0] < 1020

    def test_auth_sso_joins_a_relative_approval_path_to_the_server(
        self, mock_client, monkeypatch
    ):
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", lambda _s: None)
        mock_client.sso_providers.return_value = {"providers": []}
        # Without PUBLIC_BASE_URL the server answers with the bare path, because
        # it will not build an absolute URL from caller-controlled headers.
        mock_client.server_url = _TEST_SERVER
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "CODE",
            "verification_uri": "/login/device",
            "expires_in": 600,
            "interval": 5,
        }
        mock_client.sso_device_poll.return_value = {
            "status": "approved",
            "token": "t",
            "username": "alice",
        }
        result = runner.invoke(app, ["auth", "sso"])
        assert result.exit_code == 0
        assert f"{_TEST_SERVER.rstrip('/')}/login/device" in result.output

    def test_auth_sso_reports_an_expired_code(self, mock_client, monkeypatch):
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", lambda _s: None)
        mock_client.sso_providers.return_value = {"providers": []}
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "CODE",
            "verification_uri": "/login/device",
            "expires_in": 600,
            "interval": 5,
        }
        mock_client.sso_device_poll.return_value = {"status": "expired"}
        result = runner.invoke(app, ["auth", "sso"])
        assert result.exit_code == 1
        assert "expired" in result.output

    def test_auth_sso_json(self, mock_client, monkeypatch):
        monkeypatch.setattr("rootcoz.cli.main.time.sleep", lambda _s: None)
        mock_client.sso_providers.return_value = {"providers": []}
        mock_client.sso_device_start.return_value = {
            "device_code": "dc",
            "user_code": "CODE",
            "verification_uri": "/login/device",
            "expires_in": 600,
            "interval": 5,
        }
        mock_client.sso_device_poll.return_value = {
            "status": "approved",
            "token": "t",
            "username": "alice",
        }
        result = runner.invoke(app, ["--json", "auth", "sso"])
        assert result.exit_code == 0
        payload = json.loads(result.output[result.output.index("{") :])
        assert payload["username"] == "alice"

    def test_auth_sso_json_still_prints_the_code_for_the_human(
        self, mock_client, monkeypatch
    ):
        # Under --json stdout stays machine-readable, so the code a person cannot
        # proceed without goes to stderr.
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
        result = runner.invoke(app, ["--json", "auth", "sso"])
        assert result.exit_code == 0
        # The human still sees the code; the JSON document is what a script reads.
        assert "ABCD-EFGH" in result.output
        payload = json.loads(result.output[result.output.index("{") :])
        assert payload["username"] == "alice"

    def test_auth_sso_lists_the_offered_providers(self, mock_client):
        mock_client.sso_providers.return_value = {
            "providers": [{"name": "google", "display_name": "Google"}]
        }
        result = runner.invoke(app, ["auth", "sso", "--list-providers"])
        assert result.exit_code == 0
        assert "google" in result.output
        mock_client.sso_device_start.assert_not_called()

    def test_auth_sso_refuses_a_provider_the_server_does_not_offer(self, mock_client):
        mock_client.sso_providers.return_value = {
            "providers": [{"name": "google", "display_name": "Google"}]
        }
        result = runner.invoke(app, ["auth", "sso", "--provider", "github"])
        assert result.exit_code == 1
        assert "google" in result.output
        mock_client.sso_device_start.assert_not_called()

    def test_auth_sso_identities_lists_linked_providers(self, mock_client):
        mock_client.user_identities.return_value = {
            "identities": [{"provider": "google", "email": "a@example.com"}],
            "unlinkable": False,
        }
        result = runner.invoke(app, ["auth", "sso-identities"])
        assert result.exit_code == 0
        assert "google" in result.output

    def test_auth_sso_identities_escapes_provider_reported_text(self, mock_client):
        """An IdP-supplied address must not be able to drive the terminal.

        The table formatter prints cell strings verbatim, so a provider that
        reports an escape sequence would otherwise rewrite the operator's screen.
        """
        mock_client.user_identities.return_value = {
            "identities": [
                {
                    "provider": "google",
                    "email": "\x1b[31mred\x1b]0;pwned\x07@example.com",
                }
            ],
            "unlinkable": True,
        }
        result = runner.invoke(app, ["auth", "sso-identities"])
        assert result.exit_code == 0
        assert "\x1b" not in result.output
        assert "\\x1b" in result.output
        assert "@example.com" in result.output

    def test_auth_sso_unlink_asks_first(self, mock_client):
        mock_client.delete_user_identity.return_value = {"ok": True}
        declined = runner.invoke(app, ["auth", "sso-unlink", "google"], input="n\n")
        assert declined.exit_code == 1
        assert "make sure you have your RootCoz API key saved" in declined.output
        mock_client.delete_user_identity.assert_not_called()

        agreed = runner.invoke(app, ["auth", "sso-unlink", "google", "--yes"])
        assert agreed.exit_code == 0
        mock_client.delete_user_identity.assert_called_once_with("google")

    def test_auth_sso_unlink_refuses_to_skip_consent_under_json(self, mock_client):
        result = runner.invoke(app, ["--json", "auth", "sso-unlink", "google"])
        assert result.exit_code == 1
        mock_client.delete_user_identity.assert_not_called()

    def test_admin_users_unlink_identity_refuses_under_json(self, mock_client):
        result = runner.invoke(
            app, ["--json", "admin", "users", "unlink-identity", "alice", "google"]
        )
        assert result.exit_code == 1
        mock_client.admin_delete_user_identity.assert_not_called()

    def test_admin_users_identities(self, mock_client):
        mock_client.admin_user_identities.return_value = {
            "identities": [{"provider": "github"}],
            "unlinkable": False,
        }
        result = runner.invoke(app, ["admin", "users", "identities", "alice"])
        assert result.exit_code == 0
        assert "github" in result.output

    def test_admin_users_unlink_identity(self, mock_client):
        mock_client.admin_delete_user_identity.return_value = {"ok": True}
        result = runner.invoke(
            app,
            ["admin", "users", "unlink-identity", "alice", "google", "--yes"],
        )
        assert result.exit_code == 0
        mock_client.admin_delete_user_identity.assert_called_once_with(
            "alice", "google"
        )

    def test_auth_sso_approve_shows_the_client_then_approves(self, mock_client):
        mock_client.sso_device_approve_info.return_value = {
            "user_code": "ABCD-EFGH",
            "client_name": "laptop",
        }
        mock_client.sso_device_approve.return_value = {
            "ok": True,
            "user_code": "ABCD-EFGH",
            "provider": "google",
        }
        result = runner.invoke(app, ["auth", "sso-approve", "ABCD-EFGH", "--yes"])
        assert result.exit_code == 0
        assert "laptop" in result.output
        mock_client.sso_device_approve.assert_called_once_with("ABCD-EFGH")

    def test_auth_sso_approve_asks_before_granting(self, mock_client):
        # The client name is the only defence against approving a code someone
        # else sent: it is shown first, and the answer has to be yes.
        mock_client.sso_device_approve_info.return_value = {
            "user_code": "ABCD-EFGH",
            "client_name": "evil-laptop",
        }
        result = runner.invoke(app, ["auth", "sso-approve", "ABCD-EFGH"], input="n\n")
        assert result.exit_code == 1
        assert "evil-laptop" in result.output
        mock_client.sso_device_approve.assert_not_called()

    def test_auth_sso_approve_refuses_to_skip_consent_under_json(self, mock_client):
        mock_client.sso_device_approve_info.return_value = {
            "user_code": "ABCD-EFGH",
            "client_name": "evil-laptop",
        }
        result = runner.invoke(app, ["--json", "auth", "sso-approve", "ABCD-EFGH"])
        assert result.exit_code == 1
        mock_client.sso_device_approve.assert_not_called()

    def test_auth_login_json(self, mock_client):
        mock_client.login.return_value = {
            "username": "admin",
            "role": "admin",
            "is_admin": True,
        }
        result = runner.invoke(
            app,
            ["--json", "auth", "login", "--username", "admin", "--api-key", "key"],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["is_admin"] is True

    def test_auth_login_error(self, mock_client):
        mock_client.login.side_effect = RootCozError(status_code=401, detail="Invalid")
        result = runner.invoke(
            app,
            ["auth", "login", "--username", "admin", "--api-key", "bad"],
        )
        assert result.exit_code == 1
        assert "Error" in result.output


class TestAuthLogoutCommand:
    def test_auth_logout(self, mock_client):
        mock_client.logout.return_value = {"status": "logged_out"}
        result = runner.invoke(app, ["auth", "logout"])
        assert result.exit_code == 0

    def test_auth_logout_json(self, mock_client):
        mock_client.logout.return_value = {"status": "logged_out"}
        result = runner.invoke(app, ["--json", "auth", "logout"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["status"] == "logged_out"


class TestAuthWhoamiCommand:
    def test_auth_whoami(self, mock_client):
        mock_client.auth_me.return_value = {
            "username": "admin",
            "role": "admin",
            "is_admin": True,
        }
        result = runner.invoke(app, ["auth", "whoami"])
        assert result.exit_code == 0
        assert "admin" in result.output

    def test_auth_whoami_json(self, mock_client):
        mock_client.auth_me.return_value = {
            "username": "testuser",
            "role": "user",
            "is_admin": False,
        }
        result = runner.invoke(app, ["--json", "auth", "whoami"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["username"] == "testuser"
        assert parsed["is_admin"] is False


class TestAdminComponentVersionsCommand:
    def test_component_versions(self, mock_client):
        mock_client.admin_component_versions.return_value = {
            "components": {"pi": "1.0.0", "acpx": None}
        }
        result = runner.invoke(app, ["admin", "component-versions"])
        assert result.exit_code == 0
        assert "pi: 1.0.0" in result.output
        assert "acpx: not installed" in result.output

    def test_component_versions_json(self, mock_client):
        mock_client.admin_component_versions.return_value = {
            "components": {"pi": "1.0.0"}
        }
        result = runner.invoke(app, ["--json", "admin", "component-versions"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["components"] == {"pi": "1.0.0"}

    def test_component_versions_omits_pi_orchestrator_config(self, mock_client):
        mock_client.admin_component_versions.return_value = {
            "components": {
                "pi": "1.5.0",
                "pi_sidecar": "4.20.1",
                "pi_vertex_claude": "2.1.0",
                "node": "22.23.4",
            }
        }
        result = runner.invoke(app, ["admin", "component-versions"])
        assert result.exit_code == 0
        assert "pi_orchestrator_config" not in result.output
        assert "not installed" not in result.output
        assert "pi_sidecar: 4.20.1" in result.output


class TestAdminServerStatusCommand:
    _PAYLOAD: ClassVar[dict] = {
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

    def test_server_status_table(self, mock_client):
        mock_client.server_status.return_value = self._PAYLOAD
        result = runner.invoke(app, ["admin", "server-status"])
        assert result.exit_code == 0
        assert "Process: rootcoz 4.14.0" in result.output
        assert "Disk: 75% used" in result.output
        assert "Sidecar: reachable" in result.output
        assert "Data directory is 75% full" in result.output
        # The breakdown label names the database, not the whole data dir.
        assert "(database 1.0 KiB" in result.output
        # A server that reports no file count keeps the plain byte total.
        assert "transcripts 2.0 KiB," in result.output
        # Each running analysis is listed with its own elapsed time.
        assert "nightly #7 running for 3600s" in result.output
        assert "2 chat turns in flight" in result.output

    def test_server_status_transcript_file_count_and_oldest_age(self, mock_client):
        disk = {**self._PAYLOAD["disk"]}
        mock_client.server_status.return_value = {
            **self._PAYLOAD,
            "disk": {
                **disk,
                "transcripts_files": 0,
                "transcripts_oldest_age_seconds": None,
            },
            "warnings": [],
        }
        result = runner.invoke(app, ["admin", "server-status"])
        assert result.exit_code == 0
        assert "transcripts 2.0 KiB (0 files)" in result.output

        mock_client.server_status.return_value = {
            **self._PAYLOAD,
            "disk": {
                **disk,
                "transcripts_files": 3,
                "transcripts_oldest_age_seconds": 172800,
            },
            "warnings": [],
        }
        result = runner.invoke(app, ["admin", "server-status"])
        assert result.exit_code == 0
        assert "transcripts 2.0 KiB (3 files, oldest 2d 0h)" in result.output

        # One file is singular; a count without an age keeps the count only.
        mock_client.server_status.return_value = {
            **self._PAYLOAD,
            "disk": {
                **disk,
                "transcripts_files": 1,
                "transcripts_oldest_age_seconds": None,
            },
            "warnings": [],
        }
        result = runner.invoke(app, ["admin", "server-status"])
        assert result.exit_code == 0
        assert "transcripts 2.0 KiB (1 file)" in result.output

    def _monitor_payload(self, **overrides) -> dict:
        block: dict = {
            "enabled": False,
            "available": True,
            "interval_seconds": 60,
            "last_sample_ago_seconds": None,
            "conditions": [
                {
                    "key": "health_down",
                    "label": "Health down",
                    "state": "ok",
                    "held_seconds": None,
                    "threshold_seconds": 300,
                    "age_seconds": None,
                    "age_known": True,
                },
                {
                    "key": "stuck_analysis",
                    "label": "Analysis stuck",
                    "state": "firing",
                    "held_seconds": 0,
                    "threshold_seconds": 7200,
                    "age_seconds": 7500,
                    "age_known": True,
                },
            ],
        }
        block.update(overrides)
        return block

    def test_server_status_prints_the_health_monitor_line(self, mock_client):
        """The monitor's state, and a firing condition by its human label (#464)."""
        payload = dict(self._PAYLOAD)
        payload["health_monitor"] = self._monitor_payload()
        mock_client.server_status.return_value = payload
        result = runner.invoke(app, ["admin", "server-status"])
        assert result.exit_code == 0
        assert "Health monitor: disabled, interval 60s" in result.output
        assert "Analysis stuck: firing — age 7500s, threshold 7200s" in result.output, (
            "a firing condition is named by its label, never its machine key"
        )
        assert "stuck_analysis" not in result.output

        enabled = dict(self._PAYLOAD)
        enabled["health_monitor"] = self._monitor_payload(
            enabled=True, last_sample_ago_seconds=12
        )
        mock_client.server_status.return_value = enabled
        result = runner.invoke(app, ["admin", "server-status"])
        assert result.exit_code == 0
        assert "Health monitor: enabled, interval 60s, last sample 12s ago" in (
            result.output
        )

        unsampled = dict(self._PAYLOAD)
        unsampled["health_monitor"] = self._monitor_payload(
            enabled=True, last_sample_ago_seconds=None, conditions=[]
        )
        mock_client.server_status.return_value = unsampled
        result = runner.invoke(app, ["admin", "server-status"])
        assert "not sampled yet" in result.output

        # The guarded fallback must never print "disabled, interval 0s": that is a
        # false cause on the surface an operator uses to diagnose silent alerting.
        guarded = dict(self._PAYLOAD)
        guarded["health_monitor"] = {
            "available": False,
            "reason": "probe timed out after 4s",
        }
        mock_client.server_status.return_value = guarded
        result = runner.invoke(app, ["admin", "server-status"])
        assert "Health monitor: unavailable (probe timed out after 4s)" in result.output
        assert "disabled, interval" not in result.output

        # A server of another version sends no block: print nothing, invent nothing.
        mock_client.server_status.return_value = self._PAYLOAD
        result = runner.invoke(app, ["admin", "server-status"])
        assert "Health monitor" not in result.output

    def test_server_status_json(self, mock_client):
        mock_client.server_status.return_value = self._PAYLOAD
        result = runner.invoke(app, ["--json", "admin", "server-status"])
        assert result.exit_code == 0
        assert json.loads(result.output) == self._PAYLOAD

    def test_server_status_unavailable_block(self, mock_client):
        mock_client.server_status.return_value = {
            **self._PAYLOAD,
            "cpu": {"available": False, "reason": "no cgroup"},
            "warnings": [],
        }
        result = runner.invoke(app, ["admin", "server-status"])
        assert result.exit_code == 0
        assert "CPU: unavailable (no cgroup)" in result.output

    def _status_with(self, mock_client, cpu_state, memory_state):
        mock_client.server_status.return_value = {
            **self._PAYLOAD,
            "cpu": {
                **self._PAYLOAD["cpu"],
                "quota_cores": None,
                "quota_state": cpu_state,
            },
            "memory": {
                **self._PAYLOAD["memory"],
                "limit_bytes": None,
                "limit_state": memory_state,
            },
            "warnings": [],
        }
        return runner.invoke(app, ["admin", "server-status"])

    def test_server_status_unlimited_quota_is_not_unknown(self, mock_client):
        """A null quota means unlimited only when the cgroup says so."""
        unlimited = self._status_with(mock_client, "unlimited", "unlimited")
        assert "no CPU quota (unlimited)" in unlimited.output
        assert "no limit (unlimited)" in unlimited.output

        unknown = self._status_with(mock_client, "unknown", "unknown")
        assert "quota unknown" in unknown.output
        assert "limit unknown" in unknown.output


class TestAdminUsersListCommand:
    def test_admin_users_list(self, mock_client):
        mock_client.admin_list_users.return_value = {
            "users": [
                {
                    "username": "admin",
                    "role": "admin",
                    "created_at": "2026-01-01",
                    "last_seen": "2026-04-18",
                },
            ]
        }
        result = runner.invoke(app, ["admin", "users", "list"])
        assert result.exit_code == 0
        assert "admin" in result.output

    def test_admin_users_list_json(self, mock_client):
        mock_client.admin_list_users.return_value = {
            "users": [{"username": "admin", "role": "admin"}]
        }
        result = runner.invoke(app, ["--json", "admin", "users", "list"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "users" in parsed

    def test_admin_users_list_shows_the_account_state(self, mock_client):
        mock_client.admin_list_users.return_value = {
            "users": [
                {"username": "active-one", "role": "reviewer"},
                {
                    "username": "locked-one",
                    "role": "operator",
                    "locked": True,
                    "locked_at": "2026-01-01T00:00:00.000000Z",
                    "failed_login_count": 3,
                },
                {"username": "off-one", "role": "viewer", "disabled": True},
            ]
        }
        mock_client.admin_list_settings.return_value = [
            {"key": "login_lockout_threshold", "value": "5"}
        ]

        result = runner.invoke(app, ["admin", "users", "list"])

        assert result.exit_code == 0
        assert "active" in result.output
        assert "locked (3/5)" in result.output
        assert "disabled" in result.output
        # The denominator costs one settings read, and only when a row is locked.
        mock_client.admin_list_settings.assert_called_once_with()

    def test_admin_users_list_skips_the_settings_read_when_nothing_is_locked(
        self, mock_client
    ):
        mock_client.admin_list_users.return_value = {
            "users": [{"username": "active-one", "role": "reviewer"}]
        }

        result = runner.invoke(app, ["admin", "users", "list"])

        assert result.exit_code == 0
        mock_client.admin_list_settings.assert_not_called()

    def test_admin_users_list_forwards_paging_and_query(self, mock_client):
        mock_client.admin_list_users.return_value = {
            "users": [{"username": "alice", "role": "viewer"}],
            "total": 137,
            "limit": 1,
            "offset": 24,
        }

        result = runner.invoke(
            app,
            [
                "admin",
                "users",
                "list",
                "--limit",
                "1",
                "--offset",
                "24",
                "--query",
                "al",
            ],
        )

        assert result.exit_code == 0
        mock_client.admin_list_users.assert_called_once_with(limit=1, offset=24, q="al")
        # The window is reported, so a page never looks like the whole list.
        assert "25–25 of 137 user(s)" in result.output

    def test_admin_users_list_reports_the_whole_range_when_unpaged(self, mock_client):
        mock_client.admin_list_users.return_value = {
            "users": [
                {"username": "one", "role": "viewer"},
                {"username": "two", "role": "viewer"},
                {"username": "three", "role": "viewer"},
            ],
            "total": 3,
            "limit": 3,
            "offset": 0,
        }

        result = runner.invoke(app, ["admin", "users", "list"])

        assert result.exit_code == 0
        mock_client.admin_list_users.assert_called_once_with(limit=None, offset=0, q="")
        assert "1–3 of 3 user(s)" in result.output


class TestAdminUsersCreateCommand:
    def test_admin_users_create(self, mock_client):
        mock_client.admin_create_user.return_value = {
            "username": "newadmin",
            "api_key": "not-a-real-key",  # pragma: allowlist secret
            "role": "admin",
        }
        result = runner.invoke(
            app, ["admin", "users", "create", "newadmin", "--role", "admin"]
        )
        assert result.exit_code == 0
        assert "Created admin user: newadmin" in result.output
        assert "not-a-real-key" in result.output
        assert "Save this API key" in result.output
        mock_client.admin_create_user.assert_called_once_with(
            "newadmin",
            role="admin",
            can_view_reports=False,
            can_use_server_providers=False,
        )

    def test_admin_users_create_with_server_grant(self, mock_client):
        mock_client.admin_create_user.return_value = {
            "username": "alice",
            "api_key": "key",  # pragma: allowlist secret
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "users",
                "create",
                "alice",
                "--role",
                "operator",
                "--can-use-server-providers",
            ],
        )
        assert result.exit_code == 0
        mock_client.admin_create_user.assert_called_once_with(
            "alice",
            role="operator",
            can_view_reports=False,
            can_use_server_providers=True,
        )

    def test_admin_users_create_with_can_view_reports(self, mock_client):
        mock_client.admin_create_user.return_value = {
            "username": "ruser",
            "api_key": "k",  # pragma: allowlist secret
            "role": "reviewer",
            "can_view_reports": True,
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "users",
                "create",
                "ruser",
                "--role",
                "reviewer",
                "--can-view-reports",
            ],
        )
        assert result.exit_code == 0
        mock_client.admin_create_user.assert_called_once_with(
            "ruser",
            role="reviewer",
            can_view_reports=True,
            can_use_server_providers=False,
        )

    def test_admin_users_create_reviewer(self, mock_client):
        """Create with --role reviewer, no API key shown."""
        mock_client.admin_create_user.return_value = {
            "username": "newuser",
            "role": "reviewer",
        }
        result = runner.invoke(
            app, ["admin", "users", "create", "newuser", "--role", "reviewer"]
        )
        assert result.exit_code == 0
        assert "Created reviewer user: newuser" in result.output
        assert "Save this API key" not in result.output
        mock_client.admin_create_user.assert_called_once_with(
            "newuser",
            role="reviewer",
            can_view_reports=False,
            can_use_server_providers=False,
        )

    def test_admin_users_create_invalid_role(self, mock_client):
        """Create with invalid --role exits with error."""
        result = runner.invoke(
            app, ["admin", "users", "create", "newuser", "--role", "superuser"]
        )
        assert result.exit_code == 1
        mock_client.admin_create_user.assert_not_called()

    def test_admin_users_create_missing_role(self, mock_client):
        """Create without --role exits with error (required)."""
        result = runner.invoke(app, ["admin", "users", "create", "newuser"])
        assert result.exit_code != 0
        mock_client.admin_create_user.assert_not_called()

    def test_admin_users_create_json(self, mock_client):
        mock_client.admin_create_user.return_value = {
            "username": "newadmin",
            "api_key": "not-a-real-key",  # pragma: allowlist secret
            "role": "admin",
        }
        result = runner.invoke(
            app, ["--json", "admin", "users", "create", "newadmin", "--role", "admin"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["username"] == "newadmin"
        assert parsed["api_key"] == "not-a-real-key"  # pragma: allowlist secret

    def test_admin_users_create_error(self, mock_client):
        mock_client.admin_create_user.side_effect = RootCozError(
            status_code=403, detail="Admin access required"
        )
        result = runner.invoke(
            app, ["admin", "users", "create", "newadmin", "--role", "admin"]
        )
        assert result.exit_code == 1


class TestAdminUsersDeleteCommand:
    def test_admin_users_delete_with_force(self, mock_client):
        mock_client.admin_delete_user.return_value = {"deleted": "oldadmin"}
        result = runner.invoke(app, ["admin", "users", "delete", "oldadmin", "--force"])
        assert result.exit_code == 0
        assert "Deleted admin user: oldadmin" in result.output
        mock_client.admin_delete_user.assert_called_once_with("oldadmin")

    def test_admin_users_delete_with_confirm(self, mock_client):
        mock_client.admin_delete_user.return_value = {"deleted": "oldadmin"}
        result = runner.invoke(
            app, ["admin", "users", "delete", "oldadmin"], input="y\n"
        )
        assert result.exit_code == 0
        assert "Deleted admin user: oldadmin" in result.output

    def test_admin_users_delete_aborted(self, mock_client):
        result = runner.invoke(
            app, ["admin", "users", "delete", "oldadmin"], input="n\n"
        )
        assert result.exit_code != 0  # Abort

    def test_admin_users_delete_json(self, mock_client):
        mock_client.admin_delete_user.return_value = {"deleted": "oldadmin"}
        result = runner.invoke(
            app, ["--json", "admin", "users", "delete", "oldadmin", "--force"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["deleted"] == "oldadmin"


class TestAdminUsersRotateKeyCommand:
    def test_admin_users_rotate_key(self, mock_client):
        mock_client.admin_rotate_key.return_value = {
            "username": "myuser",
            "new_api_key": "not-a-real-key",  # pragma: allowlist secret
        }
        result = runner.invoke(app, ["admin", "users", "rotate-key", "myuser"])
        assert result.exit_code == 0
        assert "Rotated API key for: myuser" in result.output
        assert "not-a-real-key" in result.output
        assert "Save this API key" in result.output
        mock_client.admin_rotate_key.assert_called_once_with("myuser")

    def test_admin_users_rotate_key_json(self, mock_client):
        mock_client.admin_rotate_key.return_value = {
            "username": "myuser",
            "new_api_key": "not-a-real-key",  # pragma: allowlist secret
        }
        result = runner.invoke(
            app, ["--json", "admin", "users", "rotate-key", "myuser"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["new_api_key"] == "not-a-real-key"  # pragma: allowlist secret

    def test_admin_users_rotate_key_error(self, mock_client):
        mock_client.admin_rotate_key.side_effect = RootCozError(
            status_code=404, detail="User not found"
        )
        result = runner.invoke(app, ["admin", "users", "rotate-key", "nonexistent"])
        assert result.exit_code == 1


class TestAdminUsersAccountStateCommands:
    def test_unlock(self, mock_client):
        mock_client.admin_unlock_user.return_value = {"username": "locked-one"}
        result = runner.invoke(app, ["admin", "users", "unlock", "locked-one"])
        assert result.exit_code == 0
        assert "Unlocked user: locked-one" in result.output
        mock_client.admin_unlock_user.assert_called_once_with("locked-one")

    def test_unlock_json(self, mock_client):
        mock_client.admin_unlock_user.return_value = {
            "username": "locked-one",
            "locked": False,
            "failed_login_count": 0,
        }
        result = runner.invoke(
            app, ["--json", "admin", "users", "unlock", "locked-one"]
        )
        assert result.exit_code == 0
        assert json.loads(result.output)["locked"] is False

    def test_disable(self, mock_client):
        mock_client.admin_set_user_disabled.return_value = {
            "username": "alice",
            "disabled": True,
        }
        result = runner.invoke(app, ["admin", "users", "disable", "alice"])
        assert result.exit_code == 0
        assert "Disabled user: alice" in result.output
        mock_client.admin_set_user_disabled.assert_called_once_with("alice", True)

    def test_enable(self, mock_client):
        mock_client.admin_set_user_disabled.return_value = {
            "username": "alice",
            "disabled": False,
        }
        result = runner.invoke(app, ["admin", "users", "enable", "alice"])
        assert result.exit_code == 0
        assert "Enabled user: alice" in result.output
        mock_client.admin_set_user_disabled.assert_called_once_with("alice", False)

    def test_state_commands_report_a_refusal(self, mock_client):
        mock_client.admin_unlock_user.side_effect = RootCozError(
            status_code=404, detail="User 'ghost' not found"
        )
        result = runner.invoke(app, ["admin", "users", "unlock", "ghost"])
        assert result.exit_code == 1
        assert "not found" in result.output


class TestAdminUsersChangeRole:
    def test_change_role_promote(self, mock_client):
        mock_client.admin_change_role.return_value = {
            "username": "myuser",
            "role": "admin",
            "api_key": "not-a-real-key",  # pragma: allowlist secret
        }
        result = runner.invoke(
            app, ["admin", "users", "change-role", "myuser", "admin"]
        )
        assert result.exit_code == 0
        assert "admin" in result.output
        assert "not-a-real-key" in result.output

    def test_change_role_demote(self, mock_client):
        mock_client.admin_change_role.return_value = {
            "username": "myuser",
            "role": "reviewer",
        }
        result = runner.invoke(
            app, ["admin", "users", "change-role", "myuser", "reviewer"]
        )
        assert result.exit_code == 0
        assert "reviewer" in result.output
        assert "API Key" not in result.output

    def test_change_role_json(self, mock_client):
        mock_client.admin_change_role.return_value = {
            "username": "myuser",
            "role": "admin",
            "api_key": "not-a-real-key",  # pragma: allowlist secret
        }
        result = runner.invoke(
            app, ["--json", "admin", "users", "change-role", "myuser", "admin"]
        )
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["role"] == "admin"


@pytest.mark.parametrize(
    ("option", "expected"),
    [
        ([], None),
        (["--can-use-server-providers"], True),
        (["--no-can-use-server-providers"], False),
    ],
)
def test_admin_users_approve_server_provider_grant(mock_client, option, expected):
    mock_client.approve_user.return_value = {"username": "alice"}
    result = runner.invoke(app, ["admin", "users", "approve", "alice", *option])
    assert result.exit_code == 0
    mock_client.approve_user.assert_called_once_with(
        "alice", can_use_server_providers=expected
    )


# --- Audit trail browsing (#379) -------------------------------------------


def test_admin_audit_list_prints_table(mock_client):
    mock_client.admin_list_audit.return_value = {
        "events": [
            {
                "created_at": "2026-04-18 10:00:00",
                "actor": "admin",
                "action": "admin.job_delete",
                "target_type": "job",
                "target_id": "job-1",
                "outcome": "success",
            }
        ],
        "total": 12,
        "limit": 50,
        "offset": 0,
    }
    result = runner.invoke(app, ["admin", "audit", "list"])
    assert result.exit_code == 0, result.output
    assert "admin.job_delete" in result.output
    assert "job:job-1" in result.output
    assert "TIME" in result.output
    assert "Showing 1 of 12 event(s)" in result.output


def test_admin_audit_list_prints_resolved_target_label(mock_client):
    mock_client.admin_list_audit.return_value = {
        "events": [
            {
                "created_at": "2026-04-18 10:00:00",
                "actor": "admin",
                "action": "admin.job_delete",
                "target_type": "job",
                "target_id": "job-1",
                "target_label": "my-job",
                "outcome": "success",
            }
        ],
        "total": 1,
        "limit": 50,
        "offset": 0,
    }
    result = runner.invoke(app, ["admin", "audit", "list"])
    assert result.exit_code == 0, result.output
    assert "my-job (job-1)" in result.output


def test_admin_audit_list_prints_comment_target_label(mock_client):
    mock_client.admin_list_audit.return_value = {
        "events": [
            {
                "created_at": "2026-04-18 10:00:00",
                "actor": "admin",
                "action": "comment.delete",
                "target_type": "comment",
                "target_id": "122",
                "target_label": "my-job",
                "outcome": "success",
            }
        ],
        "total": 1,
        "limit": 50,
        "offset": 0,
    }
    result = runner.invoke(app, ["admin", "audit", "list"])
    assert result.exit_code == 0, result.output
    assert "comment on my-job (comment 122)" in result.output


def test_admin_audit_list_prints_the_resolved_job_id_once(mock_client):
    """A by-name target's own text is the label: only the id is worth printing."""
    mock_client.admin_list_audit.return_value = {
        "events": [
            {
                "created_at": "2026-04-18 10:00:00",
                "actor": "admin",
                "action": "job.metadata_set",
                "target_type": "job",
                "target_id": "my-job",
                "target_job_id": "job-9",
                "target_label": "my-job",
                "outcome": "success",
            },
            {
                "created_at": "2026-04-18 10:00:01",
                "actor": "admin",
                "action": "job.metadata_delete",
                "target_type": "job",
                "target_id": "gone-job",
                "target_job_id": None,
                "target_label": "gone-job",
                "outcome": "success",
            },
        ],
        "total": 2,
        "limit": 50,
        "offset": 0,
    }
    result = runner.invoke(app, ["admin", "audit", "list"])
    assert result.exit_code == 0, result.output
    assert "my-job (job-9)" in result.output
    assert "my-job (my-job)" not in result.output
    assert "gone-job" in result.output


def test_admin_audit_list_passes_filters(mock_client):
    mock_client.admin_list_audit.return_value = {
        "events": [],
        "total": 0,
        "limit": 5,
        "offset": 10,
    }
    result = runner.invoke(
        app,
        [
            "admin",
            "audit",
            "list",
            "--actor",
            "alice",
            "--action",
            "auth.login",
            "--action",
            "user.job_delete",
            "--target-type",
            "job",
            "--target-id",
            "job-1",
            "--outcome",
            "denied",
            "--q",
            "cleanup",
            "--since",
            "2026-01-01T00:00:00Z",
            "--until",
            "2026-02-01T00:00:00Z",
            "--limit",
            "5",
            "--offset",
            "10",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.admin_list_audit.assert_called_once_with(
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
    assert "No results." in result.output


def test_admin_audit_list_passes_event_id(mock_client):
    """``--id`` is the evidence link target: one event, still a list."""
    mock_client.admin_list_audit.return_value = {
        "events": [
            {
                "id": 42,
                "created_at": "2026-04-18 10:00:00",
                "actor": "bob",
                "action": "user.job_delete",
                "target_type": "job",
                "target_id": "job-1",
                "outcome": "success",
            }
        ],
        "total": 1,
        "limit": 50,
        "offset": 0,
    }
    result = runner.invoke(app, ["admin", "audit", "list", "--id", "42"])
    assert result.exit_code == 0, result.output
    mock_client.admin_list_audit.assert_called_once_with(
        actor="",
        action=[],
        target_type="",
        target_id="",
        outcome="",
        q="",
        since="",
        until="",
        event_id=42,
        limit=50,
        offset=0,
    )
    assert "Showing 1 of 1 event(s)" in result.output


def test_admin_audit_list_json(mock_client):
    mock_client.admin_list_audit.return_value = {
        "events": [{"action": "auth.login", "actor": "admin"}],
        "total": 1,
        "limit": 50,
        "offset": 0,
    }
    result = runner.invoke(app, ["--json", "admin", "audit", "list"])
    assert result.exit_code == 0, result.output
    parsed = json.loads(result.output)
    assert parsed["total"] == 1
    assert parsed["events"][0]["action"] == "auth.login"


def test_admin_audit_list_rejects_limit_over_cap(mock_client):
    result = runner.invoke(app, ["admin", "audit", "list", "--limit", "501"])
    assert result.exit_code != 0


def test_admin_audit_actions_prints_table(mock_client):
    mock_client.admin_audit_actions.return_value = {
        "actions": [
            {
                "action": "auth.login",
                "label": "Auth Login",
                "count": 3,
                "last_seen": "2026-04-18 10:00:00",
            }
        ]
    }
    result = runner.invoke(app, ["admin", "audit", "actions"])
    assert result.exit_code == 0, result.output
    assert "Auth Login" in result.output
    assert "auth.login" in result.output


def test_admin_audit_actions_json(mock_client):
    mock_client.admin_audit_actions.return_value = {
        "actions": [{"action": "auth.login", "label": "Auth Login", "count": 3}]
    }
    result = runner.invoke(app, ["--json", "admin", "audit", "actions"])
    assert result.exit_code == 0, result.output
    parsed = json.loads(result.output)
    assert parsed["actions"][0]["label"] == "Auth Login"


def test_admin_audit_actions_empty(mock_client):
    mock_client.admin_audit_actions.return_value = {"actions": []}
    result = runner.invoke(app, ["admin", "audit", "actions"])
    assert result.exit_code == 0, result.output
    assert "No audit events recorded." in result.output


def test_admin_audit_verify_ok(mock_client):
    mock_client.admin_verify_audit.return_value = {
        "checked": 12,
        "legacy": 2,
        "ok": True,
        "first_broken_id": None,
    }
    result = runner.invoke(app, ["admin", "audit", "verify", "--limit", "20"])
    assert result.exit_code == 0, result.output
    assert "Audit chain OK: 12 event(s) verified, 2 legacy row(s) skipped" in (
        result.output
    )
    mock_client.admin_verify_audit.assert_called_once_with(limit=20)


def test_admin_audit_verify_reports_a_broken_chain(mock_client):
    mock_client.admin_verify_audit.return_value = {
        "checked": 3,
        "legacy": 0,
        "ok": False,
        "first_broken_id": 7,
    }
    result = runner.invoke(app, ["admin", "audit", "verify"])
    assert result.exit_code == 1
    assert "BROKEN at event 7" in result.output


def test_admin_audit_verify_json(mock_client):
    mock_client.admin_verify_audit.return_value = {
        "checked": 1,
        "legacy": 0,
        "ok": True,
        "first_broken_id": None,
    }
    result = runner.invoke(app, ["--json", "admin", "audit", "verify"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ok"] is True


def test_admin_audit_verify_json_exits_non_zero_on_a_broken_chain(mock_client):
    mock_client.admin_verify_audit.return_value = {
        "checked": 3,
        "legacy": 0,
        "ok": False,
        "first_broken_id": 7,
        "truncated": False,
        "truncated_before_id": None,
    }
    result = runner.invoke(app, ["--json", "admin", "audit", "verify"])
    assert result.exit_code == 1
    assert json.loads(result.output)["ok"] is False


def test_admin_audit_verify_json_exits_zero_when_truncated(mock_client):
    """A trail truncated by retention is not tampered, so the exit stays 0."""
    mock_client.admin_verify_audit.return_value = {
        "checked": 3,
        "legacy": 0,
        "ok": True,
        "first_broken_id": None,
        "truncated": True,
        "truncated_before_id": 11,
    }
    result = runner.invoke(app, ["--json", "admin", "audit", "verify"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["truncated"] is True


def test_admin_audit_verify_reports_truncation(mock_client):
    mock_client.admin_verify_audit.return_value = {
        "checked": 3,
        "legacy": 0,
        "ok": True,
        "first_broken_id": None,
        "truncated": True,
        "truncated_before_id": 11,
    }
    result = runner.invoke(app, ["admin", "audit", "verify"])
    assert result.exit_code == 0, result.output
    assert "Audit chain OK: 3 event(s) verified, truncated before event 11" in (
        result.output
    )


def test_admin_audit_export_writes_the_file(mock_client, tmp_path):
    mock_client.admin_export_audit.return_value = 42
    target = tmp_path / "audit.csv"
    result = runner.invoke(
        app,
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
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Saved 42 bytes" in result.output
    mock_client.admin_export_audit.assert_called_once_with(
        fmt="csv",
        output=str(target),
        actor="alice",
        action=["auth.login"],
        target_type="",
        target_id="",
        outcome="",
        q="",
        since="",
        until="",
    )


def test_admin_audit_export_defaults_to_stdout(mock_client):
    mock_client.admin_export_audit.return_value = 0
    result = runner.invoke(app, ["admin", "audit", "export"])
    assert result.exit_code == 0, result.output
    assert "Saved" not in result.output
    assert mock_client.admin_export_audit.call_args.kwargs["output"] == "-"
    assert mock_client.admin_export_audit.call_args.kwargs["fmt"] == "json"


def test_admin_audit_export_rejects_an_unknown_format(mock_client):
    result = runner.invoke(app, ["admin", "audit", "export", "--format", "xml"])
    assert result.exit_code == 1
    assert "Invalid --format" in result.output
    mock_client.admin_export_audit.assert_not_called()


def test_admin_audit_export_reports_an_api_error(mock_client):
    mock_client.admin_export_audit.side_effect = RootCozError(
        status_code=403, detail="Admin access required"
    )
    result = runner.invoke(app, ["admin", "audit", "export"])
    assert result.exit_code == 1
    assert "Admin access required" in result.output


def test_admin_models_free_list(mock_client):
    mock_client.admin_list_free_models.return_value = {
        "models": [{"provider": "EnMaaS", "model": "glm-5-3", "created_by": "admin"}]
    }
    result = runner.invoke(app, ["admin", "models", "free-list"])
    assert result.exit_code == 0
    mock_client.admin_list_free_models.assert_called_once()


# --- Server provider model spec parsing keeps colons in IDs (#347 review) ---


def test_admin_server_providers_models_keeps_colons_in_ids(mock_client):
    """Model IDs like llama3:8b keep their colons — ids pass through verbatim."""
    mock_client.admin_set_server_provider_models.return_value = {
        "models": [{"id": "llama3:8b", "included": True, "free": False}]
    }
    result = runner.invoke(
        app,
        [
            "admin",
            "server-providers",
            "models",
            "--provider",
            "ollama",
            "--models",
            "llama3:8b",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.admin_set_server_provider_models.assert_called_once_with(
        "ollama", [{"id": "llama3:8b", "included": True, "free": False}]
    )


def test_admin_server_providers_models_free_option_marks_pairs(mock_client):
    """--free selects the free subset; ids never carry marker syntax."""
    mock_client.admin_set_server_provider_models.return_value = {"models": []}
    result = runner.invoke(
        app,
        [
            "admin",
            "server-providers",
            "models",
            "--provider",
            "ollama",
            "--models",
            "llama3:8b,model,llama3:70b",
            "--free",
            "llama3:8b,llama3:70b",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.admin_set_server_provider_models.assert_called_once_with(
        "ollama",
        [
            {"id": "llama3:8b", "included": True, "free": True},
            {"id": "model", "included": True, "free": False},
            {"id": "llama3:70b", "included": True, "free": True},
        ],
    )


def test_admin_server_providers_models_free_entry_auto_included(mock_client):
    """A --free entry missing from --models is auto-included (free ⊆ included)."""
    mock_client.admin_set_server_provider_models.return_value = {"models": []}
    result = runner.invoke(
        app,
        [
            "admin",
            "server-providers",
            "models",
            "--provider",
            "google",
            "--models",
            "gemini-2.5-pro",
            "--free",
            "gemini-2.5-flash",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.admin_set_server_provider_models.assert_called_once_with(
        "google",
        [
            {"id": "gemini-2.5-pro", "included": True, "free": False},
            {"id": "gemini-2.5-flash", "included": True, "free": True},
        ],
    )


def test_admin_server_providers_models_openrouter_free_id_verbatim(mock_client):
    """Real ':free'-suffixed OpenRouter ids pass through verbatim (#347 r3).

    The trailing-:free marker syntax was removed exactly because it would
    mangle these ids into the paid base id; free selection is --free only.
    """
    mock_client.admin_set_server_provider_models.return_value = {"models": []}
    result = runner.invoke(
        app,
        [
            "admin",
            "server-providers",
            "models",
            "--provider",
            "openrouter",
            "--models",
            "meta-llama/llama-3-8b-instruct:free",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.admin_set_server_provider_models.assert_called_once_with(
        "openrouter",
        [
            {
                "id": "meta-llama/llama-3-8b-instruct:free",
                "included": True,
                "free": False,
            }
        ],
    )


def test_admin_server_providers_models_plain_id(mock_client):
    """A plain model id without colons parses unchanged and not free."""
    mock_client.admin_set_server_provider_models.return_value = {"models": []}
    result = runner.invoke(
        app,
        [
            "admin",
            "server-providers",
            "models",
            "--provider",
            "openai",
            "--models",
            "gpt-5.6-luna",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.admin_set_server_provider_models.assert_called_once_with(
        "openai", [{"id": "gpt-5.6-luna", "included": True, "free": False}]
    )


def test_admin_models_free_add(mock_client):
    mock_client.admin_list_free_models.return_value = {
        "models": [],
        "version": "v1",
    }
    mock_client.admin_set_free_models.return_value = {
        "models": [{"provider": "EnMaaS", "model": "glm-5-3"}]
    }
    result = runner.invoke(
        app,
        [
            "admin",
            "models",
            "free-add",
            "--provider",
            "EnMaaS",
            "--model",
            "glm-5-3",
        ],
    )
    assert result.exit_code == 0
    # The list fingerprint from the read guards the write against a
    # concurrent admin's change (409 instead of a silent lost update).
    mock_client.admin_set_free_models.assert_called_once_with(
        [{"provider": "EnMaaS", "model": "glm-5-3"}], "v1"
    )


def test_admin_models_free_add_existing_is_idempotent(mock_client):
    mock_client.admin_list_free_models.return_value = {
        "models": [{"provider": "EnMaaS", "model": "glm-5-3"}]
    }
    result = runner.invoke(
        app,
        [
            "admin",
            "models",
            "free-add",
            "--provider",
            "enmaas",
            "--model",
            "glm-5-3",
        ],
    )
    assert result.exit_code == 0
    mock_client.admin_set_free_models.assert_not_called()


def test_admin_models_free_add_json_emits_single_document(mock_client):
    import json as _json

    mock_client.admin_list_free_models.return_value = {"models": []}
    mock_client.admin_set_free_models.return_value = {
        "models": [{"provider": "EnMaaS", "model": "glm-5-3"}]
    }
    result = runner.invoke(
        app,
        [
            "admin",
            "models",
            "free-add",
            "--provider",
            "EnMaaS",
            "--model",
            "glm-5-3",
            "--json",
        ],
    )
    assert result.exit_code == 0
    # The read-modify-write GET must stay silent: stdout parses as exactly
    # one JSON document (two concatenated documents would raise).
    parsed = _json.loads(result.stdout)
    assert parsed["models"][0]["provider"] == "EnMaaS"


def test_admin_models_free_remove(mock_client):
    mock_client.admin_list_free_models.return_value = {
        "models": [
            {"provider": "EnMaaS", "model": "glm-5-3"},
            {"provider": "openai", "model": "gpt-5"},
        ],
        "version": "v2",
    }
    mock_client.admin_set_free_models.return_value = {
        "models": [{"provider": "openai", "model": "gpt-5"}]
    }
    result = runner.invoke(
        app,
        [
            "admin",
            "models",
            "free-remove",
            "--provider",
            "EnMaaS",
            "--model",
            "glm-5-3",
        ],
    )
    assert result.exit_code == 0
    mock_client.admin_set_free_models.assert_called_once_with(
        [{"provider": "openai", "model": "gpt-5"}], "v2"
    )


def test_admin_users_set_server_provider_grant(mock_client):
    mock_client.admin_set_can_use_server_providers.return_value = {
        "username": "alice",
        "can_use_server_providers": True,
    }
    result = runner.invoke(
        app, ["admin", "users", "set-can-use-server-providers", "alice", "true"]
    )
    assert result.exit_code == 0
    mock_client.admin_set_can_use_server_providers.assert_called_once_with(
        "alice", True
    )


class TestAdminUsersSetCanViewReports:
    def test_set_can_view_reports_true(self, mock_client):
        mock_client.admin_set_can_view_reports.return_value = {
            "username": "alice",
            "can_view_reports": True,
        }
        result = runner.invoke(
            app, ["admin", "users", "set-can-view-reports", "alice", "true"]
        )
        assert result.exit_code == 0
        mock_client.admin_set_can_view_reports.assert_called_once_with("alice", True)
        assert "can_view_reports=True" in result.output

    def test_set_can_view_reports_false(self, mock_client):
        mock_client.admin_set_can_view_reports.return_value = {
            "username": "alice",
            "can_view_reports": False,
        }
        result = runner.invoke(
            app, ["admin", "users", "set-can-view-reports", "alice", "false"]
        )
        assert result.exit_code == 0
        mock_client.admin_set_can_view_reports.assert_called_once_with("alice", False)

    def test_set_can_view_reports_invalid(self, mock_client):
        result = runner.invoke(
            app, ["admin", "users", "set-can-view-reports", "alice", "maybe"]
        )
        assert result.exit_code == 1
        mock_client.admin_set_can_view_reports.assert_not_called()


class TestAdminModelsRefreshCommand:
    def test_admin_models_refresh(self, mock_client):
        mock_client.refresh_ai_models.return_value = {
            "models": [
                {"id": "claude-sonnet-4", "name": "Claude Sonnet 4"},
                {"id": "gemini-2.5-pro", "name": "Gemini 2.5 Pro"},
            ],
            "count": 2,
        }
        result = runner.invoke(app, ["admin", "models", "refresh"])
        assert result.exit_code == 0
        mock_client.refresh_ai_models.assert_called_once()
        assert "2" in result.output

    def test_admin_models_refresh_json(self, mock_client):
        payload = {
            "models": [{"id": "claude-sonnet-4", "name": "Claude Sonnet 4"}],
            "count": 1,
        }
        mock_client.refresh_ai_models.return_value = payload
        result = runner.invoke(app, ["--json", "admin", "models", "refresh"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["count"] == 1

    def test_admin_models_refresh_error(self, mock_client):
        from rootcoz.cli.client import RootCozError

        mock_client.refresh_ai_models.side_effect = RootCozError(
            status_code=502, detail="Failed to refresh AI models from sidecar"
        )
        result = runner.invoke(app, ["admin", "models", "refresh"])
        assert result.exit_code == 1
        assert "Error" in result.output


class TestAdminSettingsCommand:
    def test_admin_settings_list(self, mock_client):
        mock_client.admin_list_settings.return_value = [
            {
                "env_var": "JENKINS_URL",
                "value": "http://jenkins",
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
        result = runner.invoke(app, ["admin", "settings", "list"])
        assert result.exit_code == 0
        assert "JENKINS_URL" in result.output
        assert "JIRA_URL" in result.output

    def test_admin_settings_list_category_filter(self, mock_client):
        mock_client.admin_list_settings.return_value = [
            {
                "env_var": "JENKINS_URL",
                "value": "http://jenkins",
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
        result = runner.invoke(
            app, ["admin", "settings", "list", "--category", "jenkins"]
        )
        assert result.exit_code == 0
        assert "JENKINS_URL" in result.output
        assert "JIRA_URL" not in result.output

    def test_admin_settings_list_json(self, mock_client):
        mock_client.admin_list_settings.return_value = [
            {
                "env_var": "JENKINS_URL",
                "value": "http://jenkins",
                "source": "env",
                "category": "jenkins",
            },
        ]
        result = runner.invoke(app, ["--json", "admin", "settings", "list"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]["env_var"] == "JENKINS_URL"

    def test_admin_settings_set(self, mock_client):
        mock_client.admin_set_setting.return_value = {
            "updated": {"jenkins_url": "http://new"}
        }
        result = runner.invoke(
            app, ["admin", "settings", "set", "JENKINS_URL", "http://new"]
        )
        assert result.exit_code == 0
        assert "Updated: jenkins_url" in result.output
        mock_client.admin_set_setting.assert_called_once_with(
            "jenkins_url", "http://new"
        )

    def test_admin_settings_set_json(self, mock_client):
        mock_client.admin_set_setting.return_value = {
            "updated": {"jenkins_url": "http://new"}
        }
        result = runner.invoke(
            app, ["--json", "admin", "settings", "set", "jenkins_url", "http://new"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["updated"]["jenkins_url"] == "http://new"

    def test_admin_settings_set_forwards_the_lockout_toggle(self, mock_client):
        """E2E-I09: the boolean takes the same path as every other setting."""
        mock_client.admin_set_setting.return_value = {
            "updated": ["login_lockout_enabled"]
        }
        result = runner.invoke(
            app, ["admin", "settings", "set", "LOGIN_LOCKOUT_ENABLED", "false"]
        )
        assert result.exit_code == 0
        mock_client.admin_set_setting.assert_called_once_with(
            "login_lockout_enabled", "false"
        )

    def test_admin_settings_reset(self, mock_client):
        mock_client.admin_reset_setting.return_value = {"reset": "jenkins_url"}
        result = runner.invoke(app, ["admin", "settings", "reset", "JENKINS_URL"])
        assert result.exit_code == 0
        assert "Reset: jenkins_url" in result.output
        mock_client.admin_reset_setting.assert_called_once_with("jenkins_url")

    def test_admin_settings_reset_json(self, mock_client):
        mock_client.admin_reset_setting.return_value = {"reset": "jenkins_url"}
        result = runner.invoke(
            app, ["--json", "admin", "settings", "reset", "jenkins_url"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["reset"] == "jenkins_url"

    def test_admin_settings_export_stdout(self, mock_client):
        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "exported_at": "2025-01-01T00:00:00+00:00",
            "settings": {"jenkins_url": "http://jenkins"},
        }
        result = runner.invoke(app, ["admin", "settings", "export"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["settings"] == {"jenkins_url": "http://jenkins"}
        mock_client.admin_export_settings.assert_called_once_with(
            include_sensitive=False
        )

    def test_admin_settings_export_file_and_sensitive(self, mock_client, tmp_path):
        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "exported_at": "2025-01-01T00:00:00+00:00",
            "settings": {"github_token": "gh-secret"},  # pragma: allowlist secret
            "warning": "This export contains decrypted secrets in plaintext.",
        }
        out = tmp_path / "settings.json"
        result = runner.invoke(
            app,
            [
                "admin",
                "settings",
                "export",
                "--include-sensitive",
                "--output",
                str(out),
            ],
        )
        assert result.exit_code == 0
        assert "Exported 1 settings" in result.output
        assert "secrets" in result.output
        mock_client.admin_export_settings.assert_called_once_with(
            include_sensitive=True
        )
        written = json.loads(out.read_text())
        assert written["settings"] == {"github_token": "gh-secret"}
        # The file can hold decrypted secrets — it must be owner-only
        assert out.stat().st_mode & 0o777 == 0o600

    def test_admin_settings_export_unwritable_output(self, mock_client, tmp_path):
        """Filesystem errors surface as a controlled CLI error, not a traceback."""
        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "settings": {},
        }
        out = tmp_path / "missing-dir" / "settings.json"
        result = runner.invoke(
            app, ["admin", "settings", "export", "--output", str(out)]
        )
        assert result.exit_code == 1
        assert "Error writing" in result.output
        assert not out.exists()

    def test_admin_settings_export_refuses_symlink_output(self, mock_client, tmp_path):
        """A symlink output is refused — following it would chmod whatever the
        link points at (#361 Qodo r2)."""
        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "settings": {},
        }
        target = tmp_path / "group-readable.json"
        target.write_text("keep")
        target.chmod(0o640)
        link = tmp_path / "link.json"
        link.symlink_to(target)
        result = runner.invoke(
            app, ["admin", "settings", "export", "--output", str(link)]
        )
        assert result.exit_code == 1
        assert "Error writing" in result.output
        # The symlink target keeps its content and its group-read mode
        assert target.read_text() == "keep"
        assert target.stat().st_mode & 0o777 == 0o640

    def test_admin_settings_export_replaces_existing_file(self, mock_client, tmp_path):
        """Exporting over an existing file replaces it atomically (0600, no
        leftovers) instead of truncating it in place."""
        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "settings": {"jenkins_url": "http://jenkins"},
        }
        out = tmp_path / "settings.json"
        out.write_text('{"old": true}')
        result = runner.invoke(
            app, ["admin", "settings", "export", "--output", str(out)]
        )
        assert result.exit_code == 0
        assert json.loads(out.read_text())["settings"] == {
            "jenkins_url": "http://jenkins"
        }
        assert out.stat().st_mode & 0o777 == 0o600
        # No temp file survives a successful export
        assert list(tmp_path.iterdir()) == [out]

    def test_admin_settings_export_mid_write_failure_preserves_existing(
        self, mock_client, tmp_path, monkeypatch
    ):
        """A failed write leaves the pre-existing export byte-identical and
        cleans up the temp file (PR #362 Qodo finding)."""
        mock_client.admin_export_settings.return_value = {
            "version": 1,
            "settings": {"jenkins_url": "http://jenkins"},
        }
        out = tmp_path / "settings.json"
        out.write_text('{"original": true}')
        original_bytes = out.read_bytes()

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
        result = runner.invoke(
            app, ["admin", "settings", "export", "--output", str(out)]
        )
        assert result.exit_code == 1
        assert "Error writing" in result.output
        assert out.read_bytes() == original_bytes
        # No temp file survives a failed export
        assert list(tmp_path.iterdir()) == [out]

    def test_admin_settings_import(self, mock_client, tmp_path):
        mock_client.admin_import_settings.return_value = {
            "applied": {"jenkins_url": {"from": "http://old", "to": "http://new"}},
            "unchanged": ["ai_call_timeout"],
            "restart_required": ["log_level"],
        }
        doc = tmp_path / "export.json"
        doc.write_text(
            json.dumps({"version": 1, "settings": {"jenkins_url": "http://new"}})
        )
        result = runner.invoke(
            app, ["admin", "settings", "import", "--input", str(doc)]
        )
        assert result.exit_code == 0
        assert "http://old" in result.output
        assert "1 setting(s) applied, 1 unchanged" in result.output
        assert "Restart required for: log_level" in result.output
        mock_client.admin_import_settings.assert_called_once_with(
            {"version": 1, "settings": {"jenkins_url": "http://new"}},
            dry_run=False,
        )

    def test_admin_settings_import_dry_run(self, mock_client, tmp_path):
        mock_client.admin_import_settings.return_value = {
            "applied": {"jenkins_url": {"from": None, "to": "http://new"}},
            "unchanged": [],
            "restart_required": [],
            "dry_run": True,
        }
        doc = tmp_path / "export.json"
        doc.write_text(json.dumps({"version": 1, "settings": {}}))
        result = runner.invoke(
            app,
            ["admin", "settings", "import", "--input", str(doc), "--dry-run"],
        )
        assert result.exit_code == 0
        assert "would be applied" in result.output
        mock_client.admin_import_settings.assert_called_once_with(
            {"version": 1, "settings": {}}, dry_run=True
        )

    def test_admin_settings_import_missing_file(self, mock_client, tmp_path):
        result = runner.invoke(
            app,
            ["admin", "settings", "import", "--input", str(tmp_path / "nope.json")],
        )
        assert result.exit_code == 1
        assert "Error reading" in result.output

    def test_admin_settings_import_invalid_utf8(self, mock_client, tmp_path):
        """Invalid encoding surfaces as a controlled CLI error (a
        UnicodeDecodeError is a ValueError, not an OSError)."""
        doc = tmp_path / "export.json"
        doc.write_bytes(b"\xff\xfe not utf-8")
        result = runner.invoke(
            app,
            ["admin", "settings", "import", "--input", str(doc)],
        )
        assert result.exit_code == 1
        assert "Error reading" in result.output
        mock_client.admin_import_settings.assert_not_called()

    @pytest.mark.parametrize("content", ["[]", "null", '"a string"'])
    def test_admin_settings_import_non_object_document(
        self, mock_client, tmp_path, content
    ):
        """A non-object document is a controlled CLI error, not a crash in
        the client's mapping expansion."""
        doc = tmp_path / "export.json"
        doc.write_text(content)

        def handler(request):
            raise AssertionError("request must not be sent")

        # A real client (mock transport): the mocked admin_import_settings
        # would happily accept a list — the guard lives in the client.
        real_client = make_test_client(handler)
        with patch("rootcoz.cli.main._get_client", return_value=real_client):
            result = runner.invoke(
                app,
                ["admin", "settings", "import", "--input", str(doc)],
            )
        assert result.exit_code == 1
        assert "JSON object" in result.output

    def test_admin_settings_test(self, mock_client):
        mock_client.test_integration.return_value = {
            "ok": True,
            "message": "Jenkins reachable and credentials valid",
            "details": {"authenticated_user": "testuser"},
        }
        result = runner.invoke(app, ["admin", "settings", "test", "JENKINS"])
        assert result.exit_code == 0
        assert "OK" in result.output
        assert "Jenkins reachable" in result.output
        assert "authenticated_user: testuser" in result.output
        mock_client.test_integration.assert_called_once_with("jenkins")

    def test_admin_settings_test_failure(self, mock_client):
        mock_client.test_integration.return_value = {
            "ok": False,
            "message": "Jenkins connection failed: connection refused",
        }
        result = runner.invoke(app, ["admin", "settings", "test", "jenkins"])
        assert result.exit_code == 1
        assert "FAILED" in result.output
        assert "connection refused" in result.output

    def test_admin_settings_test_json_failure_exits_nonzero(self, mock_client):
        """--json mode still exits 1 when the connection test fails."""
        mock_client.test_integration.return_value = {
            "ok": False,
            "message": "Jenkins connection failed: connection refused",
        }
        result = runner.invoke(app, ["--json", "admin", "settings", "test", "jenkins"])
        assert result.exit_code == 1
        parsed = json.loads(result.output)
        assert parsed["ok"] is False
        assert parsed["message"] == "Jenkins connection failed: connection refused"

    def test_admin_settings_test_json(self, mock_client):
        mock_client.test_integration.return_value = {
            "ok": True,
            "message": "GitHub connection successful",
            "details": {"login": "octocat"},
        }
        result = runner.invoke(app, ["--json", "admin", "settings", "test", "github"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["ok"] is True
        assert parsed["details"] == {"login": "octocat"}


class TestUserTokensTestCommand:
    """Tests for `rootcoz user tokens test` (#537)."""

    def test_success_prints_the_result(self, mock_client):
        mock_client.test_user_token.return_value = {
            "ok": True,
            "message": "GitHub connection successful",
            "details": {"login": "octocat"},
        }
        result = runner.invoke(app, ["user", "tokens", "test", "GITHUB"])
        assert result.exit_code == 0
        assert "OK" in result.output
        assert "GitHub connection successful" in result.output
        assert "login: octocat" in result.output
        # The integration is lowercased before it reaches the client.
        mock_client.test_user_token.assert_called_once_with("github")

    def test_failure_exits_nonzero(self, mock_client):
        """The endpoint answers HTTP 200 — the exit code carries the failure."""
        mock_client.test_user_token.return_value = {
            "ok": False,
            "message": "GitHub connection failed: authentication failed (HTTP 401)",
        }
        result = runner.invoke(app, ["user", "tokens", "test", "github"])
        assert result.exit_code == 1
        assert "FAILED" in result.output
        assert "authentication failed" in result.output

    def test_json_failure_exits_nonzero(self, mock_client):
        mock_client.test_user_token.return_value = {
            "ok": False,
            "message": "Jira token is required. Set up your token in Profile Settings.",
        }
        result = runner.invoke(app, ["--json", "user", "tokens", "test", "jira"])
        assert result.exit_code == 1
        parsed = json.loads(result.output)
        assert parsed["ok"] is False
        assert "Profile Settings" in parsed["message"]
        mock_client.test_user_token.assert_called_once_with("jira")


class TestTokenUsageCommand:
    def test_token_usage_summary_default(self, mock_client):
        """No flags → summary mode."""
        mock_client.get_token_usage_summary.return_value = {
            "today": {"calls": 10, "tokens": 5000, "cost_usd": 0.05},
            "this_week": {"calls": 50, "tokens": 25000, "cost_usd": 0.25},
            "this_month": {"calls": 200, "tokens": 100000, "cost_usd": 1.00},
            "top_models": [
                {"model": "claude-sonnet", "calls": 100, "cost_usd": 0.50},
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage"])
        assert result.exit_code == 0
        assert "Today" in result.output
        assert "This Week" in result.output
        assert "This Month" in result.output
        assert "claude-sonnet" in result.output
        mock_client.get_token_usage_summary.assert_called_once()

    def test_token_usage_reports_unknown_pricing_as_a_floor(self, mock_client):
        """Unpriced spend prints a $0.00 floor with its disclosure, never N/A."""
        mock_client.get_token_usage_summary.return_value = {
            "today": {
                "calls": 3,
                "tokens": 900,
                "cost_usd": 0.0,
                "priced_calls": 0,
                "cost_partial": 1,
            },
            "top_models": [
                {
                    "model": "key-discovered",
                    "calls": 3,
                    "cost_usd": 0.0,
                    "priced_calls": 0,
                    "cost_partial": 1,
                },
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage"])
        assert result.exit_code == 0
        assert "N/A" not in result.output
        assert "$0.00" in result.output
        assert "0/3 calls have a recorded price" in result.output
        assert "lower bound" in result.output

    def test_token_usage_marks_partial_prompt_cost(self, mock_client):
        """A cost covering only some turns is labelled a lower bound."""
        mock_client.get_token_usage.return_value = {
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
        }
        result = runner.invoke(app, ["admin", "token-usage", "--group-by", "model"])
        assert result.exit_code == 0
        assert "lower bound" in result.output

    def test_token_usage_breakdown_row_discloses_partial_group(self, mock_client):
        """A partially priced group is labelled a lower bound, not a plain amount."""
        mock_client.get_token_usage.return_value = {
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
                },
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--group-by", "model"])
        assert result.exit_code == 0
        assert "lower bound" in result.output

    def test_token_usage_labels_unpriced_floor_as_lower_bound(self, mock_client):
        """Unpriced-only spend is a $0.00 floor, disclosed as a lower bound."""
        mock_client.get_token_usage_summary.return_value = {
            "today": {
                "calls": 3,
                "tokens": 900,
                "cost_usd": 0.0,
                "priced_calls": 0,
                "cost_partial": 1,
            },
        }
        result = runner.invoke(app, ["admin", "token-usage"])
        assert result.exit_code == 0
        assert "N/A" not in result.output
        assert "lower bound" in result.output

    def test_token_usage_summary_json(self, mock_client):
        mock_client.get_token_usage_summary.return_value = {
            "today": {"calls": 10},
        }
        result = runner.invoke(app, ["--json", "admin", "token-usage"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["today"]["calls"] == 10

    def test_token_usage_with_group_by(self, mock_client):
        """--group-by triggers filtered mode, not summary."""
        mock_client.get_token_usage.return_value = {
            "total_calls": 5,
            "total_input_tokens": 1000,
            "total_output_tokens": 500,
            "total_cache_read_tokens": 200,
            "total_cache_write_tokens": 100,
            "total_cost_usd": 0.10,
            "total_duration_ms": 5000,
            "breakdown": [
                {
                    "group_key": "claude",
                    "call_count": 3,
                    "cost_usd": 0.06,
                    "avg_duration_ms": 800,
                },
                {
                    "group_key": "gemini",
                    "call_count": 2,
                    "cost_usd": 0.04,
                    "avg_duration_ms": 600,
                },
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--group-by", "provider"])
        assert result.exit_code == 0
        assert "Total calls: 5" in result.output
        assert "claude" in result.output
        assert "gemini" in result.output
        mock_client.get_token_usage.assert_called_once_with(
            start_date=None,
            end_date=None,
            ai_provider=None,
            ai_model=None,
            call_type=None,
            group_by="provider",
            credential_source=None,
            username=None,
            search=None,
        )

    def test_token_usage_admin_new_flags_and_metrics(self, mock_client):
        """--credential-source, --username, --search, cache hit %, share %, and readable job labels."""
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
                    "group_key": "uuid-1",
                    "job_name": "mtv-e2e",
                    "build_number": 99,
                    "call_count": 3,
                    "cost_usd": 0.50,
                    "avg_duration_ms": 1000,
                    "cache_hit_pct": 80.0,
                    "share_pct": 100.0,
                },
            ],
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "token-usage",
                "--credential-source",
                "user",
                "--username",
                "alice",
                "--search",
                "mtv",
                "--group-by",
                "job",
            ],
        )
        assert result.exit_code == 0
        assert "Cache hit: 80.0%" in result.output
        assert "mtv-e2e #99" in result.output
        assert "cache 80.0%" in result.output
        assert "share 100.0%" in result.output
        mock_client.get_token_usage.assert_called_once_with(
            start_date=None,
            end_date=None,
            ai_provider=None,
            ai_model=None,
            call_type=None,
            group_by="job",
            credential_source="user",
            username="alice",
            search="mtv",
        )

    def test_token_usage_invalid_credential_source(self, mock_client):
        result = runner.invoke(
            app, ["admin", "token-usage", "--credential-source", "bogus"]
        )
        assert result.exit_code == 1
        assert "Invalid --credential-source" in result.output

    def test_user_token_usage_default_and_job(self, mock_client):
        """`rootcoz user token-usage` calls personal user endpoints."""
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
        result = runner.invoke(
            app, ["user", "token-usage", "--group-by", "model", "--search", "sonnet"]
        )
        assert result.exit_code == 0
        assert "Cache hit: 50.0%" in result.output
        assert "claude / sonnet" in result.output
        mock_client.get_user_token_usage.assert_called_once_with(
            start_date=None,
            end_date=None,
            ai_provider=None,
            ai_model=None,
            call_type=None,
            search="sonnet",
            group_by="model",
        )

        mock_client.get_user_token_usage_for_job.return_value = {
            "job_id": "job-u1",
            "records": [
                {
                    "call_type": "chat",
                    "ai_provider": "claude",
                    "ai_model": "sonnet",
                    "credential_source": "user",
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cost_usd": 0.05,
                    "duration_ms": 500,
                }
            ],
        }
        job_res = runner.invoke(app, ["user", "token-usage", "--job-id", "job-u1"])
        assert job_res.exit_code == 0
        assert "Job: job-u1" in job_res.output
        mock_client.get_user_token_usage_for_job.assert_called_once_with("job-u1")

    def test_user_token_usage_error_hints_do_not_demand_admin(self, mock_client):
        """Viewer/user token-usage 401/403 hints must not demand admin access."""
        mock_client.get_user_token_usage.side_effect = RootCozError(401, "Unauthorized")
        res_401 = runner.invoke(app, ["user", "token-usage"])
        assert res_401.exit_code == 1
        assert "as admin" not in res_401.output
        assert "ROOTCOZ_API_KEY" in res_401.output

        mock_client.get_user_token_usage.side_effect = RootCozError(403, "Forbidden")
        res_403 = runner.invoke(app, ["user", "token-usage"])
        assert res_403.exit_code == 1
        assert "requires admin access" not in res_403.output

    def test_token_usage_period_today(self, mock_client):
        """--period today sets start_date and uses filtered mode."""
        mock_client.get_token_usage.return_value = {
            "total_calls": 2,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cache_read_tokens": 0,
            "total_cache_write_tokens": 0,
            "total_cost_usd": 0.0,
            "total_duration_ms": 0,
            "breakdown": [],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--period", "today"])
        assert result.exit_code == 0
        # Should have called get_token_usage (not summary) because period sets start_date
        mock_client.get_token_usage.assert_called_once()
        call_kwargs = mock_client.get_token_usage.call_args[1]
        assert call_kwargs["start_date"] is not None

    def test_token_usage_job_id(self, mock_client):
        """--job-id fetches per-job usage."""
        mock_client.get_token_usage_for_job.return_value = {
            "job_id": "abc-123",
            "records": [
                {
                    "call_type": "analysis",
                    "ai_provider": "claude",
                    "ai_model": "sonnet",
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cost_usd": 0.01,
                    "duration_ms": 1200,
                },
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--job-id", "abc-123"])
        assert result.exit_code == 0
        assert "Job: abc-123" in result.output
        assert "analysis" in result.output
        assert "claude" in result.output
        mock_client.get_token_usage_for_job.assert_called_once_with("abc-123")

    def test_token_usage_job_discloses_an_unpriced_call(self, mock_client):
        """A per-call NULL price is unknown, not free, so the line must say so.

        Only aggregate totals coerce unpriced calls to $0, and those carry a
        partial note. A per-call line has no such disclosure, so it states it.
        """
        mock_client.get_token_usage_for_job.return_value = {
            "job_id": "abc-123",
            "records": [
                {
                    "call_type": "analysis",
                    "ai_provider": "openrouter",
                    "ai_model": "key-discovered",
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cost_usd": None,
                    "duration_ms": 1200,
                },
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--job-id", "abc-123"])
        assert result.exit_code == 0
        assert "(no recorded price)" in result.output

    def test_token_usage_job_keeps_a_priced_call_undisclosed(self, mock_client):
        """A priced call prints its figure with no unpriced-call caveat."""
        mock_client.get_token_usage_for_job.return_value = {
            "job_id": "abc-123",
            "records": [
                {
                    "call_type": "analysis",
                    "ai_provider": "claude",
                    "ai_model": "sonnet",
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cost_usd": 0.01,
                    "duration_ms": 1200,
                },
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--job-id", "abc-123"])
        assert result.exit_code == 0
        assert "$0.0100" in result.output
        assert "(no recorded price)" not in result.output

    def test_token_usage_job_discloses_a_free_zero_call(self, mock_client):
        """A numeric $0 from a free model is a complete figure, not an unknown one."""
        mock_client.get_token_usage_for_job.return_value = {
            "job_id": "abc-123",
            "records": [
                {
                    "call_type": "analysis",
                    "ai_provider": "openrouter",
                    "ai_model": "stealth/space-bunny-alpha",
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cost_usd": 0,
                    "cost_partial": False,
                    "duration_ms": 1200,
                },
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--job-id", "abc-123"])
        assert result.exit_code == 0
        assert "$0.0000" in result.output
        assert "(no recorded price)" not in result.output

    def test_token_usage_job_id_json(self, mock_client):
        mock_client.get_token_usage_for_job.return_value = {
            "job_id": "abc-123",
            "records": [],
        }
        result = runner.invoke(
            app, ["--json", "admin", "token-usage", "--job-id", "abc-123"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["job_id"] == "abc-123"

    def test_token_usage_csv_format(self, mock_client):
        mock_client.get_token_usage.return_value = {
            "total_calls": 1,
            "breakdown": [
                {"group_key": "claude", "call_count": 1, "cost_usd": 0.01},
            ],
        }
        result = runner.invoke(
            app,
            ["admin", "token-usage", "--group-by", "provider", "--format", "csv"],
        )
        assert result.exit_code == 0
        assert "group_key" in result.output  # CSV header
        assert "claude" in result.output

    def test_token_usage_error_403(self, mock_client):
        mock_client.get_token_usage_summary.side_effect = RootCozError(
            status_code=403, detail="Admin access required"
        )
        result = runner.invoke(app, ["admin", "token-usage"])
        assert result.exit_code == 1

    def test_token_usage_with_provider_filter(self, mock_client):
        """--provider triggers filtered mode."""
        mock_client.get_token_usage.return_value = {
            "total_calls": 3,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cache_read_tokens": 0,
            "total_cache_write_tokens": 0,
            "total_cost_usd": 0.0,
            "total_duration_ms": 0,
            "breakdown": [],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--provider", "claude"])
        assert result.exit_code == 0
        mock_client.get_token_usage.assert_called_once()
        call_kwargs = mock_client.get_token_usage.call_args[1]
        assert call_kwargs["ai_provider"] == "claude"

    def test_token_usage_job_cost_none(self, mock_client):
        """cost_usd=None is counted as $0 in the per-job total, not dropped."""
        mock_client.get_token_usage_for_job.return_value = {
            "job_id": "x",
            "records": [
                {
                    "call_type": "analysis",
                    "ai_provider": "claude",
                    "ai_model": "sonnet",
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cost_usd": None,
                    "duration_ms": 500,
                },
            ],
        }
        result = runner.invoke(app, ["admin", "token-usage", "--job-id", "x"])
        assert result.exit_code == 0
        assert "N/A" not in result.output
        assert "$0.0000" in result.output


class TestAnalyzeCommentIntentCommand:
    def test_analyze_comment_intent(self, mock_client):
        mock_client.analyze_comment_intent.return_value = {
            "suggests_reviewed": True,
            "reason": "Bug filed with link",
        }
        result = runner.invoke(
            app, ["analyze-comment-intent", "Filed JIRA-123 for this"]
        )
        assert result.exit_code == 0
        assert "True" in result.output
        assert "Bug filed with link" in result.output

    def test_analyze_comment_intent_not_reviewed(self, mock_client):
        mock_client.analyze_comment_intent.return_value = {
            "suggests_reviewed": False,
            "reason": "",
        }
        result = runner.invoke(
            app, ["analyze-comment-intent", "Can someone check the logs?"]
        )
        assert result.exit_code == 0
        assert "False" in result.output

    def test_analyze_comment_intent_json(self, mock_client):
        expected = {"suggests_reviewed": True, "reason": "Fix merged"}
        mock_client.analyze_comment_intent.return_value = expected
        result = runner.invoke(
            app, ["--json", "analyze-comment-intent", "Fixed in commit abc123"]
        )
        assert result.exit_code == 0
        assert json.loads(result.output) == expected

    def test_analyze_comment_intent_with_ai_options(self, mock_client):
        mock_client.analyze_comment_intent.return_value = {
            "suggests_reviewed": True,
            "reason": "Bug filed",
        }
        result = runner.invoke(
            app,
            [
                "analyze-comment-intent",
                "Filed JIRA-123",
                "--ai-provider",
                "claude",
                "--ai-model",
                "claude-sonnet-4-20250514",
            ],
        )
        assert result.exit_code == 0
        mock_client.analyze_comment_intent.assert_called_once_with(
            comment="Filed JIRA-123",
            job_id="",
            ai_provider="claude",
            ai_model="claude-sonnet-4-20250514",
        )


class TestApiKeyOption:
    def test_api_key_passed_to_client(self):
        """--api-key should cause _get_client to create client with api_key."""
        with (
            patch.dict(
                os.environ,
                {"ROOTCOZ_SERVER": _TEST_SERVER, "ROOTCOZ_USERNAME": ""},
                clear=True,
            ),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=_TEST_SERVER),
            ),
            patch("rootcoz.cli.main.RootCozClient") as mock_cls,
        ):
            mock_instance = MagicMock()
            mock_instance.health.return_value = {"status": "healthy"}
            mock_cls.return_value = mock_instance
            result = runner.invoke(
                app,
                ["--api-key", "my-secret-key", "health"],
            )
            assert result.exit_code == 0
            mock_cls.assert_called_once_with(
                server_url=_TEST_SERVER,
                username="",
                verify_ssl=True,
                api_key="my-secret-key",  # pragma: allowlist secret
            )

    def test_api_key_from_config(self):
        """api_key from config should be used when --api-key is not given."""
        cfg = ServerConfig(
            url=_TEST_SERVER,
            api_key="config-key",  # pragma: allowlist secret
        )
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main.RootCozClient") as mock_cls,
        ):
            mock_instance = MagicMock()
            mock_instance.health.return_value = {"status": "healthy"}
            mock_cls.return_value = mock_instance
            result = runner.invoke(app, ["health"])
            assert result.exit_code == 0
            mock_cls.assert_called_once_with(
                server_url=_TEST_SERVER,
                username="",
                verify_ssl=True,
                api_key="config-key",  # pragma: allowlist secret
            )

    def test_cli_api_key_overrides_config(self):
        """CLI --api-key should override config api_key."""
        cfg = ServerConfig(
            url=_TEST_SERVER,
            api_key="config-key",  # pragma: allowlist secret
        )
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=cfg,
            ),
            patch("rootcoz.cli.main.RootCozClient") as mock_cls,
        ):
            mock_instance = MagicMock()
            mock_instance.health.return_value = {"status": "healthy"}
            mock_cls.return_value = mock_instance
            result = runner.invoke(
                app,
                ["--api-key", "cli-key", "health"],
            )
            assert result.exit_code == 0
            mock_cls.assert_called_once_with(
                server_url=_TEST_SERVER,
                username="",
                verify_ssl=True,
                api_key="cli-key",  # pragma: allowlist secret
            )


def _preparing(session: bool = False) -> dict:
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


def _ready(session: bool = True) -> dict:
    return {**_preparing(session=session), "preparing": None}


def _long_transcript(reply_id: int = 249) -> Callable[..., dict]:
    """A 250-row transcript whose turn's own rows sit on the last page only.

    A single 200-row page cannot hold the newest rows, so a reader that always
    asks for the first page never sees the reply or its notice.
    """

    def page(limit: int = 200, offset: int = 0) -> dict:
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
                    "content": (
                        "This reply may be incomplete — the AI provider reported: 503"
                    ),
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


class TestChatCommands:
    def test_chat_init_waits_for_session(self, mock_client):
        """A 202 is accepted, and readiness means no preparation *and* a session.

        The re-used-session case is why ``active_session`` alone is not enough: a
        second Start seeds the phase and then clones for minutes with a session
        already present, so an early exit would make the next ``chat send`` collect
        the new ``425``.
        """
        mock_client.init_chat.return_value = {
            "ready": False,
            "preparing": {"phase": "preparing", "detail": ""},
        }
        mock_client.get_chat_history.side_effect = [
            _preparing(session=True),
            _preparing(session=True),
            _ready(),
        ]
        with patch("time.sleep"):
            result = runner.invoke(
                app, ["chat", "init", "job-1", "--provider", "openai", "--model", "m"]
            )
        assert result.exit_code == 0
        mock_client.init_chat.assert_called_once_with("job-1", "openai", "m")
        assert "Ready: True" in result.output
        assert "Chat started" in result.output
        assert "openai / m" in result.output
        assert mock_client.get_chat_history.call_count == 3

    def test_chat_init_human_only_reports_active_session(self, mock_client):
        """Human output names the pair, and says so only when a session exists."""
        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.return_value = _ready()
        with patch("time.sleep"):
            started = runner.invoke(
                app, ["chat", "init", "job-1", "-p", "openai", "-m", "m"]
            )
        assert "Ready: True" in started.output
        assert "Chat started (openai / m)" in started.output
        assert "session-123" not in started.output

        # A preparation that never becomes ready is not reported as started.
        mock_client.get_chat_history.return_value = _preparing(session=False)
        with patch("time.sleep"):
            waiting = runner.invoke(
                app, ["chat", "init", "job-2", "-p", "openai", "-m", "m"]
            )
        assert "Timed out" in waiting.stderr
        assert "not started" in waiting.output.lower()

    def test_chat_init_times_out_with_the_budget(self, mock_client):
        """The wait is bounded by ``CHAT_WAIT_SECONDS``, fails, and says so."""
        from rootcoz.cli import main as cli_main

        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.return_value = _preparing(session=True)
        with patch("time.sleep"):
            result = runner.invoke(
                app, ["chat", "init", "job-1", "-p", "openai", "-m", "m"]
            )
        assert result.exit_code == 1, "a chat that never became ready is a failure"
        assert mock_client.get_chat_history.call_count == cli_main.CHAT_WAIT_SECONDS
        # stderr, so a --json caller still gets one clean document on stdout.
        assert "Timed out" in result.stderr
        assert "Timed out" not in result.stdout
        assert cli_main.CHAT_WAIT_SECONDS > 120

    def test_chat_init_stops_waiting_on_a_revoked_grant(self, mock_client):
        """A 403 while polling is the answer, not 600 retries of it."""

        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.side_effect = RootCozError(
            status_code=403, detail="Forbidden"
        )
        with patch("time.sleep"):
            result = runner.invoke(
                app, ["chat", "init", "job-1", "-p", "openai", "-m", "m"]
            )
        assert result.exit_code == 1
        assert mock_client.get_chat_history.call_count == 1
        assert "Forbidden" in result.stderr
        assert "Timed out" not in result.stderr

    def test_chat_init_reports_failure(self, mock_client):
        """A preparation that ends with a failed row is a failure, not "not started"."""
        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.return_value = {
            "messages": [
                {
                    "role": "assistant",
                    "content": "The chat workspace could not be prepared. Start it again.",
                    "status": "failed",
                }
            ],
            "total": 1,
            "preparing": None,
            "active_session": None,
        }
        with patch("time.sleep"):
            result = runner.invoke(
                app, ["chat", "init", "job-1", "-p", "openai", "-m", "m"]
            )
        assert result.exit_code == 1
        assert "The chat workspace could not be prepared" in result.output

    def test_chat_init_json(self, mock_client):
        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.return_value = _ready()
        with patch("time.sleep"):
            result = runner.invoke(
                app,
                ["--json", "chat", "init", "job-1", "-p", "openai", "-m", "m"],
            )
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["ready"] is True
        assert payload["ai_provider"] == "openai"
        assert payload["ai_model"] == "m"
        assert payload["error"] is None
        mock_client.init_chat.assert_called_once_with("job-1", "openai", "m")

    def test_chat_init_json_timeout_keeps_stdout_parseable(self, mock_client):
        """The timeout sentence goes to stderr, so ``--json`` output stays one document."""
        mock_client.init_chat.return_value = {"ready": False, "preparing": {}}
        mock_client.get_chat_history.return_value = _preparing(session=True)
        with patch("time.sleep"):
            result = runner.invoke(
                app,
                ["--json", "chat", "init", "job-1", "-p", "openai", "-m", "m"],
            )
        assert result.exit_code == 1
        assert json.loads(result.stdout)["ready"] is False
        assert "Timed out" in result.stderr

    def test_chat_history(self, mock_client):
        mock_client.get_chat_history.return_value = {
            "messages": [
                {
                    "role": "user",
                    "content": "Why did this fail?",
                    "created_at": "2025-01-01T00:00:00",
                },
                {
                    "role": "assistant",
                    "content": "DNS timeout.",
                    "created_at": "2025-01-01T00:00:01",
                },
            ],
            "total": 2,
        }
        result = runner.invoke(app, ["chat", "history", "job-1"])
        assert result.exit_code == 0
        assert "[USER]" in result.output
        assert "[ASSISTANT]" in result.output
        assert "DNS timeout." in result.output
        mock_client.get_chat_history.assert_called_once_with("job-1", limit=200)

    def test_chat_history_with_limit(self, mock_client):
        mock_client.get_chat_history.return_value = {
            "messages": [],
            "total": 0,
        }
        result = runner.invoke(app, ["chat", "history", "job-1", "--limit", "10"])
        assert result.exit_code == 0
        assert "No chat messages" in result.output
        mock_client.get_chat_history.assert_called_once_with("job-1", limit=10)

    def test_chat_history_json(self, mock_client):
        payload = {
            "messages": [{"role": "user", "content": "hello"}],
            "total": 1,
        }
        mock_client.get_chat_history.return_value = payload
        result = runner.invoke(app, ["--json", "chat", "history", "job-1"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["total"] == 1
        assert parsed["messages"][0]["role"] == "user"

    def test_chat_send(self, mock_client):
        mock_client.send_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "Why did this test fail?",
                "status": "completed",
            },
        }
        mock_client.get_chat_history.return_value = {
            "messages": [
                {
                    "id": 2,
                    "role": "assistant",
                    "content": "The test failed because of a null pointer.",
                    "status": "completed",
                }
            ],
            "total": 1,
        }
        with patch("time.sleep"):
            result = runner.invoke(
                app, ["chat", "send", "job-1", "Why did this test fail?"]
            )
        assert result.exit_code == 0
        mock_client.send_chat_message.assert_called_once_with(
            "job-1",
            "Why did this test fail?",
            ai_provider="",
            ai_model="",
        )
        assert "The test failed because of a null pointer." in result.output

    def test_chat_send_prints_the_turn_warning_under_the_reply(self, mock_client):
        """A partial reply is announced where the reader actually reads it."""
        mock_client.send_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "q",
                "status": "completed",
            },
        }
        mock_client.get_chat_history.return_value = {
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
                    "content": "This reply may be incomplete — the AI provider reported: 503",
                },
            ],
            "total": 2,
        }
        with patch("time.sleep"):
            result = runner.invoke(app, ["chat", "send", "job-1", "q"])
        assert result.exit_code == 0
        assert "partial answer" in result.output
        assert "Note: This reply may be incomplete" in result.output

    def test_chat_send_prints_the_turn_warning_from_the_last_page(self, mock_client):
        """A transcript longer than one page still shows the partial-reply note."""
        mock_client.send_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "q",
                "status": "completed",
            },
        }
        mock_client.get_chat_history.side_effect = _long_transcript()
        with patch("time.sleep"):
            result = runner.invoke(app, ["chat", "send", "job-1", "q"])
        assert result.exit_code == 0
        assert "partial answer" in result.output
        assert "Note: This reply may be incomplete" in result.output

    def test_chat_send_keeps_the_reply_when_the_warning_read_fails(self, mock_client):
        """The notice lookup is best effort: a lost page must not undo the answer."""
        mock_client.send_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "q",
                "status": "completed",
            },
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
            result = runner.invoke(app, ["chat", "send", "job-1", "q"])
        assert result.exit_code == 0
        assert "the answer" in result.output

    def test_chat_send_with_ai_config(self, mock_client):
        mock_client.send_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "Explain the error",
                "status": "completed",
            },
        }
        mock_client.get_chat_history.return_value = {
            "messages": [
                {
                    "id": 2,
                    "role": "assistant",
                    "content": "The error is caused by a missing import.",
                    "status": "completed",
                }
            ],
            "total": 1,
        }
        with patch("time.sleep"):
            result = runner.invoke(
                app,
                [
                    "chat",
                    "send",
                    "job-1",
                    "Explain the error",
                    "--provider",
                    "claude",
                    "--model",
                    "opus-4",
                ],
            )
        assert result.exit_code == 0
        mock_client.send_chat_message.assert_called_once_with(
            "job-1",
            "Explain the error",
            ai_provider="claude",
            ai_model="opus-4",
        )
        assert "The error is caused by a missing import." in result.output

    def test_chat_send_waits_past_the_old_cap_without_failing(self, mock_client):
        """The send wait grew with the preparation: green after the old 120 s cap."""
        from rootcoz.cli import main as cli_main

        mock_client.send_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "q",
                "status": "completed",
            },
        }
        pending = {
            "messages": [
                {"id": 2, "role": "assistant", "content": "", "status": "pending"}
            ],
            "total": 1,
        }
        answered = {
            "messages": [
                {
                    "id": 2,
                    "role": "assistant",
                    "content": "late answer",
                    "status": "completed",
                }
            ],
            "total": 1,
        }
        # The trailing element is the transcript re-read `send` makes to show a
        # turn warning written after the answer row.
        mock_client.get_chat_history.side_effect = [pending] * 130 + [answered] * 2
        with patch("time.sleep"):
            result = runner.invoke(app, ["chat", "send", "job-1", "q"])
        assert result.exit_code == 0
        assert "late answer" in result.output
        assert cli_main.CHAT_WAIT_SECONDS == 600

    def test_chat_send_json(self, mock_client):
        payload = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "question",
                "status": "completed",
            },
        }
        mock_client.send_chat_message.return_value = payload
        result = runner.invoke(app, ["--json", "chat", "send", "job-1", "question"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["user_message"]["role"] == "user"
        assert parsed["user_message"]["status"] == "completed"

    def test_chat_clear(self, mock_client):
        mock_client.clear_chat.return_value = {"deleted": 5}
        result = runner.invoke(app, ["chat", "clear", "job-1"])
        assert result.exit_code == 0
        assert "Deleted 5 message(s)" in result.output
        mock_client.clear_chat.assert_called_once_with("job-1")

    def test_chat_clear_json(self, mock_client):
        mock_client.clear_chat.return_value = {"deleted": 3}
        result = runner.invoke(app, ["--json", "chat", "clear", "job-1"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["deleted"] == 3

    def test_chat_history_error(self, mock_client):
        mock_client.get_chat_history.side_effect = RootCozError(
            status_code=404, detail="Job not found"
        )
        result = runner.invoke(app, ["chat", "history", "nonexistent"])
        assert result.exit_code == 1
        assert "404" in result.output or "not found" in result.output.lower()


class TestAdminChatCommands:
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
        result = runner.invoke(
            app, ["admin-chat", "init", "--provider", "openai", "--model", "m"]
        )
        assert result.exit_code == 0
        mock_client.init_admin_chat.assert_called_once_with("openai", "m")
        assert "No results" not in result.output
        assert ("Admin chat started" in result.output) is bool(session_id and ready)
        assert ("Ready: True" in result.output) is bool(session_id and ready)
        if not (session_id and ready):
            assert "not started" in result.output.lower()
        assert "do-not-print" not in result.output

    def test_admin_chat_init_json(self, mock_client):
        mock_client.init_admin_chat.return_value = {"ready": True, "session_id": "sid"}
        result = runner.invoke(
            app,
            ["--json", "admin-chat", "init", "-p", "openai", "-m", "m"],
        )
        assert result.exit_code == 0
        assert json.loads(result.output)["session_id"] == "sid"
        mock_client.init_admin_chat.assert_called_once_with("openai", "m")

    def test_admin_chat_history(self, mock_client):
        mock_client.get_admin_chat_history.return_value = {
            "messages": [
                {
                    "role": "user",
                    "content": "Server status?",
                    "created_at": "2025-01-01T00:00:00",
                },
                {
                    "role": "assistant",
                    "content": "All systems operational.",
                    "created_at": "2025-01-01T00:00:01",
                },
            ],
            "total": 2,
        }
        result = runner.invoke(app, ["admin-chat", "history"])
        assert result.exit_code == 0
        assert "[USER]" in result.output
        assert "[ASSISTANT]" in result.output
        assert "All systems operational." in result.output
        mock_client.get_admin_chat_history.assert_called_once_with(limit=200)

    def test_admin_chat_history_with_limit(self, mock_client):
        mock_client.get_admin_chat_history.return_value = {
            "messages": [],
            "total": 0,
        }
        result = runner.invoke(app, ["admin-chat", "history", "--limit", "10"])
        assert result.exit_code == 0
        assert "No admin chat history" in result.output
        mock_client.get_admin_chat_history.assert_called_once_with(limit=10)

    def test_admin_chat_history_json(self, mock_client):
        payload = {
            "messages": [{"role": "user", "content": "hello"}],
            "total": 1,
        }
        mock_client.get_admin_chat_history.return_value = payload
        result = runner.invoke(app, ["--json", "admin-chat", "history"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["total"] == 1
        assert parsed["messages"][0]["role"] == "user"

    def test_admin_chat_send(self, mock_client):
        mock_client.init_admin_chat.return_value = {"ready": True}
        mock_client.send_admin_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "Server status?",
                "status": "completed",
            },
        }
        mock_client.get_admin_chat_history.return_value = {
            "messages": [
                {
                    "id": 2,
                    "role": "assistant",
                    "content": "All systems operational.",
                    "status": "completed",
                }
            ],
            "total": 1,
        }
        with patch("time.sleep"):
            result = runner.invoke(app, ["admin-chat", "send", "Server status?"])
        assert result.exit_code == 0
        mock_client.send_admin_chat_message.assert_called_once_with(
            "Server status?", ai_provider="", ai_model=""
        )
        assert "All systems operational." in result.output

    def test_admin_chat_send_prints_the_turn_warning_under_the_reply(self, mock_client):
        """Admin chat announces a partial reply the same way job chat does."""
        mock_client.send_admin_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "q",
                "status": "completed",
            },
        }
        mock_client.get_admin_chat_history.return_value = {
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
                    "content": "This reply may be incomplete — the AI provider reported: 503",
                },
            ],
            "total": 2,
        }
        with patch("time.sleep"):
            result = runner.invoke(app, ["admin-chat", "send", "q"])
        assert result.exit_code == 0
        assert "partial answer" in result.output
        assert "Note: This reply may be incomplete" in result.output

    def test_admin_chat_send_prints_the_turn_warning_from_the_last_page(
        self, mock_client
    ):
        """A long admin transcript still shows the partial-reply note."""
        mock_client.send_admin_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "q",
                "status": "completed",
            },
        }
        mock_client.get_admin_chat_history.side_effect = _long_transcript()
        with patch("time.sleep"):
            result = runner.invoke(app, ["admin-chat", "send", "q"])
        assert result.exit_code == 0
        assert "partial answer" in result.output
        assert "Note: This reply may be incomplete" in result.output

    def test_admin_chat_send_with_ai_config(self, mock_client):
        mock_client.init_admin_chat.return_value = {"ready": True}
        mock_client.send_admin_chat_message.return_value = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "Explain",
                "status": "completed",
            },
        }
        mock_client.get_admin_chat_history.return_value = {
            "messages": [
                {
                    "id": 2,
                    "role": "assistant",
                    "content": "The error is caused by a missing import.",
                    "status": "completed",
                }
            ],
            "total": 1,
        }
        with patch("time.sleep"):
            result = runner.invoke(
                app,
                [
                    "admin-chat",
                    "send",
                    "Explain",
                    "--provider",
                    "claude",
                    "--model",
                    "opus-4",
                ],
            )
        assert result.exit_code == 0
        mock_client.send_admin_chat_message.assert_called_once_with(
            "Explain",
            ai_provider="claude",
            ai_model="opus-4",
        )
        assert "The error is caused by a missing import." in result.output

    def test_admin_chat_send_json(self, mock_client):
        payload = {
            "user_message": {
                "id": 1,
                "role": "user",
                "content": "question",
                "status": "completed",
            },
        }
        mock_client.init_admin_chat.return_value = {"ready": True}
        mock_client.send_admin_chat_message.return_value = payload
        result = runner.invoke(app, ["--json", "admin-chat", "send", "question"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["user_message"]["role"] == "user"
        assert parsed["user_message"]["status"] == "completed"

    def test_admin_chat_clear(self, mock_client):
        mock_client.clear_admin_chat.return_value = {"deleted": 5}
        result = runner.invoke(app, ["admin-chat", "clear"])
        assert result.exit_code == 0
        assert "Cleared 5 messages" in result.output
        mock_client.clear_admin_chat.assert_called_once()

    def test_admin_chat_clear_json(self, mock_client):
        mock_client.clear_admin_chat.return_value = {"deleted": 3}
        result = runner.invoke(app, ["--json", "admin-chat", "clear"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["deleted"] == 3

    def test_admin_chat_history_error(self, mock_client):
        mock_client.get_admin_chat_history.side_effect = RootCozError(
            status_code=403, detail="Admin access required"
        )
        result = runner.invoke(app, ["admin-chat", "history"])
        assert result.exit_code == 1
        assert "403" in result.output or "admin" in result.output.lower()

    def test_admin_chat_save_artifact(self, mock_client, tmp_path):
        mock_client.save_admin_chat_artifact.return_value = {
            "artifact_id": "abc-123",
            "download_url": "/api/admin-chat/artifacts/abc-123",
            "filename": "report.html",
        }
        html_file = tmp_path / "report.html"
        html_file.write_text("<html>report</html>", encoding="utf-8")
        result = runner.invoke(app, ["admin-chat", "save-artifact", str(html_file)])
        assert result.exit_code == 0
        assert "/api/admin-chat/artifacts/abc-123" in result.output
        mock_client.save_admin_chat_artifact.assert_called_once_with(
            "<html>report</html>", "report.html"
        )

    def test_admin_chat_save_artifact_custom_filename(self, mock_client, tmp_path):
        mock_client.save_admin_chat_artifact.return_value = {
            "artifact_id": "abc-123",
            "download_url": "/api/admin-chat/artifacts/abc-123",
            "filename": "custom-name.html",
        }
        html_file = tmp_path / "report.html"
        html_file.write_text("<html>report</html>", encoding="utf-8")
        result = runner.invoke(
            app,
            [
                "admin-chat",
                "save-artifact",
                str(html_file),
                "--filename",
                "custom-name.html",
            ],
        )
        assert result.exit_code == 0
        mock_client.save_admin_chat_artifact.assert_called_once_with(
            "<html>report</html>", "custom-name.html"
        )

    def test_admin_chat_save_artifact_file_not_found(self, mock_client, tmp_path):
        result = runner.invoke(
            app, ["admin-chat", "save-artifact", str(tmp_path / "nonexistent.html")]
        )
        assert result.exit_code == 1
        assert "not found" in result.output.lower()

    def test_admin_chat_save_artifact_rejects_directory(self, mock_client, tmp_path):
        result = runner.invoke(app, ["admin-chat", "save-artifact", str(tmp_path)])
        assert result.exit_code == 1
        assert "not found" in result.output.lower()

    def test_admin_chat_save_artifact_json(self, mock_client, tmp_path):
        mock_client.save_admin_chat_artifact.return_value = {
            "artifact_id": "abc-123",
            "download_url": "/api/admin-chat/artifacts/abc-123",
            "filename": "report.html",
        }
        html_file = tmp_path / "report.html"
        html_file.write_text("<html>report</html>", encoding="utf-8")
        result = runner.invoke(
            app, ["--json", "admin-chat", "save-artifact", str(html_file)]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["artifact_id"] == "abc-123"

    def test_admin_chat_download_artifact(self, mock_client, tmp_path):
        mock_client.download_admin_chat_artifact.return_value = b"<html>report</html>"
        out_file = tmp_path / "report.html"
        result = runner.invoke(
            app,
            [
                "admin-chat",
                "download-artifact",
                "abc-123",
                "--output",
                str(out_file),
            ],
        )
        assert result.exit_code == 0
        assert "Downloaded" in result.output
        assert out_file.read_bytes() == b"<html>report</html>"
        mock_client.download_admin_chat_artifact.assert_called_once_with("abc-123")

    def test_admin_chat_download_artifact_default_filename(
        self, mock_client, tmp_path, monkeypatch
    ):
        mock_client.download_admin_chat_artifact.return_value = b"<html>report</html>"
        monkeypatch.chdir(tmp_path)
        result = runner.invoke(
            app,
            ["admin-chat", "download-artifact", "abcdef12-3456-7890-abcd-ef1234567890"],
        )
        assert result.exit_code == 0
        expected_file = tmp_path / "report-abcdef12.html"
        assert expected_file.exists()
        assert expected_file.read_bytes() == b"<html>report</html>"

    def test_admin_chat_download_artifact_json(self, mock_client, tmp_path):
        mock_client.download_admin_chat_artifact.return_value = b"<html>report</html>"
        out_file = tmp_path / "report.html"
        result = runner.invoke(
            app,
            [
                "--json",
                "admin-chat",
                "download-artifact",
                "abc-123",
                "--output",
                str(out_file),
            ],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["path"] == str(out_file)
        assert parsed["size"] == len(b"<html>report</html>")

    def test_admin_chat_download_artifact_error(self, mock_client):
        mock_client.download_admin_chat_artifact.side_effect = RootCozError(
            status_code=404, detail="Artifact not found"
        )
        result = runner.invoke(app, ["admin-chat", "download-artifact", "missing-uuid"])
        assert result.exit_code == 1


class TestReportsCommands:
    def test_reports_totals(self, mock_client):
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
        result = runner.invoke(app, ["reports", "totals"])
        assert result.exit_code == 0
        assert "Total jobs: 5" in result.output
        assert "FAILURES" in result.output
        assert "PASSED" in result.output
        assert result.output.index("FAILURES") < result.output.index("PASSED")
        assert result.output.index("PASSED") < result.output.index("REVIEWED")
        assert "7" in result.output
        mock_client.report_totals.assert_called_once()

    def test_reports_pass_the_test_name_filter(self, mock_client):
        mock_client.report_totals.return_value = {
            "total_jobs": 1,
            "total_failures": 0,
            "total_reviewed": 0,
            "total_details": 1,
            "jobs": [],
        }
        result = runner.invoke(
            app,
            [
                "reports",
                "totals",
                "--test-name",
                "prefix_needle_suffix",
                "--test-name-mode",
                "exact",
            ],
        )
        assert result.exit_code == 0, result.output
        kwargs = mock_client.report_totals.call_args.kwargs
        assert kwargs["test_name"] == "prefix_needle_suffix"
        assert kwargs["test_name_mode"] == "exact"

    def test_reports_totals_json(self, mock_client):
        mock_client.report_totals.return_value = {
            "total_jobs": 2,
            "total_failures": 4,
            "total_reviewed": 1,
            "total_details": 2,
            "jobs": [],
        }
        result = runner.invoke(app, ["--json", "reports", "totals"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["total_jobs"] == 2

    def test_reports_totals_with_filters(self, mock_client):
        mock_client.report_totals.return_value = {
            "total_jobs": 0,
            "total_failures": 0,
            "total_reviewed": 0,
            "total_details": 0,
            "jobs": [],
        }
        result = runner.invoke(
            app,
            ["reports", "totals", "--team", "alpha", "--from", "2025-01-01"],
        )
        assert result.exit_code == 0
        mock_client.report_totals.assert_called_once_with(
            team="alpha",
            tier="",
            version="",
            date_from="2025-01-01",
            date_to="",
            status="",
            tags=None,
            exclude_tags=None,
            review_status="",
            submitted_by=None,
            analysis_state="",
            test_result="",
            test_name="",
            test_name_mode="contains",
        )

    def test_reports_totals_with_status_and_tags(self, mock_client):
        mock_client.report_totals.return_value = {
            "total_jobs": 1,
            "total_failures": 0,
            "total_reviewed": 0,
            "total_details": 1,
            "jobs": [],
        }
        result = runner.invoke(
            app,
            ["reports", "totals", "--status", "completed", "--tags", "nightly,smoke"],
        )
        assert result.exit_code == 0
        mock_client.report_totals.assert_called_once_with(
            team="",
            tier="",
            version="",
            date_from="",
            date_to="",
            status="completed",
            tags=["nightly", "smoke"],
            exclude_tags=None,
            review_status="",
            submitted_by=None,
            analysis_state="",
            test_result="",
            test_name="",
            test_name_mode="contains",
        )

    def test_reports_totals_with_exclude_tags(self, mock_client):
        mock_client.report_totals.return_value = {
            "total_jobs": 1,
            "total_failures": 0,
            "total_reviewed": 0,
            "total_details": 1,
            "jobs": [],
        }
        result = runner.invoke(
            app,
            ["reports", "totals", "--tags", "nightly", "--exclude-tags", "flaky,wip"],
        )
        assert result.exit_code == 0
        mock_client.report_totals.assert_called_once_with(
            team="",
            tier="",
            version="",
            date_from="",
            date_to="",
            status="",
            tags=["nightly"],
            exclude_tags=["flaky", "wip"],
            review_status="",
            submitted_by=None,
            analysis_state="",
            test_result="",
            test_name="",
            test_name_mode="contains",
        )

    def test_reports_totals_with_review_status(self, mock_client):
        mock_client.report_totals.return_value = {
            "total_jobs": 2,
            "total_failures": 5,
            "total_reviewed": 3,
            "total_details": 2,
            "jobs": [],
        }
        result = runner.invoke(
            app,
            ["reports", "totals", "--review-status", "reviewed"],
        )
        assert result.exit_code == 0
        mock_client.report_totals.assert_called_once_with(
            team="",
            tier="",
            version="",
            date_from="",
            date_to="",
            status="",
            tags=None,
            exclude_tags=None,
            review_status="reviewed",
            submitted_by=None,
            analysis_state="",
            test_result="",
            test_name="",
            test_name_mode="contains",
        )

    def test_reports_test_result_forwarded_across_all_subcommands(self, mock_client):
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

        res_totals = runner.invoke(
            app, ["reports", "totals", "--test-result", "passed"]
        )
        assert res_totals.exit_code == 0, res_totals.output
        assert mock_client.report_totals.call_args.kwargs["test_result"] == "passed"

        res_overrides = runner.invoke(
            app, ["reports", "overrides", "--test-result", "has_failures"]
        )
        assert res_overrides.exit_code == 0, res_overrides.output
        assert (
            mock_client.report_classification_overrides.call_args.kwargs["test_result"]
            == "has_failures"
        )

        res_issues = runner.invoke(
            app, ["reports", "issues", "--test-result", "no_failures"]
        )
        assert res_issues.exit_code == 0, res_issues.output
        assert (
            mock_client.report_issues_created.call_args.kwargs["test_result"]
            == "no_failures"
        )

    def test_reports_review_status_not_reviewed_help_and_passthrough(self, mock_client):
        help_res = runner.invoke(app, ["reports", "totals", "--help"])
        assert help_res.exit_code == 0, help_res.output
        normalized_help = re.sub(r"(?:\x1b\[[0-9;]*m|[│\s])+", " ", help_res.output)
        assert "not_reviewed" in normalized_help
        assert "jobs with failures and no reviews yet" in normalized_help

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

        res_totals = runner.invoke(
            app, ["reports", "totals", "--review-status", "not_reviewed"]
        )
        assert res_totals.exit_code == 0, res_totals.output
        assert (
            mock_client.report_totals.call_args.kwargs["review_status"]
            == "not_reviewed"
        )

        res_overrides = runner.invoke(
            app, ["reports", "overrides", "--review-status", "not_reviewed"]
        )
        assert res_overrides.exit_code == 0, res_overrides.output
        assert (
            mock_client.report_classification_overrides.call_args.kwargs[
                "review_status"
            ]
            == "not_reviewed"
        )

        res_issues = runner.invoke(
            app, ["reports", "issues", "--review-status", "not_reviewed"]
        )
        assert res_issues.exit_code == 0, res_issues.output
        assert (
            mock_client.report_issues_created.call_args.kwargs["review_status"]
            == "not_reviewed"
        )

    def test_reports_overrides(self, mock_client):
        mock_client.report_classification_overrides.return_value = {
            "total": 3,
            "groups": [{"from": "CODE ISSUE", "to": "PRODUCT BUG", "count": 3}],
            "details": [],
        }
        result = runner.invoke(app, ["reports", "overrides"])
        assert result.exit_code == 0
        assert "Total overrides: 3" in result.output
        assert "(by override date)" not in result.output
        assert "CODE ISSUE" in result.output
        assert "Human reviewed" not in result.output
        assert "Error-group accuracy" not in result.output

    def test_reports_overrides_prints_accuracy_breakdown(self, mock_client):
        mock_client.report_classification_overrides.return_value = {
            "total": 4,
            "total_reviewed": 12,
            "ai_correct": 8,
            "ai_accuracy_pct": 66.7,
            "human_reviewed": 7,
            "auto_reviewed": 3,
            "human_ai_accuracy_pct": 42.9,
            "reviewed_groups": 4,
            "overridden_groups": 1,
            "group_accuracy_pct": 75.0,
            "groups": [{"from": "CODE ISSUE", "to": "PRODUCT BUG", "count": 4}],
            "details": [],
        }
        result = runner.invoke(app, ["reports", "overrides"])
        assert result.exit_code == 0, result.output
        assert "Total overrides: 4 (by override date)" in result.output
        assert (
            "Human reviewed (by review date): 7 (auto-reviewed: 3, total reviewed: 12)"
            in result.output
        )
        assert "Human AI accuracy: 42.9%" in result.output
        assert (
            "Error-group accuracy (by review date): 75.0% "
            "(3/4 groups correct, 1 overridden)" in result.output
        )

    def test_reports_overrides_cross_day_date_basis_labels(self, mock_client):
        """Cross-day override vs review date ranges label their date basis explicitly."""
        mock_client.report_classification_overrides.return_value = {
            "total": 0,
            "total_reviewed": 2,
            "ai_correct": 2,
            "ai_accuracy_pct": 100.0,
            "human_reviewed": 2,
            "auto_reviewed": 0,
            "human_ai_accuracy_pct": 50.0,
            "reviewed_groups": 2,
            "overridden_groups": 1,
            "group_accuracy_pct": 50.0,
            "groups": [],
            "details": [],
        }
        result = runner.invoke(app, ["reports", "overrides"])
        assert result.exit_code == 0, result.output
        assert "Total overrides: 0 (by override date)" in result.output
        assert (
            "Human reviewed (by review date): 2 (auto-reviewed: 0, total reviewed: 2)"
            in result.output
        )
        assert "Human AI accuracy: 50.0%" in result.output
        assert (
            "Error-group accuracy (by review date): 50.0% "
            "(1/2 groups correct, 1 overridden)" in result.output
        )

    def test_reports_overrides_json(self, mock_client):
        mock_client.report_classification_overrides.return_value = {
            "total": 1,
            "groups": [],
            "details": [],
        }
        result = runner.invoke(app, ["--json", "reports", "overrides"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["total"] == 1

    def test_reports_overrides_json_includes_breakdown(self, mock_client):
        payload = {
            "total": 4,
            "total_reviewed": 12,
            "ai_correct": 8,
            "ai_accuracy_pct": 66.7,
            "human_reviewed": 7,
            "auto_reviewed": 3,
            "human_ai_accuracy_pct": 42.9,
            "reviewed_groups": 4,
            "overridden_groups": 1,
            "group_accuracy_pct": 75.0,
            "groups": [],
            "details": [],
        }
        mock_client.report_classification_overrides.return_value = payload
        result = runner.invoke(app, ["--json", "reports", "overrides"])
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed["human_reviewed"] == 7
        assert parsed["auto_reviewed"] == 3
        assert parsed["human_ai_accuracy_pct"] == 42.9
        assert parsed["reviewed_groups"] == 4
        assert parsed["overridden_groups"] == 1
        assert parsed["group_accuracy_pct"] == 75.0

    def test_reports_issues(self, mock_client):
        mock_client.report_issues_created.return_value = {
            "total": 2,
            "github_total": 1,
            "jira_total": 1,
            "issues": [
                {
                    "issue_type": "GitHub Issue",
                    "title": "Bug",
                    "job_name": "j1",
                    "created_by": "user1",
                    "created_at": "2025-01-01",
                },
            ],
        }
        result = runner.invoke(app, ["reports", "issues"])
        assert result.exit_code == 0
        assert "Total issues created: 2" in result.output

    def test_reports_issues_json(self, mock_client):
        mock_client.report_issues_created.return_value = {
            "total": 0,
            "github_total": 0,
            "jira_total": 0,
            "issues": [],
        }
        result = runner.invoke(app, ["--json", "reports", "issues"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["total"] == 0

    def test_reports_totals_error(self, mock_client):
        mock_client.report_totals.side_effect = RootCozError(
            status_code=500, detail="Server error"
        )
        result = runner.invoke(app, ["reports", "totals"])
        assert result.exit_code == 1
        assert "500" in result.output or "error" in result.output.lower()


class TestConfigDefaults:
    """Tests for 'rootcoz config defaults' command."""

    _DEFAULTS_RESPONSE: ClassVar[dict] = {
        "ai_provider": "gemini",
        "ai_model": "gemini-2.5-pro",
        "ai_call_timeout": 10,
        "tests_repo_url": "https://github.com/org/tests",
        "tests_repo_ref": "main",
        "additional_repos": [
            {"name": "helpers", "url": "https://github.com/org/helpers", "ref": ""}
        ],
        "peer_ai_configs": [
            {"ai_provider": "claude", "ai_model": "claude-sonnet-4-20250514"}
        ],
        "peer_analysis_max_rounds": 3,
        "enable_jira": True,
        "jira_cloud_url": "https://jira.example.com",
        "jira_server_url": "",
        "jira_project_key": "PROJ",
        "get_job_artifacts": True,
        "jenkins_artifacts_max_size_mb": 500,
        "wait_for_completion": True,
        "poll_interval_minutes": 2,
        "max_wait_minutes": 0,
        "jenkins_url": "",
        "jenkins_ssl_verify": True,
    }

    def test_config_defaults_human(self, mock_client):
        mock_client.get_default_server_settings.return_value = self._DEFAULTS_RESPONSE
        result = runner.invoke(app, ["config", "defaults"])
        assert result.exit_code == 0
        assert "Server Analysis Defaults:" in result.output
        assert "ai_provider: gemini" in result.output
        assert "ai_model: gemini-2.5-pro" in result.output
        assert "jira_cloud_url: https://jira.example.com" in result.output

    def test_config_defaults_json(self, mock_client):
        mock_client.get_default_server_settings.return_value = self._DEFAULTS_RESPONSE
        result = runner.invoke(app, ["config", "defaults", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["ai_provider"] == "gemini"
        assert parsed["peer_ai_configs"] == [
            {"ai_provider": "claude", "ai_model": "claude-sonnet-4-20250514"}
        ]

    def test_config_defaults_with_server_flag(self, mock_client):
        mock_client.get_default_server_settings.return_value = self._DEFAULTS_RESPONSE
        result = runner.invoke(
            app, ["--server", "https://example.com", "config", "defaults", "--json"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["ai_provider"] == "gemini"

    def test_config_defaults_error(self, mock_client):
        mock_client.get_default_server_settings.side_effect = RootCozError(
            status_code=401, detail="Authentication required"
        )
        result = runner.invoke(app, ["config", "defaults"])
        assert result.exit_code == 1


# ---------------------------------------------------------------------------
# Child scope flag validation (--child-build requires --child-job)
# ---------------------------------------------------------------------------

# (argv prefix, client method name) for every command accepting both flags.
_CHILD_SCOPE_COMMANDS: ClassVar[list[tuple[list[str], str]]] = [
    (["results", "set-reviewed", "job-1", "--test", "t", "--reviewed"], "set_reviewed"),
    (
        ["results", "set-tracked-in", "job-1", "--test", "t", "--url", "https://x/1"],
        "set_tracked_in",
    ),
    (["classify", "t", "--type", "FLAKY", "--job-id", "job-1"], "classify_test"),
    (["comments", "add", "job-1", "--test", "t", "--message", "m"], "add_comment"),
    (
        ["preview-issue", "job-1", "--test", "t", "--type", "github"],
        "preview_github_issue",
    ),
    (
        [
            "create-issue",
            "job-1",
            "--test",
            "t",
            "--type",
            "github",
            "--title",
            "T",
            "--body",
            "B",
        ],
        "create_github_issue",
    ),
    (
        [
            "override-classification",
            "job-1",
            "--test",
            "t",
            "--classification",
            "CODE ISSUE",
        ],
        "override_classification",
    ),
    (
        ["override-pattern", "job-1", "--test", "t", "--pattern", "NEW"],
        "override_pattern",
    ),
]


@pytest.mark.parametrize(("argv", "method"), _CHILD_SCOPE_COMMANDS)
class TestChildScopeValidation:
    """--child-build without --child-job is rejected before any request."""

    def test_child_build_requires_child_job(self, mock_client, argv, method):
        result = runner.invoke(app, [*argv, "--child-build", "7"])
        assert result.exit_code == 1
        assert "--child-build requires --child-job" in result.output
        getattr(mock_client, method).assert_not_called()

    def test_negative_child_build_rejected(self, mock_client, argv, method):
        result = runner.invoke(app, [*argv, "--child-build", "-1"])
        assert result.exit_code == 1
        assert "--child-build must be non-negative" in result.output
        getattr(mock_client, method).assert_not_called()


class TestSetTrackedInChildScope:
    def test_paired_flags_are_sent(self, mock_client):
        mock_client.set_tracked_in.return_value = {
            "tracked_in_url": "https://x/1",
            "tracked_in_type": "jira",
        }
        result = runner.invoke(
            app,
            [
                "results",
                "set-tracked-in",
                "job-1",
                "--test",
                "t",
                "--url",
                "https://x/1",
                "--child-job",
                "child-runner",
                "--child-build",
                "5",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.set_tracked_in.call_args[1]
        assert kwargs["child_job_name"] == "child-runner"
        assert kwargs["child_build_number"] == 5

    def test_child_job_without_build_is_allowed(self, mock_client):
        mock_client.set_tracked_in.return_value = {
            "tracked_in_url": "https://x/1",
            "tracked_in_type": "jira",
        }
        result = runner.invoke(
            app,
            [
                "results",
                "set-tracked-in",
                "job-1",
                "--test",
                "t",
                "--url",
                "https://x/1",
                "--child-job",
                "child-runner",
            ],
        )
        assert result.exit_code == 0
        kwargs = mock_client.set_tracked_in.call_args[1]
        assert kwargs["child_job_name"] == "child-runner"
        assert kwargs["child_build_number"] == 0


class TestTranscriptsCommands:
    """Tests for `rootcoz admin transcripts list/show`."""

    def test_transcripts_list_table(self, capsys):
        from rootcoz.cli.main import transcripts_list_cmd

        def handler(request):
            assert request.url.path == "/api/admin/transcripts"
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "recording_enabled": True,
                    "items": [
                        {
                            "session_id": "00000000-0000-0000-0000-000000000001",
                            "size_bytes": 1234,
                            "modified_at": 1700000000.0,
                            "turns": 7,
                            "context": {
                                "job_id": "job-1",
                                "call_type": "primary",
                                "ai_model": "opus-4-6",
                            },
                        }
                    ],
                },
            )

        client = make_test_client(handler, api_key="k")
        with patch("rootcoz.cli.main._get_client", return_value=client):
            transcripts_list_cmd(job_id="", output_format="table", json_output=False)
        out = capsys.readouterr().out
        assert "00000000-0000-0000-0000-000000000001" in out
        assert "job=job-1" in out
        assert "primary" in out

    def test_transcripts_list_json(self, capsys):
        from rootcoz.cli.main import transcripts_list_cmd

        def handler(request):
            return httpx.Response(200, json={"count": 0, "items": []})

        client = make_test_client(handler, api_key="k")
        with patch("rootcoz.cli.main._get_client", return_value=client):
            transcripts_list_cmd(job_id="", output_format="json", json_output=False)
        out = capsys.readouterr().out
        assert '"count": 0' in out

    def test_transcripts_list_disabled_note(self, capsys):
        from rootcoz.cli.main import transcripts_list_cmd

        def handler(request):
            return httpx.Response(
                200,
                json={"count": 0, "items": [], "recording_enabled": False},
            )

        client = make_test_client(handler, api_key="k")
        with patch("rootcoz.cli.main._get_client", return_value=client):
            transcripts_list_cmd(job_id="", output_format="table", json_output=False)
        err = capsys.readouterr().err
        assert "recording is disabled" in err

    def test_transcripts_show_to_file(self, tmp_path, capsys):
        from rootcoz.cli.main import transcripts_show_cmd

        payload = '{"turn":1}\n'

        def handler(request):
            return httpx.Response(200, content=payload.encode())

        client = make_test_client(handler, api_key="k")
        target = tmp_path / "t.jsonl"
        with patch("rootcoz.cli.main._get_client", return_value=client):
            transcripts_show_cmd(
                session_id="00000000-0000-0000-0000-000000000003",
                output=str(target),
            )
        out = capsys.readouterr().out
        assert "Saved" in out
        assert target.read_text() == payload

    def test_transcripts_show_stdout_target_keeps_the_stream_clean(self, capsys):
        """--output - pipes the JSONL: the status line must not join it."""
        from rootcoz.cli.main import transcripts_show_cmd

        payload = '{"turn":1}\n'

        def handler(request):
            return httpx.Response(200, content=payload.encode())

        client = make_test_client(handler, api_key="k")
        with patch("rootcoz.cli.main._get_client", return_value=client):
            transcripts_show_cmd(
                session_id="00000000-0000-0000-0000-000000000006",
                output="-",
            )
        assert capsys.readouterr().out == payload

    def test_transcripts_show_stdout_no_synthetic_blank_line(self, tmp_path, capsys):
        """A JSONL payload already ending in a newline must not gain another."""
        from rootcoz.cli.main import transcripts_show_cmd

        payload = '{"turn":1}\n{"turn":2}\n'

        def handler(request):
            return httpx.Response(200, content=payload.encode())

        client = make_test_client(handler, api_key="k")
        with patch("rootcoz.cli.main._get_client", return_value=client):
            transcripts_show_cmd(
                session_id="00000000-0000-0000-0000-000000000005",
                output="",
            )
        out = capsys.readouterr().out
        assert out == payload

    def test_transcripts_show_error_exits(self):
        from typer.testing import CliRunner

        def handler(request):
            return httpx.Response(404, json={"detail": "Transcript not found"})

        client = make_test_client(handler, api_key="k")
        runner = CliRunner()
        with patch("rootcoz.cli.main._get_client", return_value=client):
            result = runner.invoke(
                app,
                [
                    "admin",
                    "transcripts",
                    "show",
                    "00000000-0000-0000-0000-000000000004",
                ],
            )
        assert result.exit_code == 1


class TestReleaseCommand:
    def test_release(self, mock_client):
        mock_client.get_latest_release.return_value = {
            "version": "4.7.0",
            "name": "v4.7.0",
            "body": "",
            "published_at": "2026-10-17T00:00:00Z",
            "html_url": "https://github.com/myk-org/rootcoz/releases/tag/v4.7.0",
            "server_version": "4.6.0",
            "update_available": True,
        }
        result = runner.invoke(app, ["release"])
        assert result.exit_code == 0
        assert "Latest release: 4.7.0" in result.output
        assert "Server version: 4.6.0" in result.output
        assert "Update available: yes" in result.output
        assert "https://github.com/myk-org/rootcoz/releases/tag/v4.7.0" in result.output
        mock_client.get_latest_release.assert_called_once_with()

    def test_release_up_to_date(self, mock_client):
        mock_client.get_latest_release.return_value = {
            "version": "4.7.0",
            "name": "v4.7.0",
            "body": "",
            "published_at": "",
            "html_url": "",
            "server_version": "4.7.0",
            "update_available": False,
        }
        result = runner.invoke(app, ["release"])
        assert result.exit_code == 0
        assert "Update available: no" in result.output

    def test_release_unknown_server_version(self, mock_client):
        mock_client.get_latest_release.return_value = {
            "version": "4.7.0",
            "name": "v4.7.0",
            "body": "",
            "published_at": "",
            "html_url": "",
            "server_version": "unknown",
            "update_available": None,
        }
        result = runner.invoke(app, ["release"])
        assert result.exit_code == 0
        assert (
            "Update available: unknown (server version not determined)" in result.output
        )

    def test_release_unreachable(self, mock_client):
        mock_client.get_latest_release.return_value = {
            "version": "",
            "name": "",
            "body": "",
            "published_at": "",
            "html_url": "",
            "server_version": "4.6.0",
            "update_available": None,
        }
        result = runner.invoke(app, ["release"])
        assert result.exit_code == 0
        assert "Latest release: unavailable (GitHub unreachable)" in result.output

    def test_release_json(self, mock_client):
        mock_client.get_latest_release.return_value = {
            "version": "4.7.0",
            "name": "v4.7.0",
            "body": "",
            "published_at": "",
            "html_url": "",
            "server_version": "4.6.0",
            "update_available": True,
        }
        result = runner.invoke(app, ["--json", "release"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["version"] == "4.7.0"
        assert parsed["update_available"] is True


class TestAdminSettingsPersistCommand:
    def test_admin_settings_persist(self, mock_client):
        mock_client.admin_persist_setting.return_value = {
            "key": "smtp_host",
            "source": "db",
        }
        result = runner.invoke(app, ["admin", "settings", "persist", "SMTP_HOST"])
        assert result.exit_code == 0
        assert "Persisted to DB: smtp_host" in result.output
        mock_client.admin_persist_setting.assert_called_once_with("smtp_host")

    def test_admin_settings_persist_json(self, mock_client):
        mock_client.admin_persist_setting.return_value = {
            "key": "smtp_host",
            "source": "db",
        }
        result = runner.invoke(
            app, ["--json", "admin", "settings", "persist", "smtp_host"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed == {"key": "smtp_host", "source": "db"}

    def test_admin_settings_persist_error(self, mock_client):
        mock_client.admin_persist_setting.side_effect = RootCozError(
            status_code=400, detail="Setting 'smtp_host' has no env value set"
        )
        result = runner.invoke(app, ["admin", "settings", "persist", "smtp_host"])
        assert result.exit_code == 1
        assert "no env value" in result.output


class TestAdminServerProvidersCommands:
    def test_server_providers_list(self, mock_client):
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
                        {"id": "gemini-2.5-pro", "included": True, "free": True},
                        {"id": "gemini-2.5-flash", "included": False, "free": False},
                    ],
                },
                {
                    "provider": "openai",
                    "has_key": False,
                    "verified": False,
                    "key_scoped": False,
                },
                {
                    # Deployment credential (#372): listed live, nothing stored.
                    "provider": "mygateway",
                    "has_key": False,
                    "verified": False,
                    "key_scoped": True,
                    "key_scoped_status": None,
                    "key_scoped_source": "deployment",
                    "can_refresh_models": True,
                    "models": [{"id": "mygateway/gpt-4o", "included": True}],
                },
            ]
        }
        result = runner.invoke(app, ["admin", "server-providers", "list"])
        assert result.exit_code == 0
        assert (
            "google: key=yes verified=yes key-scoped=yes key-scoped-status=supported"
            " key-scoped-source=stored can-refresh=yes models=2 included=1 free=1"
            in result.output
        )
        # Older servers omit can_refresh_models; the line still reads "no".
        assert (
            "openai: key=no verified=no key-scoped=no key-scoped-status=-"
            " key-scoped-source=- can-refresh=no models=0 included=0 free=0"
            in result.output
        )
        assert (
            "mygateway: key=no verified=no key-scoped=yes key-scoped-status=-"
            " key-scoped-source=deployment can-refresh=yes models=1 included=1 free=0"
            in result.output
        )
        mock_client.admin_list_server_providers.assert_called_once()

    def test_server_providers_list_json(self, mock_client):
        mock_client.admin_list_server_providers.return_value = {"providers": []}
        result = runner.invoke(app, ["--json", "admin", "server-providers", "list"])
        assert result.exit_code == 0
        assert json.loads(result.output) == {"providers": []}

    def test_server_providers_add(self, mock_client):
        mock_client.admin_add_server_provider.return_value = {
            "outcome": "accepted",
            "ok": True,
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "add",
                "--provider",
                "google",
                "--api-key",
                "g-key-1",  # pragma: allowlist secret
                "--verification-model",
                "gemini-2.5-pro",
            ],
        )
        assert result.exit_code == 0
        assert "Stored verified key for google" in result.output
        mock_client.admin_add_server_provider.assert_called_once_with(
            "google",
            "g-key-1",
            "gemini-2.5-pro",  # pragma: allowlist secret
        )

    def test_server_providers_add_prompts_hidden_when_flag_omitted(self, mock_client):
        """--api-key omitted falls back to a hidden prompt (#347 r4).

        A required plain option lands the key in shell history and ps
        output; the prompt path keeps it out of both.
        """
        mock_client.admin_add_server_provider.return_value = {
            "outcome": "accepted",
            "ok": True,
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "add",
                "--provider",
                "google",
                "--verification-model",
                "gemini-2.5-pro",
            ],
            input="g-key-6\n",  # pragma: allowlist secret
        )
        assert result.exit_code == 0
        assert "Stored verified key for google" in result.output
        # The hidden prompt never echoes the key back.
        assert "g-key-6" not in result.output  # pragma: allowlist secret
        mock_client.admin_add_server_provider.assert_called_once_with(
            "google",
            "g-key-6",  # pragma: allowlist secret
            "gemini-2.5-pro",
        )

    def test_server_providers_add_rejected_key_exits_nonzero(self, mock_client):
        mock_client.admin_add_server_provider.return_value = {
            "outcome": "rejected",
            "ok": False,
            "message": "Check the key and selected model; existing credential unchanged.",
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "add",
                "--provider",
                "google",
                "--api-key",
                "g-key-2",  # pragma: allowlist secret
                "--verification-model",
                "gemini-2.5-pro",
            ],
        )
        assert result.exit_code == 1
        assert "Key NOT stored (rejected)" in result.output

    def test_server_providers_add_rejected_key_json_exits_nonzero(self, mock_client):
        """--json prints the payload but still exits 1 on ok:false (#347 r3)."""
        mock_client.admin_add_server_provider.return_value = {
            "outcome": "rejected",
            "ok": False,
            "message": "Check the key and selected model; existing credential unchanged.",
        }
        result = runner.invoke(
            app,
            [
                "--json",
                "admin",
                "server-providers",
                "add",
                "--provider",
                "google",
                "--api-key",
                "g-key-4",  # pragma: allowlist secret
                "--verification-model",
                "gemini-2.5-pro",
            ],
        )
        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["outcome"] == "rejected"

    def test_server_providers_rotate_key(self, mock_client):
        mock_client.admin_rotate_server_provider_key.return_value = {
            "outcome": "accepted",
            "ok": True,
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "rotate-key",
                "--provider",
                "google",
                "--api-key",
                "g-key-3",  # pragma: allowlist secret
                "--verification-model",
                "gemini-2.5-pro",
            ],
        )
        assert result.exit_code == 0
        assert "Rotated key for google" in result.output
        mock_client.admin_rotate_server_provider_key.assert_called_once_with(
            "google",
            "g-key-3",
            "gemini-2.5-pro",  # pragma: allowlist secret
        )

    def test_server_providers_store_deployment_key(self, mock_client):
        """No key flag: the server promotes the deployment credential (#378)."""
        mock_client.admin_store_deployment_server_provider_key.return_value = {
            "outcome": "accepted",
            "ok": True,
            "model_count": 4,
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "store-deployment-key",
                "--provider",
                "mygateway",
                "--model",
                "mygateway/gpt-4o",
            ],
        )
        assert result.exit_code == 0, result.output
        assert (
            "Stored the deployment credential for mygateway"
            " (4 key-scoped model(s))" in result.output
        )
        mock_client.admin_store_deployment_server_provider_key.assert_called_once_with(
            "mygateway", "mygateway/gpt-4o"
        )

    def test_server_providers_store_deployment_key_without_count(self, mock_client):
        """A server that captured no listing reports no count (#378)."""
        mock_client.admin_store_deployment_server_provider_key.return_value = {
            "outcome": "accepted",
            "ok": True,
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "store-deployment-key",
                "--provider",
                "mygateway",
                "--model",
                "mygateway/gpt-4o",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Stored the deployment credential for mygateway" in result.output
        assert "model(s)" not in result.output

    def test_server_providers_store_deployment_key_rejected_exits_nonzero(
        self, mock_client
    ):
        mock_client.admin_store_deployment_server_provider_key.return_value = {
            "outcome": "rejected",
            "ok": False,
            "message": "Check the key and selected model; existing credential unchanged.",
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "store-deployment-key",
                "--provider",
                "mygateway",
                "--model",
                "mygateway/gpt-4o",
            ],
        )
        assert result.exit_code == 1
        assert "Key NOT stored (rejected)" in result.output

    def test_server_providers_refresh_models(self, mock_client):
        mock_client.admin_refresh_server_provider_models.return_value = {
            "ok": True,
            "status": "supported",
            "model_count": 22,
        }
        result = runner.invoke(
            app,
            ["admin", "server-providers", "refresh-models", "--provider", "EnMaaS"],
        )
        assert result.exit_code == 0
        assert "Refreshed key-scoped models for EnMaaS: 22 model(s)" in result.output
        mock_client.admin_refresh_server_provider_models.assert_called_once_with(
            "EnMaaS"
        )

    def test_server_providers_refresh_models_unavailable(self, mock_client):
        """An unavailable listing reports the kept snapshot, not a failure."""
        mock_client.admin_refresh_server_provider_models.return_value = {
            "ok": True,
            "status": "unavailable",
            "model_count": 0,
        }
        result = runner.invoke(
            app,
            ["admin", "server-providers", "refresh-models", "--provider", "google"],
        )
        assert result.exit_code == 0
        assert (
            "Key-scoped model listing unavailable for google;"
            " the previous captured listing is still in use"
            " (static catalog when none exists)" in result.output
        )

    def test_server_providers_refresh_models_superseded(self, mock_client):
        """A superseded refresh reports the concurrent change, not fallback."""
        mock_client.admin_refresh_server_provider_models.return_value = {
            "ok": True,
            "status": "superseded",
            "model_count": 0,
        }
        result = runner.invoke(
            app,
            ["admin", "server-providers", "refresh-models", "--provider", "google"],
        )
        assert result.exit_code == 0
        assert (
            "Key-scoped model listing superseded for google;"
            " a concurrent credential change owns the stored listing" in result.output
        )

    def test_server_providers_rotate_key_prompts_hidden_when_flag_omitted(
        self, mock_client
    ):
        """rotate-key --api-key omitted falls back to a hidden prompt (#347 r4)."""
        mock_client.admin_rotate_server_provider_key.return_value = {
            "outcome": "accepted",
            "ok": True,
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "rotate-key",
                "--provider",
                "google",
                "--verification-model",
                "gemini-2.5-pro",
            ],
            input="g-key-7\n",  # pragma: allowlist secret
        )
        assert result.exit_code == 0
        assert "Rotated key for google" in result.output
        assert "g-key-7" not in result.output  # pragma: allowlist secret
        mock_client.admin_rotate_server_provider_key.assert_called_once_with(
            "google",
            "g-key-7",  # pragma: allowlist secret
            "gemini-2.5-pro",
        )

    def test_server_providers_rotate_key_rejected_json_exits_nonzero(self, mock_client):
        """--json prints the payload but still exits 1 on ok:false (#347 r3)."""
        mock_client.admin_rotate_server_provider_key.return_value = {
            "outcome": "inconclusive",
            "ok": False,
            "message": "Try again when the provider is available; existing credential unchanged.",
        }
        result = runner.invoke(
            app,
            [
                "--json",
                "admin",
                "server-providers",
                "rotate-key",
                "--provider",
                "google",
                "--api-key",
                "g-key-5",  # pragma: allowlist secret
                "--verification-model",
                "gemini-2.5-pro",
            ],
        )
        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["outcome"] == "inconclusive"

    def test_server_providers_models_free_option(self, mock_client):
        mock_client.admin_set_server_provider_models.return_value = {
            "provider": "google",
            "models": [],
        }
        result = runner.invoke(
            app,
            [
                "admin",
                "server-providers",
                "models",
                "--provider",
                "google",
                "--models",
                "gemini-2.5-pro,gemini-2.5-flash",
                "--free",
                "gemini-2.5-flash",
            ],
        )
        assert result.exit_code == 0
        assert "Set 2 model(s) for google (1 free)" in result.output
        mock_client.admin_set_server_provider_models.assert_called_once_with(
            "google",
            [
                {"id": "gemini-2.5-pro", "included": True, "free": False},
                {"id": "gemini-2.5-flash", "included": True, "free": True},
            ],
        )

    def test_server_providers_models_json(self, mock_client):
        mock_client.admin_set_server_provider_models.return_value = {
            "provider": "google",
            "models": [{"id": "m", "included": True, "free": False}],
        }
        result = runner.invoke(
            app,
            [
                "--json",
                "admin",
                "server-providers",
                "models",
                "--provider",
                "google",
                "--models",
                "m",
            ],
        )
        assert result.exit_code == 0
        assert json.loads(result.output)["provider"] == "google"

    def test_server_providers_remove(self, mock_client):
        mock_client.admin_delete_server_provider.return_value = {
            "ok": True,
            "warnings": {
                "selected_models": ["gemini-2.5-pro"],
                "free_models": ["gemini-2.5-pro"],
            },
        }
        result = runner.invoke(
            app,
            ["admin", "server-providers", "remove", "--provider", "google"],
        )
        assert result.exit_code == 0
        assert "Removed google" in result.output
        assert "selected: gemini-2.5-pro" in result.output
        assert "free: gemini-2.5-pro" in result.output
        mock_client.admin_delete_server_provider.assert_called_once_with("google")

    def test_server_providers_remove_empty_warning_payload(self, mock_client):
        mock_client.admin_delete_server_provider.return_value = {
            "ok": True,
            "warnings": {"selected_models": [], "free_models": []},
        }
        result = runner.invoke(
            app,
            ["admin", "server-providers", "remove", "--provider", "openai"],
        )
        assert result.exit_code == 0
        assert "Removed openai" in result.output
        assert "selected: none" in result.output
        assert "free: none" in result.output

    def test_server_providers_remove_error(self, mock_client):
        mock_client.admin_delete_server_provider.side_effect = RootCozError(
            status_code=404, detail="Provider 'openai' is not configured"
        )
        result = runner.invoke(
            app,
            ["admin", "server-providers", "remove", "--provider", "openai"],
        )
        assert result.exit_code == 1
        assert "not configured" in result.output


class TestConfigFilterPresets:
    """Tests for 'rootcoz config filter-presets' commands (#179)."""

    _PRESET: ClassVar[dict] = {
        "id": 3,
        "name": "Storage unreviewed",
        "page": "dashboard",
        "scope": "user",
        "filters": {"team": ["storage"], "review_status": "unreviewed"},
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
    }

    def test_list_human(self, mock_client):
        mock_client.list_filter_presets.return_value = [self._PRESET]
        result = runner.invoke(app, ["config", "filter-presets", "list"])
        assert result.exit_code == 0
        assert "Storage unreviewed" in result.output
        mock_client.list_filter_presets.assert_called_once_with("dashboard")

    def test_list_reports_page(self, mock_client):
        mock_client.list_filter_presets.return_value = []
        result = runner.invoke(
            app, ["config", "filter-presets", "list", "--page", "reports"]
        )
        assert result.exit_code == 0
        mock_client.list_filter_presets.assert_called_once_with("reports")

    def test_list_invalid_page(self, mock_client):
        result = runner.invoke(
            app, ["config", "filter-presets", "list", "--page", "bogus"]
        )
        assert result.exit_code == 1
        assert "dashboard" in result.output

    def test_list_json(self, mock_client):
        mock_client.list_filter_presets.return_value = [self._PRESET]
        result = runner.invoke(app, ["config", "filter-presets", "list", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed[0]["name"] == "Storage unreviewed"

    def test_add(self, mock_client):
        mock_client.create_filter_preset.return_value = self._PRESET
        result = runner.invoke(
            app,
            [
                "config",
                "filter-presets",
                "add",
                "Storage unreviewed",
                '{"team": ["storage"]}',
                "--scope",
                "server",
            ],
        )
        assert result.exit_code == 0
        mock_client.create_filter_preset.assert_called_once_with(
            "Storage unreviewed", "dashboard", {"team": ["storage"]}, "server"
        )

    def test_add_invalid_json(self, mock_client):
        result = runner.invoke(
            app, ["config", "filter-presets", "add", "X", "{not json}"]
        )
        assert result.exit_code == 1
        assert "Invalid JSON" in result.output

    def test_add_invalid_scope(self, mock_client):
        result = runner.invoke(
            app,
            ["config", "filter-presets", "add", "X", "{}", "--scope", "bogus"],
        )
        assert result.exit_code == 1
        assert "Scope" in result.output

    def test_update_rename(self, mock_client):
        mock_client.update_filter_preset.return_value = {
            **self._PRESET,
            "name": "Renamed",
        }
        result = runner.invoke(
            app, ["config", "filter-presets", "update", "3", "--name", "Renamed"]
        )
        assert result.exit_code == 0
        mock_client.update_filter_preset.assert_called_once_with(3, "Renamed", None)

    def test_update_filters(self, mock_client):
        mock_client.update_filter_preset.return_value = self._PRESET
        result = runner.invoke(
            app,
            [
                "config",
                "filter-presets",
                "update",
                "3",
                "--filters",
                '{"tier": ["2"]}',
            ],
        )
        assert result.exit_code == 0
        mock_client.update_filter_preset.assert_called_once_with(
            3, None, {"tier": ["2"]}
        )

    def test_update_nothing(self, mock_client):
        result = runner.invoke(app, ["config", "filter-presets", "update", "3"])
        assert result.exit_code == 1
        assert "Nothing to update" in result.output

    def test_delete(self, mock_client):
        mock_client.delete_filter_preset.return_value = None
        result = runner.invoke(app, ["config", "filter-presets", "delete", "3"])
        assert result.exit_code == 0
        assert "deleted" in result.output
        mock_client.delete_filter_preset.assert_called_once_with(3)

    def test_delete_json_output(self, mock_client):
        mock_client.delete_filter_preset.return_value = None
        result = runner.invoke(
            app, ["config", "filter-presets", "delete", "3", "--json"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed == {"deleted": 3}
        mock_client.delete_filter_preset.assert_called_once_with(3)

    def test_delete_error(self, mock_client):
        mock_client.delete_filter_preset.side_effect = RootCozError(
            status_code=404, detail="Preset not found"
        )
        result = runner.invoke(app, ["config", "filter-presets", "delete", "3"])
        assert result.exit_code == 1


class TestAdminRetentionPreviewCommand:
    RESPONSE: ClassVar[dict] = {
        "enabled": True,
        "retention_days": 30,
        "max_rows": 0,
        "jobs": 2,
        "truncated": False,
        "oldest_created_at": "2026-01-01 00:00:00",
        "newest_created_at": "2026-01-02 00:00:00",
        "rows": {"results": 2, "test_entries": 7},
    }

    def test_retention_preview_prints_the_count_and_window(self, mock_client):
        mock_client.admin_results_retention_preview.return_value = self.RESPONSE
        result = runner.invoke(app, ["admin", "retention", "preview"])
        assert result.exit_code == 0
        assert "2 job(s) would be deleted" in result.output
        assert "2026-01-01 00:00:00" in result.output
        assert "test_entries" in result.output
        mock_client.admin_results_retention_preview.assert_called_once_with(
            retention_days=None, max_rows=None
        )

    def test_retention_preview_passes_the_bounds(self, mock_client):
        mock_client.admin_results_retention_preview.return_value = self.RESPONSE
        result = runner.invoke(
            app,
            [
                "admin",
                "retention",
                "preview",
                "--retention-days",
                "30",
                "--max-rows",
                "5",
            ],
        )
        assert result.exit_code == 0
        mock_client.admin_results_retention_preview.assert_called_once_with(
            retention_days=30, max_rows=5
        )

    def test_retention_preview_json(self, mock_client):
        mock_client.admin_results_retention_preview.return_value = self.RESPONSE
        result = runner.invoke(app, ["--json", "admin", "retention", "preview"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["jobs"] == 2
        assert parsed["rows"]["test_entries"] == 7

    def test_retention_preview_reports_disabled(self, mock_client):
        mock_client.admin_results_retention_preview.return_value = {
            **self.RESPONSE,
            "enabled": False,
            "jobs": 0,
            "rows": {},
        }
        result = runner.invoke(app, ["admin", "retention", "preview"])
        assert result.exit_code == 0
        assert "nothing would be deleted" in result.output

    def test_retention_preview_rejects_a_negative_bound(self, mock_client):
        result = runner.invoke(
            app, ["admin", "retention", "preview", "--retention-days", "-1"]
        )
        assert result.exit_code != 0
        mock_client.admin_results_retention_preview.assert_not_called()

    def test_settings_set_round_trips_the_retention_key(self, mock_client):
        mock_client.admin_set_setting.return_value = {
            "updated": {"results_retention_days": "30"}
        }
        mock_client.admin_list_settings.return_value = [
            {
                "key": "results_retention_days",
                "env_var": "RESULTS_RETENTION_DAYS",
                "value": "30",
                "source": "db",
                "category": "Storage",
            }
        ]
        set_result = runner.invoke(
            app, ["admin", "settings", "set", "results_retention_days", "30"]
        )
        assert set_result.exit_code == 0
        mock_client.admin_set_setting.assert_called_once_with(
            "results_retention_days", "30"
        )

        listed = runner.invoke(
            app, ["admin", "settings", "list", "--category", "Storage"]
        )
        assert listed.exit_code == 0
        assert "RESULTS_RETENTION_DAYS" in listed.output
        assert "db" in listed.output


class TestIssueAttachmentsCLI:
    """Tests for issue #505 CLI commands, flags, summaries, and error semantics."""

    @pytest.mark.parametrize(
        "subcmd",
        [
            ["create-issue", "--help"],
            ["propose-chat-issue", "--help"],
            ["create-chat-issue", "--help"],
            ["feedback-create", "--help"],
            ["download-attachment", "--help"],
            ["delete-attachment", "--help"],
        ],
    )
    def test_help_exposes_expected_flags_and_zero_token_flags(self, subcmd):
        result = runner.invoke(app, subcmd)
        assert result.exit_code == 0
        plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", result.output)
        normalized = " ".join(plain.split())
        for forbidden in (
            "--github-token",
            "--jira-token",
            "--jira-email",
            "--jira-sa-token",
            "--provenance-token",
            "--ai-used",
        ):
            assert forbidden not in normalized
        if subcmd[0] == "download-attachment":
            assert "--output" in normalized
            assert "-o" in normalized
        elif subcmd[0] == "delete-attachment":
            assert "--force" in normalized
            assert "-f" in normalized
            assert "--json" in normalized
        else:
            assert "--attach" in normalized
            assert "browser chat" in normalized.lower()

    def test_repeatable_attach_forwarded_across_all_create_and_propose_commands(
        self, mock_client
    ):
        mock_client.create_github_issue.return_value = {
            "url": "https://github.com/org/repo/issues/10",
            "number": 10,
            "title": "Bug",
        }
        res_gh = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "suite.test_a",
                "--type",
                "github",
                "--title",
                "Bug",
                "--body",
                "Body",
                "--attach",
                "/tmp/a.log",
                "--attach",
                "/tmp/b.png",
            ],
        )
        assert res_gh.exit_code == 0, res_gh.output
        assert mock_client.create_github_issue.call_args.kwargs["attachments"] == [
            "/tmp/a.log",
            "/tmp/b.png",
        ]

        mock_client.create_jira_bug.return_value = {
            "url": "https://jira.example.com/browse/PROJ-10",
            "key": "PROJ-10",
            "title": "Bug",
        }
        res_jira = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "suite.test_a",
                "--type",
                "jira",
                "--title",
                "Bug",
                "--body",
                "Body",
                "--attach",
                "/tmp/a.log",
                "--attach",
                "/tmp/b.png",
            ],
        )
        assert res_jira.exit_code == 0, res_jira.output
        assert mock_client.create_jira_bug.call_args.kwargs["attachments"] == [
            "/tmp/a.log",
            "/tmp/b.png",
        ]

        mock_client.create_chat_issue.return_value = {
            "url": "https://github.com/org/repo/issues/11",
            "number": 11,
            "title": "Bug",
        }
        res_chat = runner.invoke(
            app,
            [
                "create-chat-issue",
                "--target",
                "github",
                "--confirmation-id",
                "cid-1",
                "--confirmation-code",
                "CODE12",
                "--title",
                "Bug",
                "--body",
                "Body",
                "--attach",
                "/tmp/a.log",
                "--attach",
                "/tmp/b.png",
            ],
        )
        assert res_chat.exit_code == 0, res_chat.output
        assert mock_client.create_chat_issue.call_args.kwargs["attachments"] == [
            "/tmp/a.log",
            "/tmp/b.png",
        ]

    def test_propose_chat_issue_prints_manifest_and_shell_quoted_attach_flags(
        self, mock_client
    ):
        tricky_a = "/tmp/dir with spaces/log's 1.txt"
        tricky_b = "/tmp/shot.png"
        mock_client.propose_chat_issue.return_value = {
            "confirmation_id": "draft-505",
            "confirmation_code": "XYZ789",
            "title": "Crash report",
            "body": "Stack trace attached.",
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
        result = runner.invoke(
            app,
            [
                "propose-chat-issue",
                "--target",
                "github",
                "--title",
                "Crash report",
                "--body",
                "Stack trace attached.",
                "--attach",
                tricky_a,
                "--attach",
                tricky_b,
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Attachments (2):" in result.output
        assert "log's 1.txt (text/plain, 128 bytes)" in result.output
        assert "shot.png (image/png, 4096 bytes)" in result.output
        command_str = result.output.split("file it with: ", 1)[1].strip()
        tokens = shlex.split(command_str)
        attach_values = [
            tokens[i + 1] for i, tok in enumerate(tokens) if tok == "--attach"
        ]
        assert attach_values == [tricky_a, tricky_b]

    def test_end_to_end_cli_local_errors_and_changed_bytes_never_auto_repropose(
        self, tmp_path
    ):
        secret = tmp_path / "secret.txt"
        secret.write_text("TOP_SECRET_TOKEN_VALUE")
        symlink_path = tmp_path / "linked.log"
        symlink_path.symlink_to(secret)

        def fail_http(request):
            pytest.fail("No HTTP call allowed on local file error")

        with (
            patch.dict(os.environ, {"ROOTCOZ_SERVER": _TEST_SERVER}, clear=True),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=_TEST_SERVER),
            ),
            patch(
                "rootcoz.cli.main._get_client",
                side_effect=lambda *a, **kw: make_test_client(fail_http),
            ),
        ):
            for bad in (tmp_path / "missing.log", symlink_path):
                res = runner.invoke(
                    app,
                    [
                        "feedback-create",
                        "--title",
                        "T",
                        "--body",
                        "B",
                        "--attach",
                        str(bad),
                    ],
                )
                assert res.exit_code == 1
                assert bad.name in res.output
                assert "TOP_SECRET_TOKEN_VALUE" not in res.output

        # Propose with v1 bytes, mutate file, then create-chat-issue: rereads v2,
        # gets 400 from server, exits 1, and NEVER calls /api/chat-issue/propose again.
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

        with (
            patch.dict(os.environ, {"ROOTCOZ_SERVER": _TEST_SERVER}, clear=True),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=_TEST_SERVER),
            ),
            patch(
                "rootcoz.cli.main._get_client",
                side_effect=lambda *a, **kw: make_test_client(draft_handler),
            ),
        ):
            prop = runner.invoke(
                app,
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
                ],
            )
            assert prop.exit_code == 0, prop.output
            live_file.write_bytes(b"tampered-bytes")
            create = runner.invoke(
                app,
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
                ],
            )
            assert create.exit_code == 1
            assert "does not match approved draft" in create.output
            assert [path for path, _ in calls] == [
                "/api/chat-issue/propose",
                "/api/chat-issue",
            ]
            assert calls[0][1] != calls[1][1]

    def test_feedback_create_human_and_json_modes(self, mock_client):
        response_payload = {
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
                        "id": "att-uuid-1",
                        "delivery": "hosted",
                        "reason": "hosted",
                    }
                ],
            },
        }
        mock_client.feedback_create.return_value = response_payload

        human = runner.invoke(
            app,
            [
                "feedback-create",
                "--title",
                "Attach logs",
                "--body",
                "Direct text",
                "--label",
                "bug",
                "--label",
                "enhancement",
                "--attach",
                "/tmp/run.log",
            ],
        )
        assert human.exit_code == 0, human.output
        assert "Created: #505" in human.output
        assert "URL: https://github.com/myk-org/rootcoz/issues/505" in human.output
        assert "hosted link in issue body" in human.output
        assert "Warning:" not in human.output
        mock_client.feedback_create.assert_called_once_with(
            "Attach logs",
            "Direct text",
            labels=["bug", "enhancement"],
            attachments=["/tmp/run.log"],
        )

        as_json = runner.invoke(
            app,
            [
                "feedback-create",
                "--title",
                "Attach logs",
                "--body",
                "Direct text",
                "--json",
            ],
        )
        assert as_json.exit_code == 0, as_json.output
        assert json.loads(as_json.output) == response_payload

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
    def test_attachment_summary_delivery_states_and_terminal_sanitization(
        self,
        mock_client,
        delivery,
        reason,
        failed_count,
        expect_warning,
        expected_phrase,
    ):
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
        result = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "suite.test_a",
                "--type",
                "jira",
                "--title",
                "Jira issue",
                "--body",
                "Body",
                "--attach",
                "/tmp/tricky.log",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "URL: https://jira.example.com/browse/PROJ-77" in result.output
        assert expected_phrase in result.output
        assert "\x1b" not in result.output
        assert "\\x1b[31m.log" in result.output
        if expect_warning:
            assert "Warning:" in result.output
        else:
            assert "Warning:" not in result.output

    def test_create_issue_api_errors_and_ambiguous_warning_exit_1(self, mock_client):
        mock_client.create_github_issue.side_effect = RootCozError(
            status_code=502,
            detail="GitHub answered with something unreadable; your issue may have been filed.",
        )
        ambiguous = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "suite.test_a",
                "--type",
                "github",
                "--title",
                "T",
                "--body",
                "B",
            ],
        )
        assert ambiguous.exit_code == 1
        assert "Warning:" in ambiguous.output
        assert "duplicate" in ambiguous.output.lower()

        mock_client.create_github_issue.side_effect = RootCozError(
            status_code=400, detail="Attachment 'bad.svg': unsupported file type"
        )
        refused = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "suite.test_a",
                "--type",
                "github",
                "--title",
                "T",
                "--body",
                "B",
            ],
        )
        assert refused.exit_code == 1
        assert "bad.svg" in refused.output

        mock_client.create_jira_bug.side_effect = RootCozError(
            status_code=0,
            detail=(
                "Request timed out: https://rootcoz.example.com/results/job-1/create-jira-bug "
                "— the issue may already have been filed; check the tracker before retrying "
                "to avoid creating a duplicate."
            ),
        )
        timed_out = runner.invoke(
            app,
            [
                "create-issue",
                "job-1",
                "--test",
                "suite.test_a",
                "--type",
                "jira",
                "--title",
                "T",
                "--body",
                "B",
                "--attach",
                "/tmp/a.log",
            ],
        )
        assert timed_out.exit_code == 1
        assert "Warning: Tracker write outcome is uncertain" in timed_out.output
        assert "may already have been filed" in timed_out.output
        assert "check the tracker before retrying" in timed_out.output

    def test_download_attachment_command_stdout_file_json_and_error(self, tmp_path):
        raw_bytes = b"\x89PNG\r\n\x1a\n\x00\x01\xfe\xff"

        def ok_handler(request):
            assert request.url.path == "/api/issue-attachments/att-99"
            return httpx.Response(200, content=raw_bytes)

        with (
            patch.dict(os.environ, {"ROOTCOZ_SERVER": _TEST_SERVER}, clear=True),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=_TEST_SERVER),
            ),
            patch(
                "rootcoz.cli.main._get_client",
                side_effect=lambda *a, **kw: make_test_client(ok_handler),
            ),
        ):
            # '-' writes ONLY raw binary bytes to stdout (zero status line).
            stdout_res = runner.invoke(
                app, ["download-attachment", "att-99", "-o", "-"]
            )
            assert stdout_res.exit_code == 0
            assert stdout_res.stdout_bytes == raw_bytes

            # File output writes atomically and prints byte count.
            out_file = tmp_path / "saved.png"
            file_res = runner.invoke(
                app, ["download-attachment", "att-99", "--output", str(out_file)]
            )
            assert file_res.exit_code == 0
            assert out_file.read_bytes() == raw_bytes
            assert f"Downloaded {len(raw_bytes)} bytes" in file_res.output
            assert not (tmp_path / "saved.png.part").exists()

            # --json with file output emits structured JSON.
            out_json = tmp_path / "saved2.png"
            json_res = runner.invoke(
                app,
                ["download-attachment", "att-99", "-o", str(out_json), "--json"],
            )
            assert json_res.exit_code == 0
            assert json.loads(json_res.output) == {
                "attachment_id": "att-99",
                "output": str(out_json),
                "bytes_written": len(raw_bytes),
            }

        def not_found_handler(request):
            return httpx.Response(404, json={"detail": "Not found"})

        with (
            patch.dict(os.environ, {"ROOTCOZ_SERVER": _TEST_SERVER}, clear=True),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=_TEST_SERVER),
            ),
            patch(
                "rootcoz.cli.main._get_client",
                side_effect=lambda *a, **kw: make_test_client(not_found_handler),
            ),
        ):
            missing_dest = tmp_path / "never-created.png"
            err_res = runner.invoke(
                app, ["download-attachment", "att-404", "-o", str(missing_dest)]
            )
            assert err_res.exit_code == 1
            assert not missing_dest.exists()

    def test_subcommand_help_works_without_server_config_while_value_arg_does_not_bypass(
        self,
    ):
        env = host_env()
        with (
            patch("rootcoz.cli.main._state", {}),
            patch.dict(os.environ, env, clear=True),
            patch("rootcoz.cli.main.get_server_config", return_value=None),
        ):
            for cmd in (
                ["create-issue", "--help"],
                ["results", "delete", "--help"],
                ["delete-attachment", "--help"],
                ["results", "--help"],
            ):
                res = runner.invoke(app, cmd)
                assert res.exit_code == 0, (cmd, res.output)
            no_args = runner.invoke(app, ["results"])
            assert "Usage:" in no_args.output
            assert "No server specified" not in no_args.output
            # Passing --help as the value of --body is NOT a help invocation!
            not_help = runner.invoke(
                app,
                [
                    "create-issue",
                    "job-1",
                    "--test",
                    "t",
                    "--type",
                    "github",
                    "--title",
                    "T",
                    "--body",
                    "--help",
                ],
            )
            assert not_help.exit_code == 1
            assert "No server specified" in not_help.output

    def test_delete_attachment_cli_confirmation_force_and_json(self, mock_client):
        att_id = "ce8c8dc3-b6fd-486e-97cc-e461c0067119"
        mock_client.delete_issue_attachment.return_value = {
            "status": "deleted",
            "attachment_id": att_id,
            "freed_bytes": 1024,
        }

        aborted = runner.invoke(app, ["delete-attachment", att_id], input="n\n")
        assert aborted.exit_code != 0
        mock_client.delete_issue_attachment.assert_not_called()

        confirmed = runner.invoke(app, ["delete-attachment", att_id], input="y\n")
        assert confirmed.exit_code == 0, confirmed.output
        assert f"Deleted attachment {att_id} (1024 bytes freed)" in confirmed.output
        mock_client.delete_issue_attachment.assert_called_once_with(att_id)

        mock_client.delete_issue_attachment.reset_mock()
        forced = runner.invoke(app, ["delete-attachment", att_id, "-f", "--json"])
        assert forced.exit_code == 0, forced.output
        assert json.loads(forced.output) == {
            "status": "deleted",
            "attachment_id": att_id,
            "freed_bytes": 1024,
        }
        mock_client.delete_issue_attachment.assert_called_once_with(att_id)


# ---------------------------------------------------------------------------
# #562 — explicit `--tests-repo-url ""` clear, malformed list, `--server` flag
# ---------------------------------------------------------------------------


class TestTestsRepoUrlClearFlag:
    """An explicitly passed empty value must reach the wire (#562 Change 9)."""

    _RESPONSE: ClassVar[dict] = {"status": "queued", "job_id": "j1"}

    def test_explicit_empty_clears_the_field(self, mock_client):
        mock_client.analyze.return_value = self._RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            result = runner.invoke(
                app,
                [
                    "analyze",
                    "--job-name",
                    "my-job",
                    "--build-number",
                    "1",
                    "--tests-repo-url",
                    "",
                ],
            )
        assert result.exit_code == 0, result.output
        kwargs = mock_client.analyze.call_args[1]
        assert kwargs["tests_repo_url"] == ""

    def test_omitted_flag_leaves_the_default_alone(self, mock_client):
        mock_client.analyze.return_value = self._RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            result = runner.invoke(
                app, ["analyze", "--job-name", "my-job", "--build-number", "1"]
            )
        assert result.exit_code == 0, result.output
        assert "tests_repo_url" not in mock_client.analyze.call_args[1]

    def test_submit_clears_the_same_way(self, mock_client, tmp_path):
        xml_file = tmp_path / "results.xml"
        xml_file.write_text("<testsuites/>")
        mock_client.submit_file.return_value = self._RESPONSE
        with patch.dict(os.environ, _env_without_analyze_bindings(), clear=True):
            result = runner.invoke(
                app,
                [
                    "submit",
                    "--source",
                    "file",
                    "--file",
                    str(xml_file),
                    "--tests-repo-url",
                    "",
                ],
            )
        assert result.exit_code == 0, result.output
        assert mock_client.submit_file.call_args[1]["tests_repo_url"] == ""


class TestMalformedAdditionalReposPosition:
    def test_position_and_name_message_without_the_url(self, mock_client):
        result = runner.invoke(
            app,
            [
                "analyze",
                "--job-name",
                "my-job",
                "--build-number",
                "1",
                "--additional-repos",
                "extra:https://[bad/repo",
            ],
        )
        assert result.exit_code == 1
        assert "Invalid additional repo URL at position 1 for 'extra'" in result.output
        assert "[bad" not in result.output
        mock_client.analyze.assert_not_called()


class TestServerIsTheGlobalOption:
    def test_server_is_accepted(self, mock_client):
        result = runner.invoke(app, ["--server", _TEST_SERVER, "results", "list"])
        assert "No such option" not in result.output

    def test_server_url_does_not_exist(self, mock_client):
        result = runner.invoke(app, ["--server-url", _TEST_SERVER, "results", "list"])
        assert result.exit_code == 2
        assert "No such option" in result.output


class TestTagFacetsCLI:
    def test_filters_facets_table_and_json(self, mock_client):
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
        res = runner.invoke(app, ["filters", "facets"])
        assert res.exit_code == 0, res.output
        assert "Platform" in res.output
        assert "AWS (12)" in res.output
        assert "legacy" in res.output

        res_json = runner.invoke(app, ["filters", "facets", "--json"])
        assert res_json.exit_code == 0, res_json.output
        parsed = json.loads(res_json.output)
        assert parsed["facets"][0]["id"] == "platform"

    def test_admin_tag_facets_list_empty(self, mock_client):
        mock_client.get_filter_facets.return_value = {"facets": []}
        res = runner.invoke(app, ["admin", "tag-facets", "list"])
        assert res.exit_code == 0, res.output
        assert "No tag facets configured." in res.output

    def test_admin_tag_facets_set_inline_and_file(self, mock_client, tmp_path):
        facets = [
            {
                "id": "platform",
                "name": "Platform",
                "options": [{"label": "AWS", "tags": ["aws"]}],
            }
        ]
        mock_client.admin_set_tag_facets.return_value = {"updated": ["tag_facets"]}
        res = runner.invoke(app, ["admin", "tag-facets", "set", json.dumps(facets)])
        assert res.exit_code == 0, res.output
        mock_client.admin_set_tag_facets.assert_called_once_with(facets)

        facets_file = tmp_path / "facets.json"
        facets_file.write_text(json.dumps(facets), encoding="utf-8")
        mock_client.admin_set_tag_facets.reset_mock()
        res_file = runner.invoke(app, ["admin", "tag-facets", "set", f"@{facets_file}"])
        assert res_file.exit_code == 0, res_file.output
        mock_client.admin_set_tag_facets.assert_called_once_with(facets)

    def test_admin_tag_facets_set_invalid_json_and_binary_file_fail(
        self, mock_client, tmp_path
    ):
        res = runner.invoke(app, ["admin", "tag-facets", "set", "{not-json"])
        assert res.exit_code == 1
        mock_client.admin_set_tag_facets.assert_not_called()

        bad_utf8 = tmp_path / "binary.json"
        bad_utf8.write_bytes(b"\xff\xfe\x00")
        res_bin = runner.invoke(app, ["admin", "tag-facets", "set", f"@{bad_utf8}"])
        assert res_bin.exit_code == 1
        assert "Error reading" in res_bin.output
        mock_client.admin_set_tag_facets.assert_not_called()

    def test_admin_tag_facets_reset(self, mock_client):
        mock_client.admin_reset_tag_facets.return_value = {"reset": "tag_facets"}
        res = runner.invoke(app, ["admin", "tag-facets", "reset"])
        assert res.exit_code == 0, res.output
        mock_client.admin_reset_tag_facets.assert_called_once()


class TestGreenwavePolicyCommands:
    def test_admin_greenwave_policies_text_and_json(self, mock_client):
        payload = {
            "policy_url": "https://greenwave.example.com/api/v1.0",
            "query": "hco-bundle",
            "matched_policies": 2,
            "total_policies": 5,
            "subject_types": ["product-build"],
            "product_version_patterns": ["hco-bundle-registry-container-v5.0.*"],
            "testcases": ["cnv-qe.tier-2.network-gating"],
            "suggested_defaults": {
                "greenwave_subject_type": "product-build",
                "greenwave_default_subject_identifier": (
                    "hco-bundle-registry-container-{tag}"
                ),
                "greenwave_default_product_version": (
                    "hco-bundle-registry-container-{ver}"
                ),
                "greenwave_default_testcase": "",
            },
        }
        mock_client.get_greenwave_policies.return_value = payload

        res = runner.invoke(
            app,
            [
                "admin",
                "greenwave",
                "policies",
                "--query",
                "hco-bundle",
                "--policy-url",
                "https://greenwave.example.com",
            ],
        )
        assert res.exit_code == 0, res.output
        mock_client.get_greenwave_policies.assert_called_once_with(
            query="hco-bundle", policy_url="https://greenwave.example.com"
        )
        assert "Policy URL: https://greenwave.example.com/api/v1.0" in res.output
        assert "Matched policies: 2 / 5" in res.output
        assert "cnv-qe.tier-2.network-gating" in res.output
        assert "greenwave_default_testcase: (blank)" in res.output

        mock_client.get_greenwave_policies.reset_mock()
        res_json = runner.invoke(app, ["admin", "greenwave", "policies", "--json"])
        assert res_json.exit_code == 0, res_json.output
        assert json.loads(res_json.output) == payload
        mock_client.get_greenwave_policies.assert_called_once_with(
            query=None, policy_url=None
        )

    def test_admin_greenwave_policies_query_omitted_vs_explicit_empty(
        self, mock_client
    ):
        mock_client.get_greenwave_policies.return_value = {
            "policy_url": "https://greenwave.example.com/api/v1.0",
            "query": "",
            "matched_policies": 3,
            "total_policies": 3,
            "subject_types": [],
            "product_version_patterns": [],
            "testcases": [],
            "suggested_defaults": {},
        }

        res_omitted = runner.invoke(app, ["admin", "greenwave", "policies"])
        assert res_omitted.exit_code == 0, res_omitted.output
        mock_client.get_greenwave_policies.assert_called_once_with(
            query=None, policy_url=None
        )

        mock_client.get_greenwave_policies.reset_mock()
        res_empty = runner.invoke(
            app, ["admin", "greenwave", "policies", "--query", ""]
        )
        assert res_empty.exit_code == 0, res_empty.output
        mock_client.get_greenwave_policies.assert_called_once_with(
            query="", policy_url=None
        )

    def test_admin_greenwave_policies_error(self, mock_client):
        mock_client.get_greenwave_policies.side_effect = RootCozError(
            "Invalid GREENWAVE_POLICY_URL"
        )
        res = runner.invoke(app, ["admin", "greenwave", "policies"])
        assert res.exit_code == 1
        assert "Invalid GREENWAVE_POLICY_URL" in res.output

    def test_results_greenwave_suggestions_configured_unconfigured_and_json(
        self, mock_client
    ):
        configured_payload = {
            "configured": True,
            "subject_type": "product-build",
            "subject_identifier": "hco-bundle-registry-container-v5.0.1.rhel9-32",
            "product_version": "hco-bundle-registry-container-v5.0.1",
            "recommended_testcase": "cnv-qe.tier-2.network-gating",
            "recommendation_reason": "matched_job_blocking",
            "decision_checked": True,
            "candidates": [
                {
                    "testcase": "cnv-qe.tier-2.network-gating",
                    "status": "failed",
                    "score": 3,
                    "decision_context": "cvp_release",
                    "policy_id": "cnv-50",
                    "in_policy": True,
                    "matched_job": True,
                },
                {
                    "testcase": "cnv-qe.non-policy.extra",
                    "status": "passed",
                    "score": 1,
                    "decision_context": "",
                    "policy_id": "",
                    "in_policy": False,
                    "matched_job": True,
                },
                {
                    "testcase": "cnv-qe.tier-1.waived-gate",
                    "status": "waived",
                    "score": 0,
                    "decision_context": "cvp_release",
                    "policy_id": "cnv-50",
                    "in_policy": True,
                    "matched_job": False,
                },
            ],
        }
        mock_client.get_greenwave_suggestions.return_value = configured_payload

        res = runner.invoke(
            app,
            [
                "results",
                "greenwave-suggestions",
                "job-123",
                "--child-job",
                "child-net",
                "--child-build",
                "42",
                "--subject-identifier",
                "subj-override",
                "--product-version",
                "pv-override",
            ],
        )
        assert res.exit_code == 0, res.output
        mock_client.get_greenwave_suggestions.assert_called_once_with(
            "job-123",
            child_job_name="child-net",
            child_build_number=42,
            subject_identifier="subj-override",
            product_version="pv-override",
        )
        assert "Decision checked: yes" in res.output
        assert "Recommended testcase: cnv-qe.tier-2.network-gating" in res.output
        assert "Recommendation reason: matched_job_blocking" in res.output
        assert (
            "[failed] cnv-qe.tier-2.network-gating "
            "(score=3, this job, policy=cnv-50, context=cvp_release)" in res.output
        )
        assert (
            "[passed] cnv-qe.non-policy.extra (score=1, this job, not in policy)"
            in res.output
        )
        assert (
            "[waived] cnv-qe.tier-1.waived-gate "
            "(score=0, policy=cnv-50, context=cvp_release)" in res.output
        )

        # JSON output
        res_json = runner.invoke(
            app, ["results", "greenwave-suggestions", "job-123", "--json"]
        )
        assert res_json.exit_code == 0, res_json.output
        assert json.loads(res_json.output) == configured_payload

        # Unconfigured server message
        mock_client.get_greenwave_suggestions.return_value = {
            "configured": False,
            "recommended_testcase": "",
            "candidates": [],
            "decision_checked": False,
        }
        res_unconf = runner.invoke(app, ["results", "greenwave-suggestions", "job-123"])
        assert res_unconf.exit_code == 0, res_unconf.output
        assert "not configured" in res_unconf.output

        # Fail-soft warning message when server returned an upstream error
        mock_client.get_greenwave_suggestions.return_value = {
            "configured": True,
            "subject_type": "product-build",
            "subject_identifier": "",
            "product_version": "",
            "recommended_testcase": "",
            "decision_checked": False,
            "candidates": [],
            "error": "Greenwave policies endpoint returned HTTP 503",
        }
        res_warn = runner.invoke(app, ["results", "greenwave-suggestions", "job-123"])
        assert res_warn.exit_code == 0, res_warn.output
        assert (
            "Warning: Greenwave policies endpoint returned HTTP 503" in res_warn.output
        )
        assert "No candidate testcases matched." in res_warn.output

    def test_results_greenwave_suggestions_error(self, mock_client):
        mock_client.get_greenwave_suggestions.side_effect = RootCozError(
            "Job not found"
        )
        res = runner.invoke(app, ["results", "greenwave-suggestions", "missing-job"])
        assert res.exit_code == 1
        assert "Job not found" in res.output
