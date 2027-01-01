"""Tests for Report Portal exporter, endpoint, config, and CLI."""

from __future__ import annotations

import os
from contextlib import contextmanager
from types import MethodType
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import requests as _requests
from fastapi.testclient import TestClient

import rootcoz.exporters.reportportal as rp_module
from rootcoz import storage
from rootcoz.cli.client import RootCozError
from rootcoz.config import Settings, clear_settings_cache
from rootcoz.exporters.base import ExportContext
from rootcoz.exporters.reportportal import (
    AmbiguousLaunchError,
    ReportPortalClient,
    _extract_bts_fields,
)
from tests.conftest import build_test_env as _build_env
from tests.conftest import make_test_client as _make_cli_client

_DEFAULT_LOCATORS: dict[str, str] = {
    "PRODUCT_BUG": "pb001",
    "AUTOMATION_BUG": "ab001",
    "SYSTEM_ISSUE": "si001",
    "TO_INVESTIGATE": "ti001",
}


def _make_rp_client(
    *,
    get_return=None,
    get_side_effect=None,
    put_side_effect=None,
    locators: dict[str, str] | None = None,
):
    """Build a ReportPortalClient wired with mocked session and RPClient."""
    client = ReportPortalClient(
        url="http://rp.example.com", token="tok", project="proj"
    )
    if locators is not None:
        client.get_defect_type_locators = MagicMock(return_value=locators)
    mock_session = MagicMock()
    if get_side_effect is not None:
        mock_session.get.side_effect = get_side_effect
    elif get_return is not None:
        resp = MagicMock()
        resp.json.return_value = get_return
        resp.raise_for_status = MagicMock()
        mock_session.get.return_value = resp
    if put_side_effect is not None:
        mock_session.put.side_effect = put_side_effect
    else:
        put_resp = MagicMock()
        put_resp.raise_for_status = MagicMock()
        mock_session.put.return_value = put_resp
    mock_rp = MagicMock()
    mock_rp.base_url_v1 = "http://rp.example.com/api/v1/proj"
    client._rp_client = mock_rp
    client._session = mock_session
    return client, mock_session


def _extract_put_json(mock_session):
    """Extract the first issue entry from the bulk PUT payload."""
    put_call = mock_session.put.call_args
    body = put_call[1].get("json") or (put_call[0][1] if len(put_call[0]) > 1 else None)
    if body and "issues" in body:
        return body["issues"][0]
    return body


def _make_failure(
    classification: str = "PRODUCT BUG",
    details: str = "Analysis text",
    *,
    test_name: str = "test_example",
    with_jira: bool = False,
    analysis_error: str = "",
):
    failure = MagicMock()
    failure.analysis = MagicMock()
    failure.analysis.classification = classification
    failure.analysis.details = details
    failure.analysis.code_fix = None
    failure.analysis_error = analysis_error
    failure.test_name = test_name
    if with_jira:
        jira_match = MagicMock()
        jira_match.url = "https://jira.example.com/browse/PROJ-123"
        jira_match.key = "PROJ-123"
        jira_match.summary = "Known bug"
        failure.analysis.product_bug_report = MagicMock()
        failure.analysis.product_bug_report.jira_matches = [jira_match]
    else:
        failure.analysis.product_bug_report = None
    return failure


# -- Unit tests: mapping, init, lookup, matching -----------------------------


class TestClassificationMapping:
    """Test rootcoz-to-RP classification mapping."""

    @pytest.mark.parametrize(
        ("classification", "locators", "expected"),
        [
            ("PRODUCT BUG", None, "pb001"),
            ("CODE ISSUE", None, "ab001"),
            ("INFRASTRUCTURE", None, "si001"),
            ("SOMETHING ELSE", None, None),
            ("", None, None),
            ("PRODUCT BUG", {"PRODUCT_BUG": "pb_custom_123"}, "pb_custom_123"),
            ("PRODUCT BUG", {"SYSTEM_ISSUE": "si_custom"}, "pb001"),
        ],
    )
    def test_map_classification(self, classification, locators, expected):
        client = ReportPortalClient(
            url="http://rp.example.com", token="tok", project="proj"
        )
        assert client._map_classification(classification, locators=locators) == expected


class TestReportPortalClientInitAndLock:
    """Test client construction, lifecycle, and thread-safe init lock."""

    def test_constructor_context_manager_and_close(self):
        client = ReportPortalClient(
            url="http://rp.example.com/", token="my-token", project="my-project"
        )
        assert client._rp_client is not None
        assert client._rp_client.endpoint == "http://rp.example.com"

        mock_rp, mock_sess = MagicMock(), MagicMock()
        client._rp_client = mock_rp
        client._session = mock_sess
        with client as entered:
            assert entered is client
        mock_sess.close.assert_called_once()
        mock_rp.close.assert_called_once()

    def test_init_acquires_lock_during_rpclient_creation(self):
        acquired_during_init = []
        original_rpclient = rp_module.RPClient

        def spy_rpclient(*args, **kwargs):
            acquired_during_init.append(rp_module._RPCLIENT_INIT_LOCK.locked())
            return original_rpclient(*args, **kwargs)

        with patch.object(rp_module, "RPClient", side_effect=spy_rpclient):
            ReportPortalClient(url="http://rp.example.com", token="tok", project="proj")

        assert acquired_during_init == [True]

    def test_init_timeout_when_lock_held(self):
        mock_lock = MagicMock()
        mock_lock.acquire.return_value = False
        with (
            patch.object(rp_module, "_RPCLIENT_INIT_LOCK", mock_lock),
            pytest.raises(TimeoutError, match="Timed out waiting"),
        ):
            ReportPortalClient(url="http://rp.example.com", token="tok", project="proj")
        mock_lock.acquire.assert_called_once_with(timeout=30)
        mock_lock.release.assert_not_called()


