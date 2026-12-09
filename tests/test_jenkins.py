"""Tests for Jenkins client."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import jenkins
import pytest
import requests

from rootcoz.jenkins import JenkinsClient
from rootcoz.sources.jenkins_source import JenkinsSource


class TestJenkinsClientInit:
    """Tests for JenkinsClient initialization."""

    @pytest.mark.parametrize(
        ("extra_kwargs", "expected_timeout"),
        [
            pytest.param({}, 30, id="default_timeout"),
            pytest.param({"timeout": 60}, 60, id="custom_timeout"),
        ],
    )
    @patch("rootcoz.jenkins.jenkins.Jenkins.__init__", return_value=None)
    def test_timeout_passed_to_parent(
        self, mock_init, extra_kwargs: dict, expected_timeout: int
    ) -> None:
        """Timeout parameter (default or explicit) is forwarded to parent Jenkins."""
        JenkinsClient(
            url="http://jenkins.example.com",
            username="user",
            password="pass",  # pragma: allowlist secret
            **extra_kwargs,
        )
        mock_init.assert_called_once_with(
            url="http://jenkins.example.com",
            username="user",
            password="pass",  # pragma: allowlist secret
            timeout=expected_timeout,
        )

    @patch("rootcoz.jenkins.jenkins.Jenkins.__init__", return_value=None)
    def test_init_redacts_url_credentials_in_info_log(self, _mock_init, caplog) -> None:
        """JenkinsClient.__init__ must never log userinfo or query-token URL credentials."""
        from tests.conftest import capture_main_logs

        url = (
            "https://ci-user:dummy-jenkins-secret@jenkins.example.invalid"  # pragma: allowlist secret
            "?token=dummy-query-secret"
        )
        with capture_main_logs(caplog, logging.INFO, "rootcoz.jenkins"):
            JenkinsClient(
                url=url,
                username="user",
                password="pass",  # pragma: allowlist secret
            )

        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "https://jenkins.example.invalid" in logged
        assert "ci-user" not in logged
        assert "dummy-jenkins-secret" not in logged
        assert "dummy-query-secret" not in logged

    @patch("rootcoz.jenkins.jenkins.Jenkins.__init__", return_value=None)
    def test_get_test_report_redacts_url_credentials_in_warning_log(
        self, _mock_init, caplog
    ) -> None:
        """JenkinsException warning logs must redact embedded URL credentials."""
        from tests.conftest import capture_main_logs

        client = JenkinsClient(
            url="https://jenkins.example.invalid",
            username="user",
            password="pass",  # pragma: allowlist secret
        )
        exc = jenkins.JenkinsException(
            "Error in request: https://ci-user:dummy-jenkins-secret@jenkins.example.invalid/job/a/1?token=secret-tok"  # pragma: allowlist secret
        )
        with (
            capture_main_logs(caplog, logging.WARNING, "rootcoz.jenkins"),
            patch.object(client, "get_build_test_report", side_effect=exc),
            pytest.raises(jenkins.JenkinsException),
        ):
            client.get_test_report("a", 1)

        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "https://jenkins.example.invalid/job/a/1" in logged
        assert "dummy-jenkins-secret" not in logged
        assert "secret-tok" not in logged


class TestGetWhoamiSecurity:
    """Tests for the /whoAmI/api/json security identity helper."""

    @patch("rootcoz.jenkins.jenkins.Jenkins.__init__", return_value=None)
    def _make_client(self, _mock_init) -> JenkinsClient:
        client = JenkinsClient(
            url="http://jenkins.example.com",
            username="user",
            password="pass",  # pragma: allowlist secret
        )
        client.server = "http://jenkins.example.com/"
        return client

    def test_parses_whoami_response(self) -> None:
        """The helper returns the parsed whoAmI security payload."""
        client = self._make_client()
        payload = {
            "_class": "hudson.security.WhoAmI",
            "anonymous": False,
            "authenticated": True,
            "name": "myakove",
        }
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(payload).encode()
        with patch.object(client, "jenkins_request", return_value=response) as req:
            assert client.get_whoami_security() == payload
        assert req.call_args[0][0].url == "http://jenkins.example.com/whoAmI/api/json"

    def test_401_normalized_to_authentication_failed(self) -> None:
        """python-jenkins's generic 401 error becomes authentication failed."""
        client = self._make_client()
        http_error = requests.HTTPError("401")
        http_error.response = requests.Response()
        http_error.response.status_code = 401
        try:
            raise http_error
        except requests.HTTPError:
            generic = jenkins.JenkinsException(
                "Error in request. Possibly authentication failed [401]:"
            )
        with (
            patch.object(client, "jenkins_request", side_effect=generic),
            pytest.raises(jenkins.JenkinsException, match="authentication failed"),
        ):
            client.get_whoami_security()

    def test_transport_error_reraised_unchanged(self) -> None:
        """Non-auth errors (e.g. timeouts) pass through untouched."""
        client = self._make_client()
        timeout = jenkins.TimeoutException("timed out")
        with (
            patch.object(client, "jenkins_request", side_effect=timeout),
            pytest.raises(jenkins.TimeoutException),
        ):
            client.get_whoami_security()