class TestRPClientQueries:
    """Test defect locators, launch lookup, failed-item paging, and failure matching."""

    @pytest.mark.parametrize(
        ("subtypes", "expected"),
        [
            (
                {
                    "PRODUCT_BUG": [{"locator": "pb_abc", "shortName": "PB"}],
                    "AUTOMATION_BUG": [{"locator": "ab_def", "shortName": "AB"}],
                    "SYSTEM_ISSUE": [{"locator": "si_ghi", "shortName": "SI"}],
                    "TO_INVESTIGATE": [{"locator": "ti_jkl", "shortName": "TI"}],
                },
                {
                    "PRODUCT_BUG": "pb_abc",
                    "AUTOMATION_BUG": "ab_def",
                    "SYSTEM_ISSUE": "si_ghi",
                    "TO_INVESTIGATE": "ti_jkl",
                },
            ),
            ({}, {}),
        ],
    )
    def test_get_defect_type_locators(self, subtypes, expected):
        client, _ = _make_rp_client(get_return={"subTypes": subtypes})
        assert client.get_defect_type_locators() == expected

    @pytest.mark.parametrize(
        ("pages", "jenkins_url", "expected_id", "expected_calls"),
        [
            pytest.param(
                [
                    {
                        "content": [
                            {
                                "id": 42,
                                "name": "my-job",
                                "description": "http://jenkins.example.com/job/my-job/1/",
                            }
                        ],
                        "page": {"totalPages": 1},
                    }
                ],
                "http://jenkins.example.com/job/my-job/1/",
                42,
                1,
                id="single-launch",
            ),
            pytest.param(
                [{"content": [], "page": {"totalPages": 1}}],
                "http://jenkins.example.com/job/my-job/1/",
                None,
                1,
                id="no-launches",
            ),
            pytest.param(
                [
                    {
                        "content": [
                            {
                                "id": 20,
                                "name": "my-job",
                                "description": "http://jenkins.example.com/job/my-job/5/",
                            }
                        ],
                        "page": {"totalPages": 1},
                    }
                ],
                "http://jenkins.example.com/job/my-job/5/",
                20,
                1,
                id="disambiguated-by-url",
            ),
            pytest.param(
                [
                    {"content": [], "page": {"totalPages": 2}},
                    {
                        "content": [
                            {
                                "id": 20,
                                "name": "my-job",
                                "description": "http://jenkins.example.com/job/my-job/5/",
                            }
                        ],
                        "page": {"totalPages": 2},
                    },
                ],
                "http://jenkins.example.com/job/my-job/5/",
                20,
                2,
                id="paginates-two-pages",
            ),
        ],
    )
    def test_find_launch(self, pages, jenkins_url, expected_id, expected_calls):
        responses = []
        for payload in pages:
            r = MagicMock()
            r.json.return_value = payload
            r.raise_for_status = MagicMock()
            responses.append(r)
        client, mock_session = _make_rp_client(get_side_effect=responses)
        assert client.find_launch("my-job", jenkins_url) == expected_id
        assert mock_session.get.call_count == expected_calls

    def test_find_launch_raises_ambiguous_launch_error(self):
        jenkins_url = "http://jenkins/job/my-job/99/"
        client, _ = _make_rp_client(
            get_return={
                "content": [
                    {"id": 10, "name": "my-job", "description": jenkins_url},
                    {"id": 20, "name": "my-job", "description": jenkins_url},
                ],
                "page": {"totalPages": 1},
            }
        )
        with pytest.raises(AmbiguousLaunchError) as exc_info:
            client.find_launch("my-job", jenkins_url)
        assert exc_info.value.count == 2
        assert exc_info.value.job_name == "my-job"
        assert exc_info.value.jenkins_url == jenkins_url

    @pytest.mark.parametrize(
        "pages",
        [
            [
                {
                    "content": [
                        {"id": 1, "name": "test_a", "status": "FAILED", "type": "STEP"},
                        {"id": 2, "name": "test_b", "status": "FAILED", "type": "STEP"},
                    ],
                    "page": {"totalPages": 1, "number": 1},
                }
            ],
            [
                {
                    "content": [{"id": 1, "name": "test_a"}],
                    "page": {"totalPages": 2, "number": 1},
                },
                {
                    "content": [{"id": 2, "name": "test_b"}],
                    "page": {"totalPages": 2, "number": 2},
                },
            ],
        ],
        ids=["single-page", "paginated"],
    )
    def test_get_failed_items(self, pages):
        responses = []
        for payload in pages:
            r = MagicMock()
            r.json.return_value = payload
            r.raise_for_status = MagicMock()
            responses.append(r)
        client, _ = _make_rp_client(get_side_effect=responses)
        result = client.get_failed_items(42)
        assert [i["name"] for i in result] == ["test_a", "test_b"]

    @pytest.mark.parametrize(
        ("rp_item", "failure_name", "expected_len"),
        [
            ({"id": 1, "name": "test_login_success"}, "test_login_success", 1),
            (
                {"id": 1, "name": "test_login_success"},
                "tests.auth.TestAuth.test_login_success",
                1,
            ),
            (
                {
                    "id": 1,
                    "name": "Some Test",
                    "codeRef": "tests.auth.TestAuth.test_login_success",
                },
                "tests.auth.TestAuth.test_login_success",
                1,
            ),
            ({"id": 1, "name": "test_something_else"}, "test_login_success", 0),
        ],
        ids=["exact", "suffix-fqn", "code-ref", "no-match"],
    )
    def test_match_failures(self, rp_item, failure_name, expected_len):
        client = ReportPortalClient(
            url="http://rp.example.com", token="tok", project="proj"
        )
        result = client.match_failures([rp_item], [MagicMock(test_name=failure_name)])
        assert len(result) == expected_len
        if expected_len:
            assert result[0][0]["id"] == 1
            assert result[0][1].test_name == failure_name


# -- push_classifications & content toggle tests -----------------------------


class TestPushClassifications:
    """Test pushing classifications, toggles, attribution, errors, and external links."""

    @pytest.mark.parametrize(
        ("classification", "history", "expected_locator"),
        [
            ("PRODUCT BUG", None, "pb001"),
            ("CODE ISSUE", None, "ab001"),
            ("PRODUCT BUG", {"test_net": "INFRASTRUCTURE"}, "si001"),
        ],
        ids=["product-bug", "code-issue", "history-infrastructure"],
    )
    def test_push_mapped_classifications(
        self, classification, history, expected_locator
    ):
        client, mock_session = _make_rp_client(locators=_DEFAULT_LOCATORS)
        failure = _make_failure(classification, "Details", test_name="test_net")
        result = client.push_classifications(
            [({"id": 100, "name": "test_net"}, failure)],
            "http://rootcoz.example.com/results/abc-123",
            history_classifications=history,
        )
        assert result["pushed"] == 1
        assert result["errors"] == []
        assert result["defaulted"] == []
        payload = _extract_put_json(mock_session)
        assert payload["issue"]["issueType"] == expected_locator
        assert payload["issue"]["autoAnalyzed"] is False
        assert payload["issue"]["ignoreAnalyzer"] is True

    @pytest.mark.parametrize(
        ("classification", "item", "expected_defaulted"),
        [
            (
                "SOMETHING UNKNOWN",
                {"id": 103, "name": "test_x"},
                ["test_x (classification: SOMETHING UNKNOWN)"],
            ),
            (
                "",
                {"id": 104, "name": "test_empty", "launchId": 10},
                ["test_empty (classification: none)"],
            ),
            (
                "",
                {
                    "id": 401,
                    "name": "test_placeholder",
                    "launchId": 10,
                    "issue": {"issue_type": "pb001"},
                },
                ["test_placeholder (classification: none)"],
            ),
        ],
        ids=["unknown", "empty", "unanalysed-placeholder"],
    )
    def test_push_unmapped_and_empty_fall_back_to_investigate(
        self, classification, item, expected_defaulted
    ):
        client, mock_session = _make_rp_client(locators=_DEFAULT_LOCATORS)
        failure = _make_failure(classification, "narration", test_name=item["name"])
        result = client.push_classifications(
            [(item, failure)], "http://rootcoz.example.com/results/abc-123"
        )
        assert result["pushed"] == 1
        assert result["errors"] == []
        assert result["unmatched"] == []
        assert result["defaulted"] == expected_defaulted
        assert _extract_put_json(mock_session)["issue"]["issueType"] == "ti001"

    def test_push_mixed_batch_and_failed_batch_defaulted_accounting(self):
        """Unanalysed rows join the batch; rejected batches never report defaulted."""
        client, mock_session = _make_rp_client(locators=_DEFAULT_LOCATORS)
        outage = _make_failure("", "Analysis failed", test_name="test_outage")
        narration = _make_failure(
            "",
            "narration",
            test_name="test_narration",
            analysis_error="AI analysis incomplete: response has no usable classification",
        )
        mapped = _make_failure("PRODUCT BUG", "Real bug", test_name="test_mapped")
        matched = [
            ({"id": 501, "name": "test_outage", "launchId": 10}, outage),
            ({"id": 502, "name": "test_narration", "launchId": 10}, narration),
            ({"id": 503, "name": "test_mapped", "launchId": 10}, mapped),
        ]
        result = client.push_classifications(
            matched, "http://rootcoz.example.com/results/abc-123"
        )
        assert result["pushed"] == 3
        assert result["unmatched"] == []
        assert result["defaulted"] == [
            "test_outage (classification: none)",
            "test_narration (classification: none)",
        ]
        issues = mock_session.put.call_args[1]["json"]["issues"]
        assert [i["testItemId"] for i in issues] == [501, 502, 503]
        assert [i["issue"]["issueType"] for i in issues] == ["ti001", "ti001", "pb001"]

        # Rejected batch must not claim defaulted tests were pushed
        err_client, _ = _make_rp_client(
            locators=_DEFAULT_LOCATORS,
            put_side_effect=_requests.RequestException("RP API error"),
        )
        err_result = err_client.push_classifications(
            [({"id": 303, "name": "test_defaulted"}, _make_failure("", "none"))],
            "http://rootcoz.example.com/results/abc-123",
        )
        assert err_result["pushed"] == 0
        assert err_result["errors"]
        assert err_result["defaulted"] == []

    @pytest.mark.parametrize(
        ("matched_items", "put_side_effect", "expected_err_substr", "put_called"),
        [
            ([], None, None, False),
            ([{"name": "test_no_id"}], None, "missing 'id'", False),
            (
                [{"id": 105, "name": "test_err"}],
                _requests.RequestException("RP API error"),
                "Error",
                True,
            ),
        ],
        ids=["empty-list", "missing-id", "request-exception"],
    )
    def test_push_edge_cases(
        self, matched_items, put_side_effect, expected_err_substr, put_called
    ):
        client, mock_session = _make_rp_client(
            locators=_DEFAULT_LOCATORS, put_side_effect=put_side_effect
        )
        matched = [(item, _make_failure("PRODUCT BUG")) for item in matched_items]
        result = client.push_classifications(
            matched, "http://rootcoz.example.com/results/abc-123"
        )
        assert result["pushed"] == 0
        assert result["unmatched"] == []
        assert result["defaulted"] == []
        if expected_err_substr is None:
            assert result["errors"] == []
        else:
            assert len(result["errors"]) == 1
            assert expected_err_substr in result["errors"][0]
        assert mock_session.put.called is put_called

    @patch("rootcoz.exporters.reportportal.logger")
    def test_push_http_and_generic_error_logging(self, mock_logger):
        # HTTPError extracts RP JSON message and logs status + raw response body
        err_resp = MagicMock()
        err_resp.status_code = 403
        err_resp.text = '{"message": "Not a launch owner"}'
        err_resp.json.return_value = {"message": "Not a launch owner"}
        put_resp = MagicMock()
        put_resp.raise_for_status.side_effect = _requests.exceptions.HTTPError(
            response=err_resp
        )
        client, mock_session = _make_rp_client(locators={"PRODUCT_BUG": "pb001"})
        mock_session.put.return_value = put_resp

        result = client.push_classifications(
            [({"id": 200, "name": "test_x"}, _make_failure("PRODUCT BUG"))],
            "http://rootcoz.example.com/results/abc",
        )
        assert result["pushed"] == 0
        assert "403" in result["errors"][0]
        assert "Not a launch owner" in result["errors"][0]
        http_log = str(mock_logger.error.call_args_list[-1])
        assert "403" in http_log and '{"message": "Not a launch owner"}' in http_log

        # Generic non-HTTP exception logs detail and returns user-safe message
        mock_logger.reset_mock()
        conn_client, _ = _make_rp_client(
            locators={"PRODUCT_BUG": "pb001"},
            put_side_effect=ConnectionError("connection refused"),
        )
        conn_result = conn_client.push_classifications(
            [({"id": 201, "name": "test_y"}, _make_failure("PRODUCT BUG"))],
            "http://rootcoz.example.com/results/abc",
        )
        assert conn_result["pushed"] == 0
        assert "Error updating" in conn_result["errors"][0]
        assert "connection refused" in str(mock_logger.error.call_args_list[-1])

    @pytest.mark.parametrize(
        ("pushed_by", "reviewed_by", "must_contain", "must_omit"),
        [
            (
                "alice",
                None,
                ["Pushed by alice", "rootcoz Failure Analysis"],
                ["Reviewed by"],
            ),
            ("", None, ["rootcoz Failure Analysis"], ["Pushed by", "Reviewed by"]),
            ("alice", {"test_a": "bob"}, ["Pushed by alice", "Reviewed by bob"], []),
            ("", {}, ["rootcoz Failure Analysis"], ["Pushed by", "Reviewed by"]),
        ],
        ids=["pushed-only", "empty-pushed", "pushed-and-reviewed", "empty-reviewed"],
    )
    def test_push_comment_attribution(
        self, pushed_by, reviewed_by, must_contain, must_omit
    ):
        client, mock_session = _make_rp_client(locators=_DEFAULT_LOCATORS)
        failure = _make_failure("CODE ISSUE", "Missing import", test_name="test_a")
        result = client.push_classifications(
            [({"id": 1, "name": "test_a", "launchId": 10}, failure)],
            "https://rootcoz.example.com/results/j1",
            pushed_by=pushed_by,
            reviewed_by=reviewed_by,
        )
        assert result["pushed"] == 1
        comment = _extract_put_json(mock_session)["issue"]["comment"]
        for s in must_contain:
            assert s in comment
        for s in must_omit:
            assert s not in comment

    @pytest.mark.parametrize(
        (
            "classification",
            "toggles",
            "expected_type",
            "expect_comment",
            "expect_ext",
        ),
        [
            pytest.param(
                "PRODUCT BUG", (True, True, True), "pb001", True, True, id="all-on"
            ),
            pytest.param(
                "PRODUCT BUG", (False, True, True), "ti001", True, True, id="cls-off"
            ),
            pytest.param(
                "SOMETHING UNKNOWN",
                (False, True, True),
                "ti001",
                True,
                True,
                id="cls-off-unknown-not-defaulted",
            ),
            pytest.param(
                "PRODUCT BUG", (True, False, True), "pb001", False, True, id="url-off"
            ),
            pytest.param(
                "PRODUCT BUG", (True, True, False), "pb001", True, False, id="links-off"
            ),
            pytest.param(
                "PRODUCT BUG", (False, True, False), "ti001", True, False, id="only-url"
            ),
            pytest.param(
                "PRODUCT BUG",
                (False, False, True),
                "ti001",
                False,
                True,
                id="only-links",
            ),
        ],
    )
    def test_push_content_toggles(
        self, classification, toggles, expected_type, expect_comment, expect_ext
    ):
        client, mock_session = _make_rp_client(locators=_DEFAULT_LOCATORS)
        failure = _make_failure(classification, "Bug text", with_jira=True)
        push_cls, push_url, push_links = toggles
        result = client.push_classifications(
            [({"id": 200, "name": "test_t", "launchId": 10}, failure)],
            "http://rootcoz.example.com/results/job-1",
            push_classifications=push_cls,
            push_rootcoz_url=push_url,
            push_tracker_links=push_links,
        )
        assert result["pushed"] == 1
        if not push_cls:
            assert result["unmatched"] == []
            assert result["defaulted"] == []
        issue = _extract_put_json(mock_session)["issue"]
        assert issue["issueType"] == expected_type
        assert ("comment" in issue) is expect_comment
        if expect_comment:
            assert "rootcoz Failure Analysis" in issue["comment"]
        assert ("externalSystemIssues" in issue) is expect_ext
        if expect_ext:
            assert issue["externalSystemIssues"][0]["ticketId"] == "PROJ-123"

    @pytest.mark.parametrize(
        ("with_jira", "tracked", "push_links", "expected_tickets"),
        [
            pytest.param(
                True,
                None,
                True,
                [("PROJ", "PROJ-123", "https://jira.example.com/browse/PROJ-123")],
                id="jira-only",
            ),
            pytest.param(
                False,
                {
                    "test_example": [
                        {
                            "tracked_in_url": "https://github.com/org/repo/pull/5141",
                            "tracked_in_type": "github",
                            "tracked_in_by": "user1",
                        }
                    ]
                },
                True,
                [("org/repo", "5141", "https://github.com/org/repo/pull/5141")],
                id="tracked-in-only",
            ),
            pytest.param(
                True,
                {
                    "test_example": [
                        {
                            "tracked_in_url": "https://github.com/org/repo/pull/100",
                            "tracked_in_type": "github",
                            "tracked_in_by": "user1",
                        }
                    ]
                },
                True,
                [
                    ("PROJ", "PROJ-123", "https://jira.example.com/browse/PROJ-123"),
                    ("org/repo", "100", "https://github.com/org/repo/pull/100"),
                ],
                id="merged-jira-and-tracked-in",
            ),
            pytest.param(
                True,
                {
                    "test_example": [
                        {
                            "tracked_in_url": "https://jira.example.com/browse/PROJ-123",
                            "tracked_in_type": "jira",
                            "tracked_in_by": "user1",
                        }
                    ]
                },
                True,
                [("PROJ", "PROJ-123", "https://jira.example.com/browse/PROJ-123")],
                id="deduplicated",
            ),
            pytest.param(
                False,
                {
                    "test_example": [
                        {
                            "tracked_in_url": "https://github.com/org/repo/pull/5141",
                            "tracked_in_type": "github",
                            "tracked_in_by": "user1",
                        }
                    ]
                },
                False,
                [],
                id="toggle-disabled-skips",
            ),
        ],
    )
    def test_push_external_issues_and_tracked_in(
        self, with_jira, tracked, push_links, expected_tickets
    ):
        client, mock_session = _make_rp_client(locators=_DEFAULT_LOCATORS)
        failure = _make_failure("PRODUCT BUG", "Bug text", with_jira=with_jira)
        result = client.push_classifications(
            [({"id": 207, "name": "test_ext", "launchId": 10}, failure)],
            "http://rootcoz.example.com/results/job-1",
            push_tracker_links=push_links,
            tracked_in_links=tracked,
        )
        assert result["pushed"] == 1
        issue = _extract_put_json(mock_session)["issue"]
        if not expected_tickets:
            assert "externalSystemIssues" not in issue
        else:
            got = [
                (e["btsProject"], e["ticketId"], e["url"])
                for e in issue["externalSystemIssues"]
            ]
            assert got == expected_tickets