class TestParseJenkinsUrl:
    """Tests for the parse_jenkins_url static method."""

    @pytest.mark.parametrize(
        ("url", "expected_job", "expected_build"),
        [
            ("https://jenkins.example.com/job/my-job/123/", "my-job", 123),
            ("https://jenkins.example.com/job/my-job/456", "my-job", 456),
            (
                "https://jenkins.example.com/job/folder/job/my-job/789/",
                "folder/job/my-job",
                789,
            ),
            (
                "https://jenkins.example.com/job/org/job/team/job/project/job/my-job/101/",
                "org/job/team/job/project/job/my-job",
                101,
            ),
            ("https://jenkins.example.com/job/my-job-2.0/42/", "my-job-2.0", 42),
            (
                "https://jenkins.example.com/job/project/job/main/123/",
                "project/job/main",
                123,
            ),
            ("https://jenkins.example.com:8443/job/my-job/55/", "my-job", 55),
            ("http://jenkins.local/job/my-job/1/", "my-job", 1),
            ("https://jenkins.example.com/ci/job/my-job/10/", "my-job", 10),
        ],
    )
    def test_parse_valid_urls(
        self, url: str, expected_job: str, expected_build: int
    ) -> None:
        assert JenkinsClient.parse_jenkins_url(url) == (expected_job, expected_build)

    @pytest.mark.parametrize(
        ("url", "match"),
        [
            ("https://jenkins.example.com/job/my-job/", "Could not parse build number"),
            (
                "https://jenkins.example.com/",
                "Invalid Jenkins URL format|Could not parse build number",
            ),
            (
                "https://jenkins.example.com/job/my-job/not-a-number/",
                "Could not parse build number",
            ),
        ],
    )
    def test_parse_invalid_urls(self, url: str, match: str) -> None:
        with pytest.raises(ValueError, match=match):
            JenkinsClient.parse_jenkins_url(url)


class TestJenkinsSourceFromStoredParams:
    """Tests for JenkinsSource.from_stored_params build_number validation."""

    @pytest.mark.parametrize(
        ("build_number", "expected"),
        [
            (42, 42),
            ("99", 99),
            (True, None),
            ("not-a-number", None),
        ],
    )
    def test_build_number_validation(
        self, build_number: object, expected: int | None
    ) -> None:
        settings = SimpleNamespace(jenkins_url="https://jenkins.example.com")
        source = JenkinsSource.from_stored_params(
            {"job_name": "my-job", "build_number": build_number},
            settings,
        )
        if expected is None:
            assert source is None
        else:
            assert source is not None
            assert source.build_number == expected