class TestExtractBtsFields:
    """Test _extract_bts_fields URL parsing."""

    @pytest.mark.parametrize(
        ("url", "expected_project", "expected_ticket"),
        [
            (
                "https://github.com/RedHatQE/openshift-virtualization-tests/pull/5141",
                "RedHatQE/openshift-virtualization-tests",
                "5141",
            ),
            ("https://github.com/org/repo/issues/42", "org/repo", "42"),
            (
                "https://github.com/org/repo/issues/42?tab=comments#note_5",
                "org/repo",
                "42",
            ),
            ("https://jira.example.com/browse/PROJ-123", "PROJ", "PROJ-123"),
            ("https://mycompany.atlassian.net/browse/TEAM-456", "TEAM", "TEAM-456"),
            (
                "https://bugzilla.redhat.com/show_bug.cgi",
                "bugzilla.redhat.com",
                "show_bug.cgi",
            ),
            ("https://github.com/org/repo/pull/99/", "org/repo", "99"),
            ("https://github.com/org/repo/pull/5141/files", "org/repo", "5141"),
            ("https://github.com/org/repo/pull/5141/commits", "org/repo", "5141"),
            (
                "https://github.com/org/repo/issues/42#issuecomment-12345",
                "org/repo",
                "42",
            ),
            (
                "https://gitlab.example.com/team/a/-/issues/42",
                "team/a",
                "42",
            ),
            (
                "https://gitlab.example.com/team/b/-/issues/42",
                "team/b",
                "42",
            ),
            (
                "https://git.corp.example/group/sub/proj/-/work_items/99",
                "group/sub/proj",
                "99",
            ),
            (
                "https://gitlab.example.com/gitlab/team/a/-/issues/7#note_1",
                "gitlab/team/a",
                "7",
            ),
        ],
    )
    def test_extract_bts_fields(self, url, expected_project, expected_ticket):
        assert _extract_bts_fields(url) == (expected_project, expected_ticket)


# -- DO NOT CUT: URL credential stripping regression tests (#600) ------------


class TestReportPortalUrlCredentialStripping:
    """Regression tests for #600: never send URL userinfo to Report Portal."""

    def test_find_launch_strips_userinfo_from_child_jenkins_url(self):
        client, mock_session = _make_rp_client(
            get_return={"content": [{"id": 77}], "page": {"totalPages": 1}}
        )
        launch_id = client.find_launch(
            "child-suite",
            "https://ci_user:ci_secret_pw@jenkins.example.com/job/child-suite/5/",  # pragma: allowlist secret
        )
        assert launch_id == 77
        params = mock_session.get.call_args.kwargs["params"]
        assert (
            params["filter.cnt.description"]
            == "https://jenkins.example.com/job/child-suite/5/"
        )
        assert "ci_secret_pw" not in str(params)

    def test_find_launch_ambiguous_error_omits_userinfo(self):
        client, _ = _make_rp_client(
            get_return={"content": [{"id": 1}, {"id": 2}], "page": {"totalPages": 1}}
        )
        with pytest.raises(AmbiguousLaunchError) as exc_info:
            client.find_launch(
                "child-suite",
                "https://ci_user:ci_secret_pw@jenkins.example.com/job/child-suite/5/",  # pragma: allowlist secret
            )
        assert (
            exc_info.value.jenkins_url
            == "https://jenkins.example.com/job/child-suite/5/"
        )
        assert "ci_secret_pw" not in str(exc_info.value)

    def test_push_classifications_strips_userinfo_from_all_urls(self):
        from rootcoz.models import (
            AnalysisDetail,
            FailureAnalysis,
            JiraMatch,
            ProductBugReport,
        )

        client, mock_session = _make_rp_client(locators=_DEFAULT_LOCATORS)
        mock_session.put.return_value.content = b"{}"

        failure = FailureAnalysis(
            test_name="test_child_fail",
            error="boom",
            analysis=AnalysisDetail(
                classification="PRODUCT BUG",
                details="broken",
                product_bug_report=ProductBugReport(
                    jira_matches=[
                        JiraMatch(
                            key="PROJ-10",
                            summary="bug",
                            status="Open",
                            url="https://ai_user:ai_secret@jira.example.com/browse/PROJ-10",  # pragma: allowlist secret
                        )
                    ]
                ),
            ),
        )
        matched = [({"id": 500, "name": "test_child_fail", "launchId": 77}, failure)]
        result = client.push_classifications(
            matched,
            "https://rc_user:rc_secret@rootcoz.example.com/results/job-1",  # pragma: allowlist secret
            tracked_in_links={
                "test_child_fail": [
                    {
                        "tracked_in_url": "https://jira_user:jira_secret@jira.example.com/browse/PROJ-1",  # pragma: allowlist secret
                        "tracked_in_type": "jira",
                    }
                ]
            },
        )
        assert result["pushed"] == 1
        payload = _extract_put_json(mock_session)
        assert payload is not None
        issue = payload["issue"]
        assert "https://rootcoz.example.com/results/job-1" in issue["comment"]
        ext_urls = [ei["url"] for ei in issue["externalSystemIssues"]]
        assert ext_urls == [
            "https://jira.example.com/browse/PROJ-10",
            "https://jira.example.com/browse/PROJ-1",
        ]
        for secret in (
            "rc_secret",
            "ai_secret",
            "jira_secret",
        ):
            assert secret not in str(payload)

    async def test_push_strips_userinfo_end_to_end(self):
        def _fake_get(url, params=None, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if url.endswith("/launch"):
                resp.json.return_value = {
                    "content": [{"id": 77}],
                    "page": {"totalPages": 1},
                }
            elif url.endswith("/item"):
                resp.json.return_value = {
                    "content": [{"id": 500, "name": "test_child_fail", "launchId": 77}],
                    "page": {"totalPages": 1},
                }
            else:
                resp.json.return_value = {
                    "subTypes": {"PRODUCT_BUG": [{"locator": "pb001"}]}
                }
            return resp

        client, mock_session = _make_rp_client(get_side_effect=_fake_get)
        mock_session.put.return_value.content = b"{}"

        ctx = ExportContext(
            job_id="job-rp-600",
            job_name="child-suite",
            build_number="5",
            jenkins_url="https://ci_user:ci_secret_pw@jenkins.example.com/job/child-suite/5/",  # pragma: allowlist secret
            failures=[
                {
                    "test_name": "test_child_fail",
                    "error": "boom",
                    "analysis": {"classification": "PRODUCT BUG", "details": "broken"},
                }
            ],
            report_url="https://rc_user:rc_secret@rootcoz.example.com/results/job-rp-600",  # pragma: allowlist secret
            tracked_in_links={
                "test_child_fail": [
                    {
                        "tracked_in_url": "https://jira_user:jira_secret@jira.example.com/browse/PROJ-1",  # pragma: allowlist secret
                        "tracked_in_type": "jira",
                    }
                ]
            },
        )
        res = await client.push(ctx)
        assert res.success is True
        launch_call = mock_session.get.call_args_list[0]
        assert (
            launch_call.kwargs["params"]["filter.cnt.description"]
            == "https://jenkins.example.com/job/child-suite/5/"
        )
        put_payload = mock_session.put.call_args.kwargs["json"]
        for secret in (
            "ci_secret_pw",
            "rc_secret",
            "jira_secret",
        ):
            assert secret not in str(put_payload)
            assert secret not in str(launch_call)


# -- Folded from test_reportportal_endpoint.py -------------------------------

_AUTH_HEADERS = {"Authorization": "Bearer test-admin-key-16chars"}

_BASE_ENDPOINT_ENV = {
    "JENKINS_URL": "https://jenkins.example.com",
    "JENKINS_USER": "testuser",
    "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
    "AI_PROVIDER": "claude",
    "AI_MODEL": "test-model",
    "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
    "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
    "REQUIRE_APPROVAL": "false",
}

_RP_ENABLED_ENV = {
    **_BASE_ENDPOINT_ENV,
    "REPORTPORTAL_URL": "http://rp.example.com",
    "REPORTPORTAL_API_TOKEN": "rp-token",  # pragma: allowlist secret
    "REPORTPORTAL_PROJECT": "my-project",
    "PUBLIC_BASE_URL": "https://rootcoz.example.com",
}


@contextmanager
def _rp_env(*, enabled: bool = True, **overrides: str):
    env = {**(_RP_ENABLED_ENV if enabled else _BASE_ENDPOINT_ENV), **overrides}
    with patch.dict(os.environ, env, clear=True):
        clear_settings_cache()
        try:
            yield
        finally:
            clear_settings_cache()


def _install_rp_client_mock(mock_rp_class, mock_rp=None):
    """Wire a mocked ReportPortalClient so real push() orchestration runs."""
    if mock_rp is None:
        mock_rp = MagicMock()
    mock_rp.__enter__ = MagicMock(return_value=mock_rp)
    mock_rp.__exit__ = MagicMock(return_value=False)
    mock_rp.push = MethodType(ReportPortalClient.push, mock_rp)
    mock_rp._failure_result = ReportPortalClient._failure_result

    def _factory(*_args, **kwargs):
        mock_rp._push_classifications = kwargs.get("push_classifications", True)
        mock_rp._push_rootcoz_url = kwargs.get("push_rootcoz_url", True)
        mock_rp._push_tracker_links = kwargs.get("push_tracker_links", True)
        return mock_rp

    mock_rp_class.side_effect = _factory
    return mock_rp


def _stored_result(
    *,
    job_name: str = "my-job",
    build_number: int = 42,
    test_name: str = "test_a",
    classification: str = "PRODUCT BUG",
    failures: list[dict] | None = None,
    child_job_analyses: list[dict] | None = None,
) -> dict:
    if failures is None:
        failures = [
            {
                "test_name": test_name,
                "error": "err",
                "analysis": {"classification": classification, "details": "Bug found"},
            }
        ]
    res: dict = {
        "job_name": job_name,
        "build_number": build_number,
        "jenkins_url": f"https://jenkins.example.com/job/{job_name}/{build_number}/",
        "failures": failures,
    }
    if child_job_analyses is not None:
        res["child_job_analyses"] = child_job_analyses
    return {"status": "completed", "result": res}


def _collect_auto_reviews(stored: dict | None) -> dict:
    reviews: dict = {}

    def _walk(node, child_job_name="", child_build_number=0):
        for f in node.get("failures", []) or []:
            if isinstance(f, dict) and f.get("test_name"):
                key = storage.review_key(
                    f["test_name"], child_job_name, child_build_number
                )
                reviews[key] = {"reviewed": True, "username": "admin", "updated_at": ""}
        for field in ("child_job_analyses", "failed_children"):
            for child in node.get(field, []) or []:
                if isinstance(child, dict):
                    _walk(
                        child,
                        child.get("job_name", ""),
                        child.get("build_number", 0),
                    )

    if isinstance(stored, dict) and isinstance(stored.get("result"), dict):
        _walk(stored["result"])
    return reviews


def _post_rp(
    *,
    stored: dict | None = None,
    enabled: bool = True,
    env_overrides: dict[str, str] | None = None,
    params: dict | None = None,
    job_id: str = "some-job-id",
    reviews: dict | None = None,
    history_cls: str = "",
    tracked_in: dict | Exception | None = None,
    configure_rp=None,
    constructor_error: Exception | None = None,
):
    """POST /results/{job_id}/push-reportportal with full mock wiring."""
    from rootcoz.main import app

    actual_reviews = _collect_auto_reviews(stored) if reviews is None else reviews
    if isinstance(tracked_in, Exception):
        tracked_mock = AsyncMock(side_effect=tracked_in)
    else:
        tracked_mock = AsyncMock(return_value=tracked_in or {})

    with (
        _rp_env(enabled=enabled, **(env_overrides or {})),
        patch("rootcoz.main.get_result", new_callable=AsyncMock, return_value=stored),
        patch(
            "rootcoz.main.storage.get_reviews_for_job",
            new_callable=AsyncMock,
            return_value=actual_reviews,
        ),
        patch("rootcoz.main.storage.get_tracked_in_for_scope", tracked_mock),
        patch(
            "rootcoz.main.get_history_classification",
            new_callable=AsyncMock,
            return_value=history_cls,
        ),
        patch("rootcoz.main.ReportPortalClient") as mock_rp_class,
    ):
        mock_rp = None
        if constructor_error is not None:
            mock_rp_class.side_effect = constructor_error
        else:
            mock_rp = _install_rp_client_mock(mock_rp_class)
            mock_rp.find_launch.return_value = 100
            mock_rp.get_failed_items.return_value = [
                {"id": 1, "name": "test_a", "status": "FAILED"}
            ]
            mock_rp.match_failures.return_value = [
                ({"id": 1, "name": "test_a"}, MagicMock(test_name="test_a"))
            ]
            mock_rp.push_classifications.return_value = {
                "pushed": 1,
                "unmatched": [],
                "errors": [],
                "launch_id": 100,
            }
            if configure_rp is not None:
                configure_rp(mock_rp)

        client = TestClient(app, raise_server_exceptions=False, headers=_AUTH_HEADERS)
        response = client.post(f"/results/{job_id}/push-reportportal", params=params)
        return response, mock_rp, mock_rp_class, tracked_mock


class TestPushReportPortalEndpoint:
    """Tests for POST /results/{job_id}/push-reportportal and /api/capabilities."""

    _CHILD_STORED: ClassVar[dict] = _stored_result(
        job_name="parent-pipeline",
        build_number=1,
        failures=[],
        child_job_analyses=[
            {
                "job_name": "child-job",
                "build_number": 42,
                "jenkins_url": "https://jenkins.example.com/job/child-job/42/",
                "failures": [
                    {
                        "test_name": "test_child_a",
                        "error": "err",
                        "analysis": {
                            "classification": "PRODUCT BUG",
                            "details": "child bug",
                        },
                    }
                ],
                "failed_children": [
                    {
                        "job_name": "nested-child",
                        "build_number": 5,
                        "jenkins_url": "https://jenkins.example.com/job/nested-child/5/",
                        "failures": [
                            {
                                "test_name": "test_nested",
                                "error": "err",
                                "analysis": {
                                    "classification": "INFRASTRUCTURE",
                                    "details": "d",
                                },
                            }
                        ],
                        "failed_children": [],
                    }
                ],
            }
        ],
    )

    @pytest.mark.parametrize(
        ("enabled", "env_overrides", "stored", "params", "status", "detail_substr"),
        [
            pytest.param(
                False, None, _stored_result(), None, 400, "disabled", id="rp-disabled"
            ),
            pytest.param(True, None, None, None, 404, None, id="job-not-found"),
            pytest.param(
                True,
                {"RP_ALLOW_UNREVIEWED_PUSH": "true"},
                {
                    "result": {
                        "failures": [{"bad_field": "x"}],
                        "jenkins_url": "http://j/1/",
                        "job_name": "j",
                    }
                },
                None,
                422,
                "validation error",
                id="invalid-stored-failures",
            ),
            pytest.param(
                True,
                None,
                _CHILD_STORED,
                {"child_job_name": "nonexistent", "child_build_number": 99},
                400,
                "not found",
                id="child-not-found",
            ),
            pytest.param(
                True,
                None,
                _CHILD_STORED,
                {"child_job_name": "child-job"},
                400,
                "child_build_number",
                id="child-missing-build",
            ),
            pytest.param(
                True,
                None,
                _CHILD_STORED,
                {"child_job_name": "child-job", "child_build_number": 0},
                400,
                "child_build_number",
                id="child-build-zero",
            ),
            pytest.param(
                True,
                None,
                _CHILD_STORED,
                {"child_build_number": 42},
                400,
                "child_job_name",
                id="child-missing-name",
            ),
        ],
    )
    def test_endpoint_client_errors(
        self, enabled, env_overrides, stored, params, status, detail_substr
    ):
        resp, _, _, _ = _post_rp(
            stored=stored, enabled=enabled, env_overrides=env_overrides, params=params
        )
        assert resp.status_code == status
        if detail_substr:
            assert detail_substr in resp.json()["detail"].lower()

    @pytest.mark.parametrize(
        ("allow_unreviewed", "expected_status"),
        [
            pytest.param("false", 409, id="unreviewed-blocked-409"),
            pytest.param("true", 200, id="unreviewed-allowed-when-enabled"),
        ],
    )
    def test_legacy_push_unreviewed_gating(
        self, allow_unreviewed: str, expected_status: int
    ) -> None:
        """Legacy /results/{job_id}/push-reportportal enforces RP_ALLOW_UNREVIEWED_PUSH."""
        resp, _, mock_rp_class, _ = _post_rp(
            stored=_stored_result(),
            reviews={},
            env_overrides={"RP_ALLOW_UNREVIEWED_PUSH": allow_unreviewed},
        )
        assert resp.status_code == expected_status
        if expected_status == 409:
            assert "RP_ALLOW_UNREVIEWED_PUSH=true" in resp.json()["detail"]
            mock_rp_class.assert_not_called()
        else:
            mock_rp_class.assert_called_once()

    def test_endpoint_success_defaulted_history_and_verify_ssl(self):
        # Standard success + context-manager close + INFRASTRUCTURE history + verify_ssl=False
        resp, mock_rp, mock_rp_class, _ = _post_rp(
            stored=_stored_result(test_name="test_infra"),
            env_overrides={"REPORTPORTAL_VERIFY_SSL": "false"},
            history_cls="INFRASTRUCTURE",
            configure_rp=lambda rp: setattr(
                rp.push_classifications,
                "return_value",
                {
                    "pushed": 1,
                    "unmatched": [],
                    "defaulted": ["test_infra (classification: none)"],
                    "errors": [],
                    "launch_id": 100,
                },
            ),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["pushed"] == 1
        assert data["defaulted"] == ["test_infra (classification: none)"]
        assert data["launch_id"] == 100
        mock_rp.__exit__.assert_called_once()
        assert mock_rp_class.call_args.kwargs["verify_ssl"] is False
        push_call = mock_rp.push_classifications.call_args
        history_arg = (
            push_call.args[2]
            if len(push_call.args) > 2
            else push_call.kwargs.get("history_classifications", {})
        )
        assert history_arg.get("test_infra") == "INFRASTRUCTURE"

    @pytest.mark.parametrize(
        ("child_name", "child_build", "expected_url", "expected_anchor"),
        [
            (
                "child-job",
                42,
                "https://jenkins.example.com/job/child-job/42/",
                "#child-child-job-42",
            ),
            (
                "nested-child",
                5,
                "https://jenkins.example.com/job/nested-child/5/",
                "#child-child-job-42--child-nested-child-5",
            ),
        ],
        ids=["direct-child", "nested-child"],
    )
    def test_endpoint_child_and_nested_child_push(
        self, child_name, child_build, expected_url, expected_anchor
    ):
        resp, mock_rp, _, _ = _post_rp(
            stored=self._CHILD_STORED,
            params={"child_job_name": child_name, "child_build_number": child_build},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["pushed"] == 1
        mock_rp.find_launch.assert_called_once_with(child_name, expected_url)
        report_url = mock_rp.push_classifications.call_args.args[1]
        assert expected_anchor in report_url

    def test_endpoint_no_overlap_returns_clean_error(self):
        resp, _, _, _ = _post_rp(
            stored=_stored_result(test_name="test_alpha"),
            configure_rp=lambda rp: (
                setattr(
                    rp.get_failed_items,
                    "return_value",
                    [{"id": 1, "name": "test_beta"}],
                ),
                setattr(rp.match_failures, "return_value", []),
            ),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["pushed"] == 0
        assert len(data["errors"]) == 1
        assert "No overlap" in data["errors"][0]
        assert "test_beta" not in data["errors"][0]

    @pytest.mark.parametrize(
        ("stage", "build_number", "expected_launch_id", "expected_substrings"),
        [
            pytest.param(
                "find_401",
                1,
                None,
                ["401", "Full authentication is required"],
                id="find-401",
            ),
            pytest.param(
                "find_conn", 1, None, ["Error", "searching RP launches"], id="find-conn"
            ),
            pytest.param(
                "items_403",
                77,
                100,
                ["403", "Access denied", "fetching failed items"],
                id="items-403-logs-build",
            ),
            pytest.param(
                "match_err",
                88,
                100,
                ["Error", "matching RP items"],
                id="match-err-logs-build",
            ),
            pytest.param("push_err", 99, 100, ["Error"], id="push-err-logs-build"),
            pytest.param(
                "ambiguous",
                1,
                None,
                ["Ambiguous", "Remove duplicate"],
                id="ambiguous-warns",
            ),
            pytest.param(
                "ctor_err",
                1,
                None,
                ["Error", "connecting to Report Portal"],
                id="ctor-err-logs-host",
            ),
        ],
    )
    @patch("rootcoz.main.logger")
    @patch("rootcoz.exporters.reportportal.logger")
    def test_endpoint_upstream_errors(
        self,
        mock_rp_logger,
        mock_main_logger,
        stage,
        build_number,
        expected_launch_id,
        expected_substrings,
    ):
        def _http_err(status_code: int, message: str):
            r = MagicMock(status_code=status_code, text=f'{{"message": "{message}"}}')
            r.json.return_value = {"message": message}
            return _requests.exceptions.HTTPError(response=r)

        ctor_err = (
            ConnectionError("Name resolution failed") if stage == "ctor_err" else None
        )

        def _cfg(rp):
            if stage == "find_401":
                rp.find_launch.side_effect = _http_err(
                    401, "Full authentication is required"
                )
            elif stage == "find_conn":
                rp.find_launch.side_effect = ConnectionError("connection refused")
            elif stage == "items_403":
                rp.get_failed_items.side_effect = _http_err(403, "Access denied")
            elif stage == "match_err":
                rp.match_failures.side_effect = TypeError("unexpected None")
            elif stage == "push_err":
                rp.push_classifications.side_effect = RuntimeError("network timeout")
            elif stage == "ambiguous":
                rp.find_launch.side_effect = AmbiguousLaunchError(
                    count=3,
                    job_name="my-job",
                    jenkins_url=f"https://jenkins.example.com/job/my-job/{build_number}/",
                )

        resp, _, _, _ = _post_rp(
            stored=_stored_result(build_number=build_number),
            configure_rp=_cfg,
            constructor_error=ctor_err,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["pushed"] == 0
        assert len(body["errors"]) == 1
        for substr in expected_substrings:
            assert substr in body["errors"][0]
        if expected_launch_id is not None:
            assert body["launch_id"] == expected_launch_id

        if stage in ("items_403", "match_err", "push_err"):
            err_calls = [
                c
                for c in mock_rp_logger.error.call_args_list
                if "RP push failed" in str(c)
            ]
            assert err_calls
            rendered = err_calls[0].args[0] % err_calls[0].args[1:]
            assert str(build_number) in rendered
        elif stage == "ambiguous":
            assert any(
                "ambiguous" in str(c).lower()
                for c in mock_rp_logger.warning.call_args_list
            )
            assert not any(
                "ambiguous" in str(c).lower()
                for c in mock_rp_logger.error.call_args_list
            )
        elif stage == "ctor_err":
            err_calls = [
                c
                for c in mock_main_logger.error.call_args_list
                if "name resolution" in str(c).lower()
            ]
            assert err_calls and "reportportal_host=" in str(err_calls[0])

    @pytest.mark.parametrize(
        ("stored", "params"),
        [
            pytest.param(_stored_result(failures=[]), None, id="empty-list"),
            pytest.param(
                {"result": {"job_name": "my-job", "jenkins_url": "https://j/1/"}},
                None,
                id="missing-key",
            ),
            pytest.param(
                _stored_result(
                    job_name="parent",
                    child_job_analyses=[
                        {
                            "job_name": "child-job",
                            "build_number": 42,
                            "jenkins_url": "https://j/child/42/",
                            "failures": [],
                            "failed_children": [],
                        }
                    ],
                ),
                {"child_job_name": "child-job", "child_build_number": 42},
                id="child-empty",
            ),
        ],
    )
    def test_endpoint_early_guard_skips_rp_calls(self, stored, params):
        resp, mock_rp, _, _ = _post_rp(stored=stored, params=params)
        assert resp.status_code == 200
        body = resp.json()
        assert body["pushed"] == 0
        assert "No failures to push" in body["errors"][0]
        mock_rp.find_launch.assert_not_called()

    def test_endpoint_content_toggles_forwarding_and_all_disabled(self):
        # All 3 disabled → error without calling RP
        resp, mock_rp, _, _ = _post_rp(
            stored=_stored_result(),
            env_overrides={
                "RP_PUSH_CLASSIFICATIONS": "false",
                "RP_PUSH_ROOTCOZ_URL": "false",
                "RP_PUSH_TRACKER_LINKS": "false",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["pushed"] == 0
        assert any(
            "All Report Portal push content toggles are disabled" in e
            for e in resp.json()["errors"]
        )
        mock_rp.find_launch.assert_not_called()

        # Partial toggles forwarded to push_classifications
        resp2, mock_rp2, _, _ = _post_rp(
            stored=_stored_result(),
            env_overrides={
                "RP_PUSH_CLASSIFICATIONS": "true",
                "RP_PUSH_ROOTCOZ_URL": "false",
                "RP_PUSH_TRACKER_LINKS": "true",
            },
        )
        assert resp2.status_code == 200
        kw = mock_rp2.push_classifications.call_args.kwargs
        assert kw["push_classifications"] is True
        assert kw["push_rootcoz_url"] is False
        assert kw["push_tracker_links"] is True

    @pytest.mark.parametrize(
        ("stored", "params", "tracked_in", "expected_scope", "expected_forwarded"),
        [
            pytest.param(
                _stored_result(),
                None,
                {
                    "test_a": [
                        {
                            "tracked_in_url": "https://github.com/org/repo/pull/42",
                            "tracked_in_type": "github",
                            "tracked_in_by": "u1",
                        }
                    ]
                },
                ("", 0),
                {
                    "test_a": [
                        {
                            "tracked_in_url": "https://github.com/org/repo/pull/42",
                            "tracked_in_type": "github",
                            "tracked_in_by": "u1",
                        }
                    ]
                },
                id="parent-scope",
            ),
            pytest.param(
                _CHILD_STORED,
                {"child_job_name": "child-job", "child_build_number": 42},
                {},
                ("child-job", 42),
                {},
                id="child-scope",
            ),
            pytest.param(
                _stored_result(),
                None,
                Exception("DB error"),
                ("", 0),
                {},
                id="db-error-graceful",
            ),
        ],
    )
    def test_endpoint_tracked_in_scoping_and_graceful_failure(
        self, stored, params, tracked_in, expected_scope, expected_forwarded
    ):
        resp, mock_rp, _, tracked_mock = _post_rp(
            stored=stored, params=params, tracked_in=tracked_in
        )
        assert resp.status_code == 200
        assert resp.json()["pushed"] == 1
        tracked_mock.assert_called_once_with(
            "some-job-id",
            child_job_name=expected_scope[0],
            child_build_number=expected_scope[1],
        )
        assert (
            mock_rp.push_classifications.call_args.kwargs["tracked_in_links"]
            == expected_forwarded
        )

    @patch("rootcoz.main.logger")
    def test_endpoint_pushed_by_forwarded_and_logged(self, mock_logger):
        resp, mock_rp, _, _ = _post_rp(stored=_stored_result(), job_id="some-job-id")
        assert resp.status_code == 200
        assert mock_rp.push_classifications.call_args.kwargs["pushed_by"] == "admin"
        info_calls = [
            c
            for c in mock_logger.info.call_args_list
            if c.args and "RP push requested" in c.args[0]
        ]
        assert info_calls
        _, logged_user, logged_job_id = info_calls[0].args
        assert logged_user == "admin"
        assert logged_job_id == "some-job-id"

    @pytest.mark.parametrize(
        ("stored", "params", "reviews", "expected_reviewed_by"),
        [
            pytest.param(
                _stored_result(test_name="test_a"),
                None,
                {"test_a": {"reviewed": True, "username": "bob", "updated_at": ""}},
                {"test_a": "bob"},
                id="top-level",
            ),
            pytest.param(
                _stored_result(test_name="TestClass::test_method"),
                None,
                {
                    "TestClass::test_method": {
                        "reviewed": True,
                        "username": "eve",
                        "updated_at": "",
                    }
                },
                {"TestClass::test_method": "eve"},
                id="preserves-colons",
            ),
            pytest.param(
                _CHILD_STORED,
                {"child_job_name": "child-job", "child_build_number": 42},
                {
                    "child-job#42::test_child_a": {
                        "reviewed": True,
                        "username": "carol",
                        "updated_at": "",
                    },
                    "other-child#99::test_child_a": {
                        "reviewed": True,
                        "username": "dave",
                        "updated_at": "",
                    },
                },
                {"test_child_a": "carol"},
                id="child-scoped",
            ),
            pytest.param(
                _CHILD_STORED,
                {"child_job_name": "child-job", "child_build_number": 42},
                {
                    "child-job#0::test_child_a": {
                        "reviewed": True,
                        "username": "wildcard_rev",
                        "updated_at": "",
                    }
                },
                {"test_child_a": "wildcard_rev"},
                id="wildcard-child-review",
            ),
            pytest.param(
                _CHILD_STORED,
                {"child_job_name": "child-job", "child_build_number": 42},
                {
                    "child-job#0::test_child_a": {
                        "reviewed": True,
                        "username": "wildcard_rev",
                        "updated_at": "",
                    },
                    "child-job#42::test_child_a": {
                        "reviewed": True,
                        "username": "exact_rev",
                        "updated_at": "",
                    },
                },
                {"test_child_a": "exact_rev"},
                id="exact-overrides-wildcard",
            ),
        ],
    )
    def test_endpoint_reviewed_by_scoping_and_precedence(
        self, stored, params, reviews, expected_reviewed_by
    ):
        resp, mock_rp, _, _ = _post_rp(stored=stored, params=params, reviews=reviews)
        assert resp.status_code == 200
        assert (
            mock_rp.push_classifications.call_args.kwargs["reviewed_by"]
            == expected_reviewed_by
        )

    @pytest.mark.parametrize(
        ("enabled", "expected_project"),
        [(False, ""), (True, "my-project")],
    )
    def test_capabilities_includes_reportportal(self, enabled, expected_project):
        from rootcoz.main import app

        with _rp_env(enabled=enabled):
            client = TestClient(
                app, raise_server_exceptions=False, headers=_AUTH_HEADERS
            )
            resp = client.get("/api/capabilities")
        assert resp.status_code == 200
        data = resp.json()
        assert data["reportportal"] is enabled
        assert data["reportportal_project"] == expected_project


class TestRPErrorHelpers:
    """Unit tests for _rp_error_message and _rp_push_error_result."""

    @pytest.mark.parametrize(
        ("exc_kind", "status", "json_val", "text", "user_has", "user_lacks", "log_has"),
        [
            (
                "resp",
                500,
                {"message": "Token expired"},
                "raw",
                ["500", "Token expired", "op"],
                [],
                [],
            ),
            (
                "resp",
                500,
                {"error": "other"},
                "raw text",
                ["500", "op"],
                ["raw text"],
                ["raw text"],
            ),
            (
                "resp",
                500,
                ["err1"],
                "the raw text",
                ["500", "op"],
                ["the raw text"],
                ["the raw text"],
            ),
            (
                "resp",
                500,
                "just a string",
                "the raw text",
                ["500"],
                ["the raw text"],
                ["the raw text"],
            ),
            (
                "bad_json",
                502,
                None,
                "Bad Gateway",
                ["502", "op"],
                ["Bad Gateway"],
                ["Bad Gateway"],
            ),
            (
                "no_resp",
                None,
                None,
                None,
                ["Error op"],
                ["connection refused"],
                ["ConnectionError", "connection refused"],
            ),
            (
                "resp",
                500,
                {"message": "Access denied"},
                '{"message": "Access denied", "debug": "internal detail"}',
                ["Access denied"],
                ["internal detail"],
                ["internal detail"],
            ),
        ],
        ids=[
            "dict-msg",
            "dict-no-msg",
            "list-body",
            "str-body",
            "json-err",
            "no-resp",
            "redacts-debug-body",
        ],
    )
    def test_rp_error_message(
        self, exc_kind, status, json_val, text, user_has, user_lacks, log_has
    ):
        from rootcoz.main import _rp_error_message

        if exc_kind == "no_resp":
            exc = ConnectionError("connection refused")
        else:
            resp = MagicMock(status_code=status, text=text)
            if exc_kind == "bad_json":
                resp.json.side_effect = ValueError("No JSON")
            else:
                resp.json.return_value = json_val
            exc = Exception("boom")
            exc.response = resp

        user_msg, log_msg = _rp_error_message(exc, "op")
        for s in user_has:
            assert s in user_msg
        for s in user_lacks:
            assert s not in user_msg
        for s in log_has:
            assert s in log_msg

    def test_rp_push_error_result(self):
        from rootcoz.main import _rp_push_error_result

        assert _rp_push_error_result("Some error")["errors"] == ["Some error"]
        res = _rp_push_error_result("Some error", launch_id=99)
        assert res["launch_id"] == 99
        assert res["errors"] == ["Some error"]


# -- Folded from test_reportportal_config.py ---------------------------------


class TestReportPortalSettings:
    """Test Report Portal settings fields and reportportal_enabled property."""

    @pytest.mark.parametrize(
        ("overrides", "expected"),
        [
            pytest.param({}, False, id="default-disabled"),
            pytest.param(
                {
                    "REPORTPORTAL_URL": "http://rp.example.com",
                    "REPORTPORTAL_API_TOKEN": "rp-token",  # pragma: allowlist secret
                    "REPORTPORTAL_PROJECT": "my-project",
                },
                True,
                id="all-configured",
            ),
            pytest.param(
                {
                    "REPORTPORTAL_API_TOKEN": "rp-token",  # pragma: allowlist secret
                    "REPORTPORTAL_PROJECT": "my-project",
                },
                False,
                id="missing-url",
            ),
            pytest.param(
                {
                    "REPORTPORTAL_URL": "http://rp.example.com",
                    "REPORTPORTAL_PROJECT": "my-project",
                },
                False,
                id="missing-token",
            ),
            pytest.param(
                {
                    "REPORTPORTAL_URL": "http://rp.example.com",
                    "REPORTPORTAL_API_TOKEN": "rp-token",  # pragma: allowlist secret
                },
                False,
                id="missing-project",
            ),
            pytest.param(
                {
                    "REPORTPORTAL_URL": "http://rp.example.com",
                    "REPORTPORTAL_API_TOKEN": "rp-token",  # pragma: allowlist secret
                    "REPORTPORTAL_PROJECT": "my-project",
                    "ENABLE_REPORTPORTAL": "false",
                },
                False,
                id="explicitly-disabled-overrides",
            ),
        ],
    )
    def test_rp_enabled_matrix(self, overrides, expected):
        with patch.dict(os.environ, _build_env(**overrides), clear=True):
            assert bool(Settings(_env_file=None).reportportal_enabled) is expected

    @pytest.mark.parametrize(
        ("overrides", "missing_var"),
        [
            (
                {
                    "ENABLE_REPORTPORTAL": "true",
                    "REPORTPORTAL_API_TOKEN": "rp-token",  # pragma: allowlist secret
                    "REPORTPORTAL_PROJECT": "my-project",
                },
                "REPORTPORTAL_URL",
            ),
            (
                {
                    "ENABLE_REPORTPORTAL": "true",
                    "REPORTPORTAL_URL": "http://rp.example.com",
                    "REPORTPORTAL_PROJECT": "my-project",
                },
                "REPORTPORTAL_API_TOKEN",
            ),
            (
                {
                    "ENABLE_REPORTPORTAL": "true",
                    "REPORTPORTAL_URL": "http://rp.example.com",
                    "REPORTPORTAL_API_TOKEN": "rp-token",  # pragma: allowlist secret
                },
                "REPORTPORTAL_PROJECT",
            ),
        ],
    )
    @patch("rootcoz.config.logger")
    def test_rp_warns_when_explicitly_enabled_but_field_missing(
        self, mock_logger, overrides, missing_var
    ):
        with patch.dict(os.environ, _build_env(**overrides), clear=True):
            assert not Settings(_env_file=None).reportportal_enabled
        mock_logger.warning.assert_called()
        assert missing_var in mock_logger.warning.call_args[0][0]


# -- Folded from test_reportportal_cli.py ------------------------------------


class TestPushReportPortalCLI:
    """Tests for CLI push_reportportal client method."""

    @pytest.mark.parametrize(
        ("status_code", "payload"),
        [
            (200, {"pushed": 3, "unmatched": [], "errors": [], "launch_id": 42}),
            (400, {"detail": "Report Portal is disabled"}),
            (404, {"detail": "Job not found"}),
        ],
    )
    def test_push_reportportal_cli(self, status_code, payload):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "POST"
            assert "/results/job-123/push-reportportal" in str(request.url)
            return httpx.Response(status_code, json=payload)

        client = _make_cli_client(handler)
        if status_code == 200:
            assert client.push_reportportal("job-123") == payload
        else:
            with pytest.raises(RootCozError) as exc_info:
                client.push_reportportal("job-123")
            assert exc_info.value.status_code == status_code
