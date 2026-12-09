"""Tests for the rootcoz CLI client."""

import json
from unittest.mock import patch

import httpx
import pytest

from rootcoz.cli.client import RootCozClient, RootCozError
from tests.conftest import (
    CLI_TEST_BASE_URL as BASE_URL,
)
from tests.conftest import (
    make_test_client as _make_client,
)

#: The tracker-credential keys no CLI request body may carry: the server reads
#: the caller's account token itself.
_CREDENTIAL_KEYS = {"github_token", "jira_token", "jira_email", "jira_sa_token"}


class TestRootCozError:
    def test_error_stores_status_and_detail(self):
        err = RootCozError(status_code=404, detail="Job not found")
        assert err.status_code == 404
        assert err.detail == "Job not found"
        assert "404" in str(err)
        assert "Job not found" in str(err)

    def test_error_without_detail(self):
        err = RootCozError(status_code=500)
        assert err.status_code == 500
        assert err.detail == ""


class TestRootCozClientHealth:
    def test_health(self):
        client = _make_client(
            lambda request: httpx.Response(200, json={"status": "healthy"})
        )
        result = client.health()
        assert result == {"status": "healthy"}

    def test_health_server_down(self):
        def raise_connect_error(request):
            raise httpx.ConnectError("Connection refused")

        client = _make_client(raise_connect_error)
        with pytest.raises(RootCozError) as exc_info:
            client.health()
        assert exc_info.value.status_code == 0

    def test_version(self):
        client = _make_client(
            lambda request: httpx.Response(200, json={"version": "4.5.0"})
        )
        result = client.version()
        assert result == {"version": "4.5.0"}


class TestRootCozClientResults:
    def test_list_results(self):
        sample_results = [
            {
                "job_id": "abc-123",
                "status": "completed",
                "jenkins_url": "https://jenkins.example.com/job/test/1/",
            },
            {
                "job_id": "def-456",
                "status": "running",
                "jenkins_url": "https://jenkins.example.com/job/test/2/",
            },
        ]
        client = _make_client(lambda request: httpx.Response(200, json=sample_results))
        result = client.list_results(limit=50)
        assert len(result) == 2
        assert result[0]["job_id"] == "abc-123"

    def test_list_results_analysis_state(self):
        def handler(request):
            assert request.url.params.get("analysis_state") == "submitted"
            return httpx.Response(200, json=[])

        client = _make_client(handler)
        result = client.list_results(limit=10, analysis_state="submitted")
        assert result == []

    def test_get_result(self):
        sample = {
            "job_id": "abc-123",
            "status": "completed",
            "result": {"summary": "All good"},
        }
        client = _make_client(lambda request: httpx.Response(200, json=sample))
        result = client.get_result("abc-123")
        assert result["job_id"] == "abc-123"

    def test_get_result_with_fields(self):
        def handler(request):
            assert request.url.params.get("fields") == "status,result.summary"
            return httpx.Response(
                200, json={"status": "completed", "result": {"summary": "x"}}
            )

        client = _make_client(handler)
        result = client.get_result("abc-123", fields="status,result.summary")
        assert result["status"] == "completed"

    def test_get_result_exposes_reanalysis_forward_link(self):
        client = _make_client(
            lambda request: httpx.Response(
                200,
                json={
                    "job_id": "abc-123",
                    "reanalyzed_to_job_ids": ["new-1", "new-2"],
                },
            )
        )
        assert client.get_result("abc-123")["reanalyzed_to_job_ids"] == [
            "new-1",
            "new-2",
        ]

    def test_get_result_returns_the_payload_of_an_in_progress_202(self):
        """GET /results answers 202 with a real body while the job is queued."""
        sample = {
            "job_id": "queued-job",
            "status": "pending",
            "queue": {
                "position": 1,
                "running": 1,
                "limit": 1,
                "message": "waiting for a free analysis slot",
            },
        }
        client = _make_client(lambda request: httpx.Response(202, json=sample))
        assert client.get_result("queued-job") == sample

    def test_get_result_still_raises_on_a_real_error_status(self):
        client = _make_client(
            lambda request: httpx.Response(500, json={"detail": "storage exploded"})
        )
        with pytest.raises(RootCozError) as exc_info:
            client.get_result("abc-123")
        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "storage exploded"

    def test_list_result_fields(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/results/fields"
            return httpx.Response(200, json={"fields": ["status", "job_id"]})

        client = _make_client(handler)
        result = client.list_result_fields()
        assert "status" in result["fields"]

    def test_list_incomplete_analyses(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/results/incomplete"
            assert request.url.params["limit"] == "25"
            return httpx.Response(
                200,
                json=[
                    {
                        "job_id": "job-1",
                        "job_name": "example",
                        "build_number": 7,
                        "incomplete_count": 2,
                        "test_names": ["t1", "t2"],
                    }
                ],
            )

        client = _make_client(handler)
        result = client.list_incomplete_analyses(limit=25)
        assert result[0]["job_id"] == "job-1"
        assert result[0]["test_names"] == ["t1", "t2"]

    def test_list_incomplete_analyses_default_limit_omits_param(self):
        def handler(request):
            assert request.url.path == "/api/results/incomplete"
            assert "limit" not in request.url.params
            return httpx.Response(200, json=[])

        client = _make_client(handler)
        assert client.list_incomplete_analyses() == []

    def test_get_result_not_found(self):
        client = _make_client(
            lambda request: httpx.Response(404, json={"detail": "Job not found"})
        )
        with pytest.raises(RootCozError) as exc_info:
            client.get_result("nonexistent")
        assert exc_info.value.status_code == 404

    def test_delete_job(self):
        client = _make_client(
            lambda request: httpx.Response(
                200, json={"status": "deleted", "job_id": "abc-123"}
            )
        )
        result = client.delete_job("abc-123")
        assert result["status"] == "deleted"

    def test_delete_jobs_bulk(self):
        def handler(request):
            assert request.method == "DELETE"
            assert request.url.path == "/api/results/bulk"
            body = json.loads(request.content)
            assert body["job_ids"] == ["abc", "def"]
            return httpx.Response(
                200, json={"deleted": ["abc", "def"], "failed": [], "total": 2}
            )

        client = _make_client(handler)
        result = client.delete_jobs_bulk(["abc", "def"])
        assert result["deleted"] == ["abc", "def"]
        assert result["total"] == 2

    def test_get_test_entries(self):
        sample = {
            "entries": [
                {"test_name": "test_a", "duration": 0.1, "status": "passed"},
                {"test_name": "test_b", "duration": 0.2, "status": "failed"},
            ],
            "total": 2,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }

        def handler(request):
            assert request.method == "GET"
            assert "/api/results/abc-123/tests" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_test_entries("abc-123")
        assert result["total"] == 2
        assert len(result["entries"]) == 2

    def test_get_test_entries_with_filters(self):
        def handler(request):
            params = dict(request.url.params)
            assert params.get("offset") == "10"
            assert params.get("limit") == "25"
            assert ("status", "passed") in request.url.params.multi_items()
            return httpx.Response(
                200,
                json={
                    "entries": [
                        {"test_name": "t", "duration": 0.0, "status": "passed"}
                    ],
                    "total": 1,
                    "offset": 10,
                    "limit": 25,
                    "has_more": False,
                },
            )

        client = _make_client(handler)
        result = client.get_test_entries(
            "abc-123", status=["passed"], offset=10, limit=25
        )
        assert result["total"] == 1

    def test_get_test_entries_not_found(self):
        client = _make_client(
            lambda request: httpx.Response(404, json={"detail": "Job not found"})
        )
        with pytest.raises(RootCozError) as exc_info:
            client.get_test_entries("nonexistent")
        assert exc_info.value.status_code == 404

    def test_get_full_result(self):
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
            "failures": [],
            "summary": {
                "total_failures": 0,
                "reviewed_count": 0,
                "classifications": {},
            },
            "tests": {
                "entries": [],
                "total": 13,
                "offset": 0,
                "limit": 50,
                "has_more": False,
            },
            "comments": [],
            "tracked_in": {},
        }

        def handler(request):
            assert request.method == "GET"
            assert "/api/results/abc-123/full" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_full_result("abc-123")
        assert result["job"]["job_id"] == "abc-123"
        assert result["tests"]["total"] == 13

    def test_get_full_result_with_filters(self):
        def handler(request):
            params = dict(request.url.params)
            assert params.get("offset") == "10"
            assert params.get("limit") == "25"
            assert ("status", "failed") in request.url.params.multi_items()
            assert params.get("child_job_name") == "runner"
            assert params.get("child_build_number") == "7"
            return httpx.Response(200, json={"job": {}, "failures": []})

        client = _make_client(handler)
        result = client.get_full_result(
            "abc-123",
            status=["failed"],
            child_job_name="runner",
            child_build_number=7,
            offset=10,
            limit=25,
        )
        assert result == {"job": {}, "failures": []}

    def test_get_full_result_accepts_202_running_job(self):
        """Running jobs answer 202 — the client must treat it as success."""

        def handler(request):
            return httpx.Response(
                202,
                json={
                    "job": {"job_id": "abc-123", "status": "running"},
                    "failures": [],
                },
            )

        client = _make_client(handler)
        result = client.get_full_result("abc-123")
        assert result["job"]["status"] == "running"

    def test_get_full_results(self):
        """The batch read sends repeated job_ids parameters, never a CSV."""
        envelope = {
            "jobs": [{"job": {"job_id": "abc-123"}}],
            "missing": ["def-456"],
            "forbidden": [],
        }

        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/results/full"
            assert request.url.params.get_list("job_ids") == ["abc-123", "def-456"]
            return httpx.Response(200, json=envelope)

        client = _make_client(handler)
        assert client.get_full_results(["abc-123", "def-456"]) == envelope

    def test_get_full_result_not_found(self):
        client = _make_client(
            lambda request: httpx.Response(404, json={"detail": "Job not found"})
        )
        with pytest.raises(RootCozError) as exc_info:
            client.get_full_result("nonexistent")
        assert exc_info.value.status_code == 404


class TestRootCozClientDashboard:
    def test_dashboard(self):
        """Test dashboard returns all jobs."""

        def dashboard_handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/dashboard"
            return httpx.Response(
                200, json=[{"job_id": "test-1", "status": "completed"}]
            )

        client = _make_client(dashboard_handler)
        result = client.dashboard()
        assert len(result) == 1
        assert result[0]["job_id"] == "test-1"

    def test_dashboard_submitters(self):
        """Test dashboard submitters unwraps the payload."""

        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/dashboard/submitters"
            return httpx.Response(200, json={"submitters": ["Yuli", "myakove"]})

        client = _make_client(handler)
        assert client.dashboard_submitters() == ["Yuli", "myakove"]

    def test_failed_test_names(self):
        """GET /api/dashboard/test-names returns the counted rows."""

        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/dashboard/test-names"
            assert request.url.params["q"] == "login"
            assert request.url.params["limit"] == "5"
            return httpx.Response(
                200,
                json={
                    "test_names": [
                        {"test_name": "tests.login.test_one", "failure_count": 3}
                    ]
                },
            )

        client = _make_client(handler)
        rows = client.failed_test_names(q="login", limit=5)
        assert rows == [{"test_name": "tests.login.test_one", "failure_count": 3}]

    def test_dashboard_filtered_submitted_by_repeatable(self):
        """Each submitted_by value is sent as its own query param."""

        def handler(request):
            assert request.url.path == "/api/dashboard/filtered"
            assert request.url.params.get_list("submitted_by") == ["Yuli", "mya"]
            return httpx.Response(200, json={"jobs": [], "total": 0})

        client = _make_client(handler)
        client.dashboard_filtered(submitted_by=["Yuli", "mya"])

    def test_dashboard_filtered_without_submitted_by(self):
        """No submitted_by values means no param at all."""

        def handler(request):
            assert "submitted_by" not in request.url.params
            return httpx.Response(200, json={"jobs": [], "total": 0})

        client = _make_client(handler)
        client.dashboard_filtered(submitted_by=[])

    def test_dashboard_filtered_test_result_sent_when_active(self):
        def handler(request):
            assert request.url.path == "/api/dashboard/filtered"
            assert request.url.params.get("test_result") == "has_failures"
            return httpx.Response(200, json={"jobs": [], "total": 0})

        client = _make_client(handler)
        client.dashboard_filtered(test_result="has_failures")

    def test_dashboard_filtered_test_result_omitted_for_all_or_empty(self):
        def handler(request):
            assert "test_result" not in request.url.params
            return httpx.Response(200, json={"jobs": [], "total": 0})

        client = _make_client(handler)
        client.dashboard_filtered()
        client.dashboard_filtered(test_result="all")
        client.dashboard_filtered(test_result="")


class TestRootCozClientAnalyze:
    def test_analyze(self):
        response_data = {
            "status": "queued",
            "job_id": "new-job-1",
            "message": "Analysis job queued.",
        }

        def handler(request):
            body = _parse_analyze_request(request)
            assert "sync" not in body
            return httpx.Response(202, json=response_data)

        client = _make_client(handler)
        result = client.analyze("my-job", 42)
        assert result["status"] == "queued"
        assert result["job_id"] == "new-job-1"

    def test_analyze_with_labels(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["labels"] == ["Nightly", "CNV"]
            return httpx.Response(202, json={"status": "queued", "job_id": "ml-1"})

        client = _make_client(handler)
        result = client.analyze("my-job", 1, labels=["Nightly", "CNV"])
        assert result["status"] == "queued"

    def test_analyze_with_metadata_scalars(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["team"] == "storage-platform"
            assert body["tier"] == "2"
            assert body["version"] == "5.1"
            return httpx.Response(202, json={"status": "queued", "job_id": "meta-1"})

        client = _make_client(handler)
        result = client.analyze(
            "my-job", 1, team="storage-platform", tier="2", version="5.1"
        )
        assert result["job_id"] == "meta-1"

    def test_submit_posts_submit_path(self):
        def handler(request):
            assert request.url.path == "/submit"
            return httpx.Response(202, json={"status": "queued", "job_id": "s-1"})

        client = _make_client(handler)
        result = client.submit("my-job", 42)
        assert result["job_id"] == "s-1"

    def test_submit_with_metadata_scalars(self):
        def handler(request):
            assert request.url.path == "/submit"
            body = json.loads(request.content)
            assert body["team"] == "storage-platform"
            assert body["tier"] == "2"
            assert body["version"] == "5.1"
            return httpx.Response(202, json={"status": "queued", "job_id": "s-meta"})

        client = _make_client(handler)
        result = client.submit(
            "my-job", 42, team="storage-platform", tier="2", version="5.1"
        )
        assert result["job_id"] == "s-meta"

    def test_analyze_submitted(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/results/job-1/analyze"
            return httpx.Response(202, json={"status": "queued", "job_id": "job-1"})

        client = _make_client(handler)
        result = client.analyze_submitted("job-1")
        assert result["job_id"] == "job-1"


class TestRootCozClientHistory:
    def test_get_test_history(self):
        sample = {"test_name": "tests.TestA.test_one", "failures": 3, "recent_runs": []}

        def handler(request):
            assert request.method == "GET"
            assert "/history/test/tests.TestA.test_one" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_test_history("tests.TestA.test_one")
        assert result["test_name"] == "tests.TestA.test_one"

    def test_search_by_signature(self):
        sample = {"signature": "sig-abc", "total_occurrences": 5, "tests": []}

        def handler(request):
            assert request.method == "GET"
            assert "signature=sig-abc" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.search_by_signature("sig-abc")
        assert result["signature"] == "sig-abc"

    def test_get_job_stats(self):
        sample = {"job_name": "ocp-e2e", "total_builds_analyzed": 10}

        def handler(request):
            assert request.method == "GET"
            assert "/history/stats/ocp-e2e" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_job_stats("ocp-e2e")
        assert result["job_name"] == "ocp-e2e"

    def test_get_all_failures(self):
        sample = {"failures": [], "total": 0, "limit": 50, "offset": 0}

        def handler(request):
            assert request.method == "GET"
            assert "/history/failures" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_all_failures()
        assert "failures" in result


class TestRootCozClientClassifications:
    def test_classify_test(self):
        response_data = {"id": 1}

        def handler(request):
            assert request.method == "POST"
            return httpx.Response(201, json=response_data)

        client = _make_client(handler)
        result = client.classify_test(
            test_name="tests.TestA.test_one",
            classification="FLAKY",
            reason="intermittent DNS",
            job_id="job-123",
        )
        assert result["id"] == 1

    def test_get_classifications(self):
        sample = {
            "classifications": [
                {
                    "test_name": "tests.TestA.test_one",
                    "classification": "PRODUCT BUG",
                    "error_signature": "sig-v1",
                    "error_signature_v2": "sig-v2",
                    "is_carried_forward": False,
                }
            ]
        }

        def handler(request):
            assert request.method == "GET"
            assert "/history/classifications" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_classifications()
        assert "classifications" in result
        row = result["classifications"][0]
        assert row["error_signature"] == "sig-v1"
        assert row["error_signature_v2"] == "sig-v2"
        assert row["is_carried_forward"] is False


class TestRootCozClientComments:
    def test_get_comments(self):
        sample = {"comments": [], "reviews": {}}

        def handler(request):
            assert request.method == "GET"
            assert "/results/job-1/comments" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_comments("job-1")
        assert "comments" in result

    def test_add_comment(self):
        response_data = {"id": 42}

        def handler(request):
            assert request.method == "POST"
            return httpx.Response(201, json=response_data)

        client = _make_client(handler)
        result = client.add_comment(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            comment="Opened JIRA-123",
        )
        assert result["id"] == 42

    def test_delete_comment(self):
        def handler(request):
            assert request.method == "DELETE"
            return httpx.Response(200, json={"status": "deleted"})

        client = _make_client(handler)
        result = client.delete_comment("job-1", 42)
        assert result["status"] == "deleted"


class TestRootCozClientTimeout:
    def test_timeout_raises_error(self):
        def raise_timeout(request):
            raise httpx.ReadTimeout("Read timed out")

        client = _make_client(raise_timeout)
        with pytest.raises(RootCozError) as exc_info:
            client.health()
        assert exc_info.value.status_code == 0
        assert "timed out" in exc_info.value.detail.lower()


class TestRootCozClientUsername:
    def test_username_sent_as_cookie(self):
        def check_cookie(request):
            assert request.headers.get("cookie") is not None
            assert "rootcoz_username=testuser" in request.headers.get("cookie", "")
            return httpx.Response(200, json={"status": "deleted", "job_id": "abc"})

        client = _make_client(check_cookie, username="testuser")
        client.delete_job("abc")


class TestMalformedUrl:
    def test_malformed_url_error(self):
        """Malformed URLs should raise RootCozError, not raw httpx exception."""
        client = RootCozClient(server_url="not-a-valid-url")
        with pytest.raises(RootCozError) as exc_info:
            client.health()
        assert exc_info.value.status_code == 0


class TestRootCozClientBugCreation:
    def test_preview_github_issue(self):
        response_data = {
            "title": "Fix: login handler",
            "body": "## Details...",
            "similar_issues": [],
        }

        def handler(request):
            assert request.method == "POST"
            assert "/preview-github-issue" in str(request.url)
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.preview_github_issue(
            job_id="job-1",
            test_name="tests.TestA.test_one",
        )
        assert result["title"] == "Fix: login handler"

    def test_preview_jira_bug(self):
        response_data = {
            "title": "DNS timeout",
            "body": "h2. Summary...",
            "similar_issues": [],
        }

        def handler(request):
            assert request.method == "POST"
            assert "/preview-jira-bug" in str(request.url)
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.preview_jira_bug(
            job_id="job-1",
            test_name="tests.TestA.test_one",
        )
        assert result["title"] == "DNS timeout"

    def test_create_github_issue(self):
        response_data = {
            "url": "https://github.com/org/repo/issues/99",
            "key": "",
            "title": "Bug: login fails",
            "comment_id": 42,
        }

        def handler(request):
            assert request.method == "POST"
            assert "/create-github-issue" in str(request.url)
            return httpx.Response(201, json=response_data)

        client = _make_client(handler)
        result = client.create_github_issue(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            title="Bug: login fails",
            body="Details...",
        )
        assert result["url"] == "https://github.com/org/repo/issues/99"

    def test_create_jira_bug(self):
        response_data = {
            "url": "https://jira.example.com/browse/PROJ-456",
            "key": "PROJ-456",
            "title": "DNS timeout",
            "comment_id": 43,
        }

        def handler(request):
            assert request.method == "POST"
            assert "/create-jira-bug" in str(request.url)
            return httpx.Response(201, json=response_data)

        client = _make_client(handler)
        result = client.create_jira_bug(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            title="DNS timeout",
            body="Description...",
        )
        assert result["key"] == "PROJ-456"

    def test_create_chat_issue(self):
        def handler(request):
            assert request.method == "POST"
            assert str(request.url).endswith("/api/chat-issue")
            # No credential ever rides in the request body.
            assert json.loads(request.content) == {
                "target": "jira",
                "title": "DNS timeout",
                "body": "Description...",
                "confirmation_id": "draft-1",
                "confirmation_code": "ABC234",
                "jira_project_key": "PROJ",
            }
            return httpx.Response(
                201,
                json={
                    "url": "https://jira.example.com/browse/PROJ-7",
                    "key": "PROJ-7",
                    "title": "DNS timeout",
                },
            )

        client = _make_client(handler)
        result = client.create_chat_issue(
            target="jira",
            title="DNS timeout",
            body="Description...",
            confirmation_id="draft-1",
            confirmation_code="ABC234",
            jira_project_key="PROJ",
        )
        assert result["key"] == "PROJ-7"

    def test_create_chat_issue_sends_the_github_destination(self):
        """CLI parity: the repo and run the draft binds must reach the server."""

        def handler(request):
            assert json.loads(request.content) == {
                "target": "github",
                "title": "DNS timeout",
                "body": "Description...",
                "confirmation_id": "draft-1",
                "confirmation_code": "ABC234",
                "repo": "org/tests",
                "job_id": "job-1",
            }
            return httpx.Response(
                201, json={"url": "https://github.com/org/tests/1", "number": 1}
            )

        result = _make_client(handler).create_chat_issue(
            target="github",
            title="DNS timeout",
            body="Description...",
            confirmation_id="draft-1",
            confirmation_code="ABC234",
            repo="org/tests",
            job_id="job-1",
        )
        assert result["number"] == 1

    def test_propose_chat_issue(self):
        def handler(request):
            assert request.method == "POST"
            assert str(request.url).endswith("/api/chat-issue/propose")
            assert json.loads(request.content) == {
                "target": "jira",
                "title": "DNS timeout",
                "body": "Description...",
            }
            return httpx.Response(
                201,
                json={
                    "confirmation_id": "draft-1",
                    "title": "DNS timeout",
                    "body": "Description...",
                },
            )

        client = _make_client(handler)
        result = client.propose_chat_issue(
            target="jira", title="DNS timeout", body="Description..."
        )
        assert result["confirmation_id"] == "draft-1"

    def test_propose_chat_issue_sends_the_github_destination(self):
        """The draft is proposed for the same repo and run the create names."""

        def handler(request):
            assert json.loads(request.content) == {
                "target": "github",
                "title": "DNS timeout",
                "body": "Description...",
                "repo": "org/tests",
                "job_id": "job-1",
            }
            return httpx.Response(201, json={"confirmation_id": "draft-1"})

        result = _make_client(handler).propose_chat_issue(
            target="github",
            title="DNS timeout",
            body="Description...",
            repo="org/tests",
            job_id="job-1",
        )
        assert result["confirmation_id"] == "draft-1"

    def test_override_classification(self):
        def handler(request):
            assert request.method == "PUT"
            assert "/override-classification" in str(request.url)
            return httpx.Response(
                200, json={"status": "ok", "classification": "PRODUCT BUG"}
            )

        client = _make_client(handler)
        result = client.override_classification(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            classification="PRODUCT BUG",
        )
        assert result["classification"] == "PRODUCT BUG"

    def test_override_pattern(self):
        def handler(request):
            assert request.method == "PUT"
            assert "/override-pattern" in str(request.url)
            return httpx.Response(200, json={"status": "ok", "pattern": "REGRESSION"})

        client = _make_client(handler)
        result = client.override_pattern(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            pattern="REGRESSION",
        )
        assert result["pattern"] == "REGRESSION"

    def test_preview_github_issue_with_child_job(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["child_job_name"] == "child-runner"
            assert body["child_build_number"] == 5
            return httpx.Response(
                200,
                json={"title": "Fix", "body": "Body", "similar_issues": []},
            )

        client = _make_client(handler)
        result = client.preview_github_issue(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            child_job_name="child-runner",
            child_build_number=5,
        )
        assert result["title"] == "Fix"


class TestRootCozClientCapabilities:
    def test_capabilities(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/capabilities"
            return httpx.Response(
                200, json={"github_issues_enabled": True, "jira_issues_enabled": False}
            )

        client = _make_client(handler)
        result = client.capabilities()
        assert result["github_issues_enabled"] is True
        assert result["jira_issues_enabled"] is False


class TestRootCozClientMentionableUsers:
    def test_get_mentionable_users(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/users/mentionable"
            return httpx.Response(200, json={"usernames": ["alice", "bob", "charlie"]})

        client = _make_client(handler)
        result = client.get_mentionable_users()
        assert result["usernames"] == ["alice", "bob", "charlie"]

    def test_get_mentionable_users_empty(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/users/mentionable"
            return httpx.Response(200, json={"usernames": []})

        client = _make_client(handler)
        result = client.get_mentionable_users()
        assert result["usernames"] == []


class TestRootCozClientMentions:
    def test_get_mentions(self):
        payload = {
            "mentions": [{"id": 1, "comment": "@alice hi", "username": "bob"}],
            "total": 1,
            "unread_count": 1,
        }

        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/users/mentions"
            assert request.url.params["limit"] == "50"
            return httpx.Response(200, json=payload)

        client = _make_client(handler, username="alice")
        result = client.get_mentions(limit=50)
        assert result["total"] == 1
        assert result["mentions"][0]["comment"] == "@alice hi"

    def test_get_mentions_unread_only(self):
        def handler(request):
            assert request.url.params.get("unread_only") == "true"
            return httpx.Response(
                200, json={"mentions": [], "total": 0, "unread_count": 0}
            )

        client = _make_client(handler, username="alice")
        client.get_mentions(unread_only=True)

    def test_mark_mentions_read(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/users/mentions/read"
            import json

            body = json.loads(request.content)
            assert body["comment_ids"] == [10, 20]
            return httpx.Response(200, json={"ok": True})

        client = _make_client(handler, username="alice")
        result = client.mark_mentions_read([10, 20])
        assert result["ok"] is True

    def test_mark_all_mentions_read(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/users/mentions/read-all"
            return httpx.Response(200, json={"marked_read": 5})

        client = _make_client(handler, username="alice")
        result = client.mark_all_mentions_read()
        assert result["marked_read"] == 5


class TestRootCozClientPreviewWithAiConfig:
    def test_preview_github_issue_with_ai_config(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["ai_provider"] == "claude"
            assert body["ai_model"] == "opus-4"
            return httpx.Response(
                200,
                json={"title": "Fix", "body": "Body", "similar_issues": []},
            )

        client = _make_client(handler)
        result = client.preview_github_issue(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            ai_provider="claude",
            ai_model="opus-4",
        )
        assert result["title"] == "Fix"

    def test_preview_jira_bug_with_ai_config(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["ai_provider"] == "gemini"
            assert body["ai_model"] == "2.5-pro"
            return httpx.Response(
                200,
                json={"title": "Bug", "body": "Desc", "similar_issues": []},
            )

        client = _make_client(handler)
        result = client.preview_jira_bug(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            ai_provider="gemini",
            ai_model="2.5-pro",
        )
        assert result["title"] == "Bug"

    def test_preview_github_issue_without_ai_config_omits_fields(self):
        def handler(request):
            body = json.loads(request.content)
            assert "ai_provider" not in body
            assert "ai_model" not in body
            return httpx.Response(
                200,
                json={"title": "Fix", "body": "Body", "similar_issues": []},
            )

        client = _make_client(handler)
        client.preview_github_issue(
            job_id="job-1",
            test_name="tests.TestA.test_one",
        )


class TestRootCozClientIssueTokens:
    """Tracker commands send choices only — never a tracker credential.

    The credential is the caller's account token saved in Profile Settings,
    which the server reads itself, so no request body can carry one.
    """

    def test_tracker_bodies_carry_no_credentials(self):
        bodies: list[dict] = []

        def handler(request):
            bodies.append(json.loads(request.content))
            path = str(request.url)
            if "jira-projects" in path or "jira-security-levels" in path:
                return httpx.Response(200, json=[])
            if "create-github-issue" in path:
                return httpx.Response(
                    201,
                    json={
                        "url": "https://github.com/org/repo/issues/1",
                        "key": "",
                        "title": "Bug",
                        "comment_id": 1,
                    },
                )
            if "create-jira-bug" in path:
                return httpx.Response(
                    201,
                    json={
                        "url": "https://jira.example.com/browse/PROJ-1",
                        "key": "PROJ-1",
                        "title": "Bug",
                        "comment_id": 1,
                    },
                )
            return httpx.Response(
                200, json={"title": "Fix", "body": "Body", "similar_issues": []}
            )

        client = _make_client(handler)
        client.preview_github_issue(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            github_repo_url="https://github.com/org/repo",
        )
        client.create_github_issue(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            title="Bug",
            body="Details",
            github_repo_url="https://github.com/org/repo",
        )
        client.preview_jira_bug(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            jira_project_key="PROJ",
            jira_security_level="Restricted",
        )
        client.create_jira_bug(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            title="Bug",
            body="Details",
            jira_project_key="PROJ",
            jira_security_level="Restricted",
        )
        client.jira_projects(query="PRO")
        client.jira_security_levels(project_key="PROJ")

        assert len(bodies) == 6
        for body in bodies:
            assert not _CREDENTIAL_KEYS & set(body), body
        # The destination choices are still sent
        assert bodies[0]["github_repo_url"] == "https://github.com/org/repo"
        assert bodies[1]["github_repo_url"] == "https://github.com/org/repo"
        assert bodies[2]["jira_project_key"] == "PROJ"
        assert bodies[3]["jira_security_level"] == "Restricted"
        assert bodies[4]["query"] == "PRO"
        assert bodies[5]["project_key"] == "PROJ"

    def test_get_issue_prompt(self):
        def handler(request):
            assert request.method == "GET"
            assert "/results/job-1/issue-prompt" in str(request.url)
            return httpx.Response(200, json={"prompt": "Include product version"})

        client = _make_client(handler)
        result = client.get_issue_prompt(job_id="job-1")
        assert result["prompt"] == "Include product version"

    def test_preview_github_issue_with_issue_prompt(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["issue_prompt"] == "Include CNV version"
            return httpx.Response(
                200, json={"title": "T", "body": "B", "similar_issues": []}
            )

        client = _make_client(handler)
        result = client.preview_github_issue(
            job_id="job-1",
            test_name="test_one",
            issue_prompt="Include CNV version",
        )
        assert result["title"] == "T"

    def test_preview_jira_bug_with_issue_prompt(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["issue_prompt"] == "Include OCP version"
            return httpx.Response(
                200, json={"title": "T", "body": "B", "similar_issues": []}
            )

        client = _make_client(handler)
        result = client.preview_jira_bug(
            job_id="job-1",
            test_name="test_one",
            issue_prompt="Include OCP version",
        )
        assert result["title"] == "T"

    def test_create_jira_bug_includes_jira_security_level(self):
        def handler(request):
            assert request.method == "POST"
            assert "/results/job-1/create-jira-bug" in str(request.url)
            body = json.loads(request.content)
            assert body["jira_security_level"] == "Restricted"
            return httpx.Response(
                201,
                json={
                    "url": "https://jira.example.com/browse/PROJ-2",
                    "key": "PROJ-2",
                    "title": "Bug",
                    "comment_id": 1,
                },
            )

        client = _make_client(handler)
        result = client.create_jira_bug(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            title="Bug",
            body="Details",
            jira_security_level="Restricted",
        )
        assert result["key"] == "PROJ-2"


class TestRootCozClientReview:
    def test_get_review_status(self):
        sample = {"total_failures": 5, "reviewed_count": 3, "comment_count": 7}

        def handler(request):
            assert request.method == "GET"
            assert "/results/job-1/review-status" in str(request.url)
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_review_status("job-1")
        assert result["total_failures"] == 5
        assert result["reviewed_count"] == 3
        assert result["comment_count"] == 7

    def test_set_reviewed(self):
        def handler(request):
            assert request.method == "PUT"
            assert "/results/job-1/reviewed" in str(request.url)
            body = json.loads(request.content)
            assert body["test_name"] == "tests.TestA.test_one"
            assert body["reviewed"] is True
            return httpx.Response(200, json={"status": "ok", "reviewed_by": "alice"})

        client = _make_client(handler, username="alice")
        result = client.set_reviewed(
            job_id="job-1", test_name="tests.TestA.test_one", reviewed=True
        )
        assert result["status"] == "ok"
        assert result["reviewed_by"] == "alice"

    def test_set_reviewed_with_child_job(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["test_name"] == "tests.TestA.test_one"
            assert body["reviewed"] is False
            assert body["child_job_name"] == "child-runner"
            assert body["child_build_number"] == 5
            return httpx.Response(200, json={"status": "ok", "reviewed_by": "bob"})

        client = _make_client(handler)
        result = client.set_reviewed(
            job_id="job-1",
            test_name="tests.TestA.test_one",
            reviewed=False,
            child_job_name="child-runner",
            child_build_number=5,
        )
        assert result["status"] == "ok"

    def test_enrich_comments(self):
        payload = {
            "enrichments": {"comment-1": [{"kind": "pr", "state": "merged"}]},
            "failed": False,
        }

        def handler(request):
            assert request.method == "GET"
            assert "/results/job-1/enrich-comments" in str(request.url)
            return httpx.Response(200, json=payload)

        client = _make_client(handler)
        result = client.enrich_comments("job-1")
        assert result == payload


class TestRootCozClientExcludeJobId:
    def test_get_test_history_with_exclude(self):
        def handler(request):
            assert request.method == "GET"
            assert "exclude_job_id=job-99" in str(request.url)
            return httpx.Response(
                200, json={"test_name": "t", "failures": 0, "recent_runs": []}
            )

        client = _make_client(handler)
        client.get_test_history("t", exclude_job_id="job-99")

    def test_search_by_signature_with_exclude(self):
        def handler(request):
            assert request.method == "GET"
            assert "exclude_job_id=job-99" in str(request.url)
            return httpx.Response(
                200, json={"signature": "s", "total_occurrences": 0, "tests": []}
            )

        client = _make_client(handler)
        client.search_by_signature("s", exclude_job_id="job-99")

    def test_get_job_stats_with_exclude(self):
        def handler(request):
            assert request.method == "GET"
            assert "exclude_job_id=job-99" in str(request.url)
            return httpx.Response(
                200, json={"job_name": "j", "total_builds_analyzed": 0}
            )

        client = _make_client(handler)
        client.get_job_stats("j", exclude_job_id="job-99")


class TestRootCozClientClassificationsParentJobName:
    def test_get_classifications_with_parent_job_name(self):
        def handler(request):
            assert request.method == "GET"
            assert "parent_job_name=parent-job" in str(request.url)
            return httpx.Response(200, json={"classifications": []})

        client = _make_client(handler)
        client.get_classifications(parent_job_name="parent-job")


class TestRootCozClientVerifySSL:
    def test_verify_ssl_default_true(self):
        """Client should verify SSL by default."""
        with patch("rootcoz.cli.client.httpx.Client") as mock_httpx:
            RootCozClient(server_url=BASE_URL)
            _, kwargs = mock_httpx.call_args
            assert kwargs.get("verify", True) is True

    def test_verify_ssl_false_passes_to_httpx(self):
        """Client should pass verify=False to httpx when verify_ssl=False."""
        with patch("rootcoz.cli.client.httpx.Client") as mock_httpx:
            RootCozClient(server_url=BASE_URL, verify_ssl=False)
            _, kwargs = mock_httpx.call_args
            assert kwargs["verify"] is False

    def test_verify_ssl_true_passes_to_httpx(self):
        """Client should pass verify=True to httpx when verify_ssl=True."""
        with patch("rootcoz.cli.client.httpx.Client") as mock_httpx:
            RootCozClient(server_url=BASE_URL, verify_ssl=True)
            _, kwargs = mock_httpx.call_args
            assert kwargs.get("verify", True) is True


def _parse_analyze_request(request):
    """Assert method/path and return parsed body for /analyze handlers."""
    assert request.method == "POST"
    assert request.url.path == "/analyze"
    return json.loads(request.content)


class TestRootCozClientAnalyzeFile:
    def test_analyze_file_sends_correct_body(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["type"] == "file"
            assert body["raw_xml"] == "<testsuites/>"
            assert body["ai_provider"] == "claude"
            return httpx.Response(202, json={"status": "queued", "job_id": "f1"})

        client = _make_client(handler)
        result = client.analyze_file("<testsuites/>", ai_provider="claude")
        assert result["status"] == "queued"

    def test_analyze_file_with_name_and_tags(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["type"] == "file"
            assert body["name"] == "my-file-analysis"
            assert body["tags"] == ["regression"]
            return httpx.Response(202, json={"status": "queued", "job_id": "f2"})

        client = _make_client(handler)
        result = client.analyze_file(
            "<testsuites/>", name="my-file-analysis", tags=["regression"]
        )
        assert result["status"] == "queued"

    def test_analyze_file_with_labels(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["type"] == "file"
            assert body["labels"] == ["Nightly", "CNV"]
            assert "tags" not in body
            return httpx.Response(202, json={"status": "queued", "job_id": "f-labels"})

        client = _make_client(handler)
        result = client.analyze_file("<testsuites/>", labels=["Nightly", "CNV"])
        assert result["status"] == "queued"

    def test_analyze_file_minimal_body(self):
        def handler(request):
            body = json.loads(request.content)
            assert body == {"type": "file", "raw_xml": "<testsuites/>"}
            return httpx.Response(202, json={"status": "queued", "job_id": "f3"})

        client = _make_client(handler)
        client.analyze_file("<testsuites/>")

    def test_analyze_file_with_job_name(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["type"] == "file"
            assert body["job_name"] == "my-junit-suite"
            return httpx.Response(202, json={"status": "queued", "job_id": "f4"})

        client = _make_client(handler)
        result = client.analyze_file("<testsuites/>", job_name="my-junit-suite")
        assert result["status"] == "queued"

    def test_submit_file_with_job_name(self):
        def handler(request):
            assert request.url.path == "/submit"
            body = json.loads(request.content)
            assert body["type"] == "file"
            assert body["job_name"] == "my-junit-suite"
            return httpx.Response(202, json={"status": "queued", "job_id": "f5"})

        client = _make_client(handler)
        result = client.submit_file("<testsuites/>", job_name="my-junit-suite")
        assert result["status"] == "queued"

    def test_analyze_and_submit_file_with_metadata_scalars(self):
        seen: list[tuple[str, dict]] = []

        def handler(request):
            seen.append((request.url.path, json.loads(request.content)))
            return httpx.Response(202, json={"status": "queued", "job_id": "fm-1"})

        client = _make_client(handler)
        client.analyze_file(
            "<testsuites/>", team="storage-platform", tier="2", version="5.1"
        )
        client.submit_file(
            "<testsuites/>", team="storage-platform", tier="2", version="5.1"
        )
        assert [p for p, _ in seen] == ["/analyze", "/submit"]
        for _, body in seen:
            assert body["team"] == "storage-platform"
            assert body["tier"] == "2"
            assert body["version"] == "5.1"


class TestRootCozClientAnalyzeRaw:
    """Tests for RootCozClient.analyze/submit with type='raw' and job_name (#733)."""

    def test_analyze_raw_with_job_name(self):
        def handler(request):
            assert request.url.path == "/analyze"
            body = json.loads(request.content)
            assert body["type"] == "raw"
            assert body["job_name"] == "my-raw-job"
            assert body["failures"] == [{"test_name": "t.Foo", "error_message": "boom"}]
            return httpx.Response(202, json={"status": "queued", "job_id": "r1"})

        client = _make_client(handler)
        result = client.analyze(
            job_name="my-raw-job",
            type="raw",
            failures=[{"test_name": "t.Foo", "error_message": "boom"}],
        )
        assert result["status"] == "queued"

    def test_submit_raw_with_job_name(self):
        def handler(request):
            assert request.url.path == "/submit"
            body = json.loads(request.content)
            assert body["type"] == "raw"
            assert body["job_name"] == "my-raw-job"
            return httpx.Response(202, json={"status": "queued", "job_id": "r2"})

        client = _make_client(handler)
        result = client.submit(
            job_name="my-raw-job",
            type="raw",
            failures=[{"test_name": "t.Foo", "error_message": "boom"}],
        )
        assert result["status"] == "queued"

    def test_analyze_raw_omits_unset_job_name(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["type"] == "raw"
            assert "job_name" not in body
            return httpx.Response(202, json={"status": "queued", "job_id": "r3"})

        client = _make_client(handler)
        client.analyze(
            type="raw",
            failures=[{"test_name": "t.Foo", "error_message": "boom"}],
        )

    def test_analyze_raw_sends_explicit_empty_job_name(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["type"] == "raw"
            assert body["job_name"] == ""
            return httpx.Response(202, json={"status": "queued", "job_id": "r4"})

        client = _make_client(handler)
        client.analyze(
            job_name="",
            type="raw",
            failures=[{"test_name": "t.Foo", "error_message": "boom"}],
        )


class TestRootCozClientAnalyzeProw:
    def test_analyze_prow_sends_correct_body(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["type"] == "prow"
            assert body["prow_job_name"] == "periodic-ci-e2e-aws"
            assert body["build_id"] == "1234567890"
            assert body["ai_provider"] == "claude"
            return httpx.Response(202, json={"status": "queued", "job_id": "p1"})

        client = _make_client(handler)
        result = client.analyze(
            type="prow",
            prow_job_name="periodic-ci-e2e-aws",
            build_id="1234567890",
            ai_provider="claude",
        )
        assert result["status"] == "queued"

    def test_analyze_prow_with_name_and_tags(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["type"] == "prow"
            assert body["name"] == "my-prow-analysis"
            assert body["tags"] == ["nightly"]
            return httpx.Response(202, json={"status": "queued", "job_id": "p2"})

        client = _make_client(handler)
        result = client.analyze(
            type="prow",
            prow_job_name="job",
            build_id="123",
            name="my-prow-analysis",
            tags=["nightly"],
        )
        assert result["status"] == "queued"

    def test_analyze_prow_with_custom_url_and_bucket(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["prow_url"] == "https://prow.custom.org"
            assert body["gcs_bucket"] == "custom-bucket"
            return httpx.Response(202, json={"status": "queued", "job_id": "p3"})

        client = _make_client(handler)
        result = client.analyze(
            type="prow",
            prow_job_name="job",
            build_id="123",
            prow_url="https://prow.custom.org",
            gcs_bucket="custom-bucket",
        )
        assert result["status"] == "queued"

    def test_analyze_prow_minimal_body(self):
        def handler(request):
            body = json.loads(request.content)
            assert body == {
                "type": "prow",
                "prow_job_name": "my-job",
                "build_id": "42",
            }
            return httpx.Response(202, json={"status": "queued", "job_id": "p4"})

        client = _make_client(handler)
        client.analyze(type="prow", prow_job_name="my-job", build_id="42")


class TestRootCozClientAnalyzeAdditionalRepos:
    def test_analyze_passes_additional_repos(self):
        """additional_repos is forwarded in the request body."""
        repos = [{"name": "infra", "url": "https://github.com/org/infra"}]

        def handler(request):
            body = _parse_analyze_request(request)
            assert body["additional_repos"] == repos
            return httpx.Response(202, json={"status": "queued", "job_id": "x"})

        client = _make_client(handler)
        result = client.analyze("my-job", 1, additional_repos=repos)
        assert result["status"] == "queued"


class TestRootCozClientAnalyzeExtras:
    def test_analyze_with_ai_provider(self):
        def handler(request):
            body = _parse_analyze_request(request)
            assert body["ai_provider"] == "claude"
            assert body["ai_model"] == "opus"
            return httpx.Response(202, json={"status": "queued", "job_id": "x"})

        client = _make_client(handler)
        result = client.analyze(
            "my-job",
            1,
            ai_provider="claude",
            ai_model="opus",
        )
        assert result["status"] == "queued"

    def test_analyze_with_all_optional_fields(self):
        """All optional kwargs should be included in the POST body."""
        extras = {
            "jenkins_url": "https://jenkins.local",
            "jenkins_user": "admin",
            "jenkins_password": "s3cret",  # pragma: allowlist secret
            "jenkins_ssl_verify": False,
            "jenkins_timeout": 60,
            "jenkins_artifacts_max_size_mb": 50,
            "get_job_artifacts": True,
            "tests_repo_url": "https://github.com/org/tests",
            "jira_url": "https://jira.example.com",
            "jira_project_key": "PROJ",
            "jira_ssl_verify": True,
            "jira_max_results": 25,
            "github_token": "ghp_abc123",
            "ai_call_timeout": 10,
            "enable_jira": True,
            "raw_prompt": "extra instructions",
        }

        def handler(request):
            body = _parse_analyze_request(request)
            assert body["job_name"] == "my-job"
            assert body["build_number"] == 1
            for key, value in extras.items():
                assert body[key] == value, (
                    f"Expected {key}={value}, got {body.get(key)}"
                )
            return httpx.Response(202, json={"status": "queued", "job_id": "x"})

        client = _make_client(handler)
        result = client.analyze("my-job", 1, **extras)
        assert result["status"] == "queued"

    def test_analyze_with_wait_for_completion_fields(self):
        """Wait-for-completion fields should be included in the POST body."""

        def handler(request):
            body = _parse_analyze_request(request)
            assert body["wait_for_completion"] is False
            assert body["poll_interval_minutes"] == 5
            assert body["max_wait_minutes"] == 30
            return httpx.Response(202, json={"status": "queued", "job_id": "x"})

        client = _make_client(handler)
        result = client.analyze(
            "my-job",
            1,
            wait_for_completion=False,
            poll_interval_minutes=5,
            max_wait_minutes=30,
        )
        assert result["status"] == "queued"

    def test_analyze_with_peer_ai_configs(self):
        """peer_ai_configs kwargs should be included in the POST body."""

        def handler(request):
            body = _parse_analyze_request(request)
            assert body["peer_ai_configs"] == [
                {"ai_provider": "cursor", "ai_model": "gpt-5"},
                {"ai_provider": "gemini", "ai_model": "2.5-pro"},
            ]
            assert body["peer_analysis_max_rounds"] == 5
            return httpx.Response(202, json={"status": "queued", "job_id": "x"})

        client = _make_client(handler)
        result = client.analyze(
            "my-job",
            1,
            peer_ai_configs=[
                {"ai_provider": "cursor", "ai_model": "gpt-5"},
                {"ai_provider": "gemini", "ai_model": "2.5-pro"},
            ],
            peer_analysis_max_rounds=5,
        )
        assert result["status"] == "queued"

    def test_analyze_without_extras_sends_minimal_body(self):
        """Without extras, only job_name and build_number should be in the body."""

        def handler(request):
            body = _parse_analyze_request(request)
            assert body == {"type": "jenkins", "job_name": "my-job", "build_number": 1}
            return httpx.Response(202, json={"status": "queued", "job_id": "x"})

        client = _make_client(handler)
        result = client.analyze("my-job", 1)
        assert result["status"] == "queued"


class TestRootCozClientValidateToken:
    def test_validate_github_token(self):
        def handler(request):
            assert request.method == "POST"
            assert "/api/validate-token" in str(request.url)
            body = json.loads(request.content)
            assert body["token_type"] == "github"
            assert body["token"] == "ghp_test"
            return httpx.Response(
                200,
                json={
                    "valid": True,
                    "username": "testuser",
                    "message": "Authenticated as testuser",
                },
            )

        client = _make_client(handler)
        result = client.validate_token(token_type="github", token="ghp_test")
        assert result["valid"] is True

    def test_validate_jira_token_with_email(self):
        def handler(request):
            assert request.method == "POST"
            assert "/api/validate-token" in str(request.url)
            body = json.loads(request.content)
            assert body["token_type"] == "jira"
            assert body["token"] == "jira-tok"
            assert body["email"] == "user@example.com"
            return httpx.Response(
                200,
                json={
                    "valid": True,
                    "username": "User",
                    "message": "Authenticated as User",
                },
            )

        client = _make_client(handler)
        result = client.validate_token(
            token_type="jira",
            token="jira-tok",
            email="user@example.com",
        )
        assert result["valid"] is True

    def test_validate_token_without_email_omits_field(self):
        def handler(request):
            assert request.method == "POST"
            assert "/api/validate-token" in str(request.url)
            body = json.loads(request.content)
            assert "email" not in body
            assert body["token_type"] == "jira"
            assert body["token"] == "jira-tok"
            return httpx.Response(
                200, json={"valid": True, "username": "u", "message": "ok"}
            )

        client = _make_client(handler)
        client.validate_token(token_type="jira", token="jira-tok")


class TestRootCozClientJiraProjects:
    def test_jira_projects(self):
        def handler(request):
            assert request.method == "POST"
            assert "/api/jira-projects" in str(request.url)
            body = json.loads(request.content)
            assert not _CREDENTIAL_KEYS & set(body)
            return httpx.Response(200, json=[{"key": "PROJ", "name": "My Project"}])

        client = _make_client(handler)
        result = client.jira_projects()
        assert len(result) == 1
        assert result[0]["key"] == "PROJ"


class TestRootCozClientJiraSecurityLevels:
    def test_jira_security_levels(self):
        def handler(request):
            assert request.method == "POST"
            assert "/api/jira-security-levels" in str(request.url)
            body = json.loads(request.content)
            assert body["project_key"] == "PROJ"
            assert not _CREDENTIAL_KEYS & set(body)
            return httpx.Response(
                200,
                json=[{"id": "10", "name": "Internal", "description": "Internal only"}],
            )

        client = _make_client(handler)
        result = client.jira_security_levels("PROJ")
        assert len(result) == 1
        assert result[0]["name"] == "Internal"


class TestRootCozClientReAnalyze:
    def test_re_analyze(self):
        response_data = {
            "status": "queued",
            "job_id": "new-reanalysis-1",
            "message": "Re-analysis job queued.",
        }

        def handler(request):
            assert request.method == "POST"
            assert "/re-analyze/old-job-1" in str(request.url)
            body = json.loads(request.content)
            assert body == {}
            return httpx.Response(202, json=response_data)

        client = _make_client(handler)
        result = client.re_analyze("old-job-1")
        assert result["status"] == "queued"
        assert result["job_id"] == "new-reanalysis-1"


class TestRootCozClientFailure:
    def test_get_failure(self):
        response_data = {
            "job_id": "job-1",
            "failure": {"id": "uuid-1", "test_name": "test_x", "error": "err"},
            "child_job_name": "",
            "child_build_number": 0,
        }

        def handler(request):
            assert request.method == "GET"
            assert "/api/failures/uuid-1" in str(request.url)
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.get_failure("uuid-1")
        assert result["job_id"] == "job-1"
        assert result["failure"]["id"] == "uuid-1"

    def test_re_analyze_failure(self):
        response_data = {
            "status": "queued",
            "job_id": "new-job-1",
            "message": "Failure re-analysis job queued.",
        }

        def handler(request):
            assert request.method == "POST"
            assert "/api/failures/uuid-1/re-analyze" in str(request.url)
            body = json.loads(request.content)
            assert body == {}
            return httpx.Response(202, json=response_data)

        client = _make_client(handler)
        result = client.re_analyze_failure("uuid-1")
        assert result["status"] == "queued"
        assert result["job_id"] == "new-job-1"


class TestRootCozClientPushReportPortal:
    def test_push_reportportal(self):
        response_data = {
            "pushed": 3,
            "unmatched": [],
            "errors": [],
            "launch_id": 42,
        }

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/push-reportportal" in str(request.url)
            assert "child_job_name" not in request.url.params
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_reportportal("job-123")
        assert result["pushed"] == 3
        assert result["launch_id"] == 42

    def test_push_reportportal_child_job(self):
        response_data = {
            "pushed": 1,
            "unmatched": [],
            "errors": [],
            "launch_id": 55,
        }

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/push-reportportal" in str(request.url)
            assert request.url.params.get("child_job_name") == "my-child"
            assert request.url.params.get("child_build_number") == "42"
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_reportportal(
            "job-123", child_job_name="my-child", child_build_number=42
        )
        assert result["pushed"] == 1

    def test_push_reportportal_preserves_explicit_empty_child_job_name(self):
        """Explicit empty child_job_name is forwarded so server rejects 400."""
        response_data = {
            "pushed": 0,
            "unmatched": [],
            "errors": [],
            "launch_id": None,
        }

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-1/push-reportportal" in str(request.url)
            assert "child_job_name" in request.url.params
            assert request.url.params.get("child_job_name") == ""
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_reportportal("job-1", child_job_name="")
        assert result["pushed"] == 0

    def test_push_reportportal_error(self):
        def handler(request):
            return httpx.Response(400, json={"detail": "Report Portal is disabled"})

        client = _make_client(handler)
        with pytest.raises(RootCozError) as exc_info:
            client.push_reportportal("job-123")
        assert exc_info.value.status_code == 400


class TestRootCozClientExporters:
    def test_push_to_exporter(self):
        response_data = {
            "pushed": 3,
            "unmatched": [],
            "errors": [],
            "message": "Pushed 3 item(s)",
        }

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/push/reportportal" in str(request.url)
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter("job-123", "reportportal")
        assert result["pushed"] == 3
        assert result["message"] == "Pushed 3 item(s)"

    def test_push_to_exporter_child_job(self):
        response_data = {"pushed": 1, "errors": []}

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/push/reportportal" in str(request.url)
            assert request.url.params.get("child_job_name") == "my-child"
            assert request.url.params.get("child_build_number") == "42"
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter(
            "job-123",
            "reportportal",
            child_job_name="my-child",
            child_build_number=42,
        )
        assert result["pushed"] == 1

    def test_push_to_exporter_greenwave_params(self):
        response_data = {
            "pushed": 1,
            "skipped": 0,
            "waived": 1,
            "errors": [],
            "message": "Pushed 1 result(s) to ResultsDB",
        }

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/push/greenwave" in str(request.url)
            assert request.url.params.get("subject_identifier") == "pkg-1.0-1.el10"
            assert request.url.params.get("waiver_comment") == "known flake"
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter(
            "job-123",
            "greenwave",
            subject_identifier="pkg-1.0-1.el10",
            waiver_comment="known flake",
        )
        assert result["pushed"] == 1
        assert result["waived"] == 1

    def test_push_to_exporter_omits_unset_params(self):
        response_data = {"pushed": 0, "errors": []}

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/push/greenwave" in str(request.url)
            assert "child_job_name" not in request.url.params
            assert "subject_identifier" not in str(request.url)
            assert "waiver_comment" not in str(request.url)
            assert "product_version" not in str(request.url)
            assert "testcase" not in str(request.url)
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter("job-123", "greenwave")
        assert result["pushed"] == 0

    def test_push_to_exporter_preserves_explicit_empty_child_job_name(self):
        """Explicit empty child_job_name is forwarded so server rejects 400."""
        response_data = {"pushed": 0, "errors": []}

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-1/push/greenwave" in str(request.url)
            assert "child_job_name" in request.url.params
            assert request.url.params.get("child_job_name") == ""
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter("job-1", "greenwave", child_job_name="")
        assert result["pushed"] == 0

    def test_push_to_exporter_greenwave_override_params(self):
        override_pv = "hco-bundle-registry-container-v4.23.0"
        override_tc = (
            "cnv-qe.product-build.fresh-install.tier-2."
            "test-pytest-cnv-423-network-gating"
        )
        response_data = {"pushed": 1, "waived": 1, "errors": []}

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/push/greenwave" in str(request.url)
            assert request.url.params.get("product_version") == override_pv
            assert request.url.params.get("testcase") == override_tc
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter(
            "job-123",
            "greenwave",
            subject_identifier="hco-bundle-registry-container-v4.23.0.rhel9-146",
            product_version=override_pv,
            testcase=override_tc,
        )
        assert result["pushed"] == 1

    @pytest.mark.parametrize(
        ("subject_identifier", "product_version", "testcase", "waiver_comment"),
        [("", "", "", ""), ("   ", "   ", "   ", "   ")],
    )
    def test_push_to_exporter_preserves_explicit_blank_override_params(
        self,
        subject_identifier: str,
        product_version: str,
        testcase: str,
        waiver_comment: str,
    ):
        """Explicit blank strings are sent as '' (422 for required ids; suppresses template for comment)."""
        response_data = {"pushed": 1, "errors": []}

        def handler(request):
            assert request.url.params.get("subject_identifier") == ""
            assert request.url.params.get("product_version") == ""
            assert request.url.params.get("testcase") == ""
            assert request.url.params.get("waiver_comment") == ""
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter(
            "job-123",
            "greenwave",
            subject_identifier=subject_identifier,
            product_version=product_version,
            testcase=testcase,
            waiver_comment=waiver_comment,
        )
        assert result["pushed"] == 1

    def test_push_to_exporter_trims_override_params(self):
        override_pv = "hco-bundle-registry-container-v4.23.0"
        override_tc = (
            "cnv-qe.product-build.fresh-install.tier-2."
            "test-pytest-cnv-423-network-gating"
        )
        response_data = {"pushed": 1, "errors": []}

        def handler(request):
            assert request.url.params.get("product_version") == override_pv
            assert request.url.params.get("testcase") == override_tc
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter(
            "job-123",
            "greenwave",
            subject_identifier="pkg-1.0-1.el10",
            product_version=f"  {override_pv}\t ",
            testcase=f"\n {override_tc}  ",
        )
        assert result["pushed"] == 1

    def test_push_to_exporter_multiple_testcases(self):
        """Passing a sequence of testcases sends repeated testcase= query params."""
        response_data = {"pushed": 2, "waived": 2, "errors": []}

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/push/greenwave" in str(request.url)
            assert request.url.params.get_list("testcase") == ["tc-a", "tc-b"]
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.push_to_exporter(
            "job-123",
            "greenwave",
            testcase=[" tc-a ", "tc-b"],
        )
        assert result["waived"] == 2

    def test_push_to_exporter_multiple_testcases_preserves_blank_entry(self):
        """Blank entry inside a testcase sequence is preserved so server fails 422."""
        response_data = {"pushed": 0, "errors": []}

        def handler(request):
            assert request.url.params.get_list("testcase") == ["tc-a", ""]
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        client.push_to_exporter("job-123", "greenwave", testcase=["tc-a", "   "])

    def test_push_to_exporter_empty_testcase_list_sends_blank_param(self):
        """Empty testcase sequence sends ?testcase= so server fails closed with 422."""
        response_data = {"pushed": 0, "errors": []}

        def handler(request):
            assert request.url.params.get_list("testcase") == [""]
            assert "testcase=" in str(request.url)
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        client.push_to_exporter("job-123", "greenwave", testcase=[])

    def test_list_exporters(self):
        response_data = [
            {
                "name": "reportportal",
                "display_name": "Report Portal",
                "enabled": True,
            }
        ]

        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/exporters"
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.list_exporters()
        assert len(result) == 1
        assert result[0]["name"] == "reportportal"
        assert result[0]["enabled"] is True


class TestRootCozClientRegister:
    def test_register(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/auth/register"
            body = json.loads(request.content)
            assert body["username"] == "testuser"
            return httpx.Response(
                200,
                json={
                    "username": "testuser",
                    "api_key": "rootcoz_test123",  # pragma: allowlist secret
                },
            )

        client = _make_client(handler)
        result = client.register(username="testuser")
        assert result["username"] == "testuser"
        assert result["api_key"] == "rootcoz_test123"  # pragma: allowlist secret

    def test_register_error(self):
        client = _make_client(
            lambda request: httpx.Response(
                400, json={"detail": "Username 'admin' is reserved"}
            )
        )
        with pytest.raises(RootCozError) as exc_info:
            client.register(username="admin")
        assert exc_info.value.status_code == 400


class TestRootCozClientAuth:
    def test_login(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/auth/login"
            body = json.loads(request.content)
            assert body["username"] == "admin"
            assert body["api_key"] == "test-key"  # pragma: allowlist secret
            return httpx.Response(
                200,
                json={"username": "admin", "role": "admin", "is_admin": True},
            )

        client = _make_client(handler)
        result = client.login("admin", "test-key")
        assert result["username"] == "admin"
        assert result["is_admin"] is True

    def test_sso_device_start(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/auth/sso/device/start"
            body = json.loads(request.content)
            assert body == {"provider": "google", "client_name": "laptop"}
            return httpx.Response(
                200,
                json={
                    "device_code": "dc",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://rootcoz.example/login/device",
                    "expires_in": 600,
                    "interval": 5,
                },
            )

        client = _make_client(handler)
        result = client.sso_device_start(provider="google", client_name="laptop")
        assert result["user_code"] == "ABCD-EFGH"

    def test_sso_device_start_sends_only_what_was_given(self):
        def handler(request):
            assert json.loads(request.content) == {}
            return httpx.Response(200, json={"device_code": "dc", "user_code": "U"})

        client = _make_client(handler)
        client.sso_device_start()

    def test_sso_device_poll(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/auth/sso/device/poll"
            assert json.loads(request.content) == {"device_code": "dc"}
            return httpx.Response(200, json={"status": "approved", "token": "t"})

        client = _make_client(handler)
        assert client.sso_device_poll("dc")["status"] == "approved"

    def test_sso_device_approve_info(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/auth/sso/device/approve/lookup"
            assert json.loads(request.content) == {"user_code": "ABCD-EFGH"}
            return httpx.Response(200, json={"client_name": "laptop"})

        client = _make_client(handler)
        assert client.sso_device_approve_info("ABCD-EFGH")["client_name"] == "laptop"

    def test_sso_device_approve(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/auth/sso/device/approve"
            assert json.loads(request.content) == {"user_code": "ABCD-EFGH"}
            return httpx.Response(200, json={"ok": True, "provider": "google"})

        client = _make_client(handler)
        assert client.sso_device_approve("ABCD-EFGH")["ok"] is True

    def test_user_identities(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/user/identities"
            return httpx.Response(200, json={"identities": [], "unlinkable": False})

        client = _make_client(handler)
        assert client.user_identities()["unlinkable"] is False

    def test_delete_user_identity(self):
        def handler(request):
            assert request.method == "DELETE"
            assert request.url.path == "/api/user/identities/github"
            return httpx.Response(200, json={"ok": True, "provider": "github"})

        client = _make_client(handler)
        assert client.delete_user_identity("github")["ok"] is True

    def test_admin_user_identities(self):
        def handler(request):
            assert request.url.path == "/api/admin/users/alice/identities"
            return httpx.Response(200, json={"identities": []})

        client = _make_client(handler)
        assert client.admin_user_identities("alice") == {"identities": []}

    def test_admin_delete_user_identity(self):
        def handler(request):
            assert request.method == "DELETE"
            assert request.url.path == "/api/admin/users/alice/identities/google"
            return httpx.Response(200, json={"ok": True})

        client = _make_client(handler)
        assert client.admin_delete_user_identity("alice", "google")["ok"] is True

    @pytest.mark.parametrize(
        "provider,username",
        [
            ("google?x", "alice"),
            ("google#frag", "bob"),
            ("go/ogle", "carol"),
            ("github", "al?ice"),
            ("github", "al#ice"),
            ("github", "al/ice"),
        ],
    )
    def test_identity_path_segments_are_percent_encoded(
        self, provider: str, username: str
    ):
        """URL-special characters in provider/username must be percent-encoded."""
        from urllib.parse import quote

        raw_paths: list[bytes] = []

        def handler(request):
            raw_paths.append(request.url.raw_path)
            return httpx.Response(200, json={"ok": True, "identities": []})

        client = _make_client(handler)

        client.delete_user_identity(provider)
        assert (
            raw_paths[-1] == f"/api/user/identities/{quote(provider, safe='')}".encode()
        )

        client.admin_user_identities(username)
        assert (
            raw_paths[-1]
            == f"/api/admin/users/{quote(username, safe='')}/identities".encode()
        )

        client.admin_delete_user_identity(username, provider)
        expected = (
            f"/api/admin/users/{quote(username, safe='')}"
            f"/identities/{quote(provider, safe='')}"
        ).encode()
        assert raw_paths[-1] == expected

    def test_sso_providers(self):
        def handler(request):
            assert request.url.path == "/api/auth/sso/providers"
            return httpx.Response(200, json={"providers": []})

        client = _make_client(handler)
        assert client.sso_providers() == {"providers": []}

    def test_logout(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/auth/logout"
            return httpx.Response(200, json={"status": "logged_out"})

        client = _make_client(handler)
        result = client.logout()
        assert result["status"] == "logged_out"

    def test_auth_me(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/auth/me"
            return httpx.Response(
                200,
                json={"username": "admin", "role": "admin", "is_admin": True},
            )

        client = _make_client(handler)
        result = client.auth_me()
        assert result["username"] == "admin"

    def test_login_wrong_key(self):
        client = _make_client(
            lambda request: httpx.Response(401, json={"detail": "Invalid credentials"})
        )
        with pytest.raises(RootCozError) as exc_info:
            client.login("admin", "wrong-key")
        assert exc_info.value.status_code == 401


class TestRootCozClientAiCredentials:
    def test_list_and_mutations(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={"providers": [{"provider": "acpx/a", "configured": False}]},
                )
            return httpx.Response(200, json={"status": "ok"})

        client = _make_client(handler)
        assert client.list_ai_credentials() == {
            "providers": [{"provider": "acpx/a", "configured": False}]
        }
        client.set_ai_credential("acpx/a", "secret-key", "model-1")
        client.delete_ai_credential("acpx/a")
        assert [r.method for r in requests] == ["GET", "PUT", "DELETE"]
        assert requests[0].url.path == "/api/user/ai-credentials"
        assert all(
            r.url.raw_path == b"/api/user/ai-credentials/acpx%2Fa" for r in requests[1:]
        )
        assert json.loads(requests[1].content) == {
            "api_key": "secret-key",  # pragma: allowlist secret
            "model": "model-1",
        }
        assert b"secret-key" not in requests[2].content


class TestRootCozClientAdminUsers:
    def test_admin_list_users(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/users"
            return httpx.Response(
                200,
                json={"users": [{"username": "admin", "role": "admin"}]},
            )

        client = _make_client(handler)
        result = client.admin_list_users()
        assert "users" in result
        assert result["users"][0]["username"] == "admin"

    def test_admin_list_users_drops_absent_paging(self):
        def handler(request):
            assert dict(request.url.params) == {}
            return httpx.Response(200, json={"users": []})

        assert _make_client(handler).admin_list_users()["users"] == []

    def test_admin_list_users_forwards_paging_and_query(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/users"
            assert request.url.params.get("limit") == "2"
            assert request.url.params.get("offset") == "2"
            assert request.url.params.get("q") == "ali"
            return httpx.Response(
                200,
                json={"users": [], "total": 3, "limit": 2, "offset": 2},
            )

        result = _make_client(handler).admin_list_users(limit=2, offset=2, q="ali")

        assert result["total"] == 3

    def test_admin_list_audit_forwards_filters(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/audit"
            assert request.url.params.get("actor") == "alice"
            assert request.url.params.get("outcome") == "denied"
            assert request.url.params.get("target_type") == "job"
            assert request.url.params.get("target_id") == "job-1"
            assert request.url.params.get("q") == "cleanup"
            assert request.url.params.get("since") == "2026-01-01T00:00:00Z"
            assert request.url.params.get("until") == "2026-02-01T00:00:00Z"
            assert request.url.params.get("limit") == "5"
            assert request.url.params.get("offset") == "10"
            return httpx.Response(
                200,
                json={"events": [{"action": "auth.login"}], "total": 1},
            )

        client = _make_client(handler)
        result = client.admin_list_audit(
            actor="alice",
            target_type="job",
            target_id="job-1",
            outcome="denied",
            q="cleanup",
            since="2026-01-01T00:00:00Z",
            until="2026-02-01T00:00:00Z",
            limit=5,
            offset=10,
        )
        assert result["total"] == 1

    def test_admin_list_audit_forwards_event_id(self):
        def handler(request):
            assert request.url.params.get("id") == "42"
            return httpx.Response(200, json={"events": [], "total": 0})

        client = _make_client(handler)
        client.admin_list_audit(event_id=42)

    def test_admin_list_audit_omits_a_missing_event_id(self):
        def handler(request):
            assert "id" not in request.url.params
            return httpx.Response(200, json={"events": [], "total": 0})

        client = _make_client(handler)
        client.admin_list_audit(actor="alice")

    def test_admin_list_audit_repeats_each_action(self):
        def handler(request):
            assert request.url.params.get_list("action") == ["auth.login", "job.delete"]
            assert "actor" not in request.url.params
            return httpx.Response(200, json={"events": [], "total": 0})

        client = _make_client(handler)
        result = client.admin_list_audit(action=["auth.login", "job.delete"])
        assert result["total"] == 0

    def test_admin_audit_actions(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/audit/actions"
            return httpx.Response(
                200,
                json={
                    "actions": [
                        {"action": "auth.login", "label": "Auth Login", "count": 2}
                    ]
                },
            )

        client = _make_client(handler)
        result = client.admin_audit_actions()
        assert result["actions"][0]["label"] == "Auth Login"

    def test_admin_verify_audit(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/audit/verify"
            assert request.url.params.get("limit") == "5"
            return httpx.Response(
                200,
                json={"checked": 5, "legacy": 0, "ok": True, "first_broken_id": None},
            )

        client = _make_client(handler)
        result = client.admin_verify_audit(limit=5)
        assert result["ok"] is True
        assert result["checked"] == 5

    def test_admin_verify_audit_omits_an_absent_limit(self):
        def handler(request):
            assert "limit" not in request.url.params
            return httpx.Response(
                200,
                json={"checked": 1, "legacy": 0, "ok": True, "first_broken_id": None},
            )

        assert _make_client(handler).admin_verify_audit()["ok"] is True

    def test_admin_export_audit_streams_to_a_file(self, tmp_path):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/audit/export"
            assert request.url.params.get("format") == "csv"
            assert request.url.params.get("actor") == "alice"
            assert request.url.params.get_list("action") == ["auth.login"]
            assert "limit" not in request.url.params
            return httpx.Response(200, content=b"id,action\n1,auth.login\n")

        target = tmp_path / "audit.csv"
        written = _make_client(handler).admin_export_audit(
            fmt="csv", output=str(target), actor="alice", action=["auth.login"]
        )
        assert written == len(target.read_bytes())
        assert target.read_text() == "id,action\n1,auth.login\n"

    def test_admin_export_audit_rejects_a_bad_status(self, tmp_path):
        client = _make_client(
            lambda request: httpx.Response(
                403, json={"detail": "Admin access required"}
            )
        )
        with pytest.raises(RootCozError) as exc_info:
            client.admin_export_audit(output=str(tmp_path / "audit.json"))
        assert exc_info.value.status_code == 403

    def test_admin_export_audit_writes_no_partial_file_on_a_stream_error(
        self, tmp_path
    ):
        """A dropped connection must not leave an evidence file that looks valid."""

        def handler(request):
            def chunks():
                yield b"id,action\n"
                raise httpx.ReadError("connection dropped")

            return httpx.Response(200, content=chunks())

        target = tmp_path / "audit.csv"
        with pytest.raises(RootCozError):
            _make_client(handler).admin_export_audit(output=str(target))
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    def test_admin_export_audit_replaces_the_target_only_when_complete(self, tmp_path):
        def handler(request):
            return httpx.Response(200, content=b"id,action\n1,auth.login\n")

        target = tmp_path / "audit.csv"
        target.write_text("stale")
        written = _make_client(handler).admin_export_audit(output=str(target))
        assert written == len(target.read_bytes())
        assert target.read_text() == "id,action\n1,auth.login\n"
        assert list(tmp_path.iterdir()) == [target]

    def test_admin_component_versions(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/component-versions"
            return httpx.Response(200, json={"components": {"pi": "1.0.0"}})

        client = _make_client(handler)
        result = client.admin_component_versions()
        assert result["components"]["pi"] == "1.0.0"

    def test_server_status(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/server-status"
            return httpx.Response(
                200,
                json={
                    "disk": {"available": True, "used_ratio": 0.5},
                    "warnings": [],
                },
            )

        result = _make_client(handler).server_status()
        assert result["disk"]["used_ratio"] == 0.5

    def test_admin_create_user(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/admin/users/create"
            body = json.loads(request.content)
            assert body["username"] == "newadmin"
            assert body["role"] == "admin"
            assert body["can_view_reports"] is False
            assert body["can_use_server_providers"] is False
            return httpx.Response(
                200,
                json={
                    "username": "newadmin",
                    "api_key": "not-a-real-key",  # pragma: allowlist secret
                    "role": "admin",
                    "can_view_reports": True,  # effective (admin), stored flag was False
                },
            )

        client = _make_client(handler)
        result = client.admin_create_user("newadmin", role="admin")
        assert result["username"] == "newadmin"
        assert "api_key" in result
        assert result["can_view_reports"] is True

    def test_admin_create_user_with_reports(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["can_view_reports"] is True
            return httpx.Response(
                200,
                json={
                    "username": "ruser",
                    "role": "reviewer",
                    "can_view_reports": True,
                    "api_key": "k",  # pragma: allowlist secret
                },
            )

        client = _make_client(handler)
        result = client.admin_create_user(
            "ruser", role="reviewer", can_view_reports=True
        )
        assert result["can_view_reports"] is True

    def test_admin_set_can_view_reports(self):
        def handler(request):
            assert request.method == "PUT"
            assert request.url.path == "/api/admin/users/alice/can-view-reports"
            body = json.loads(request.content)
            assert body == {"can_view_reports": True}
            return httpx.Response(
                200, json={"username": "alice", "can_view_reports": True}
            )

        client = _make_client(handler)
        result = client.admin_set_can_view_reports("alice", True)
        assert result["can_view_reports"] is True

    def test_admin_set_server_provider_grant_and_approve(self):
        def handler(request):
            body = json.loads(request.content)
            assert body == {"can_use_server_providers": True}
            assert request.url.path in (
                "/api/admin/users/alice/can-use-server-providers",
                "/api/admin/users/alice/approve",
            )
            assert request.method == (
                "PUT"
                if request.url.path.endswith("can-use-server-providers")
                else "POST"
            )
            return httpx.Response(200, json={"can_use_server_providers": True})

        client = _make_client(handler)
        assert client.admin_set_can_use_server_providers("alice", True)[
            "can_use_server_providers"
        ]
        assert client.approve_user("alice", True)["can_use_server_providers"]

    def test_approve_without_choice_does_not_revoke_existing_grant(self):
        def handler(request):
            assert request.url.path == "/api/admin/users/alice/approve"
            assert not request.content
            return httpx.Response(200, json={"can_use_server_providers": True})

        assert _make_client(handler).approve_user("alice")["can_use_server_providers"]

    def test_admin_create_user_reviewer(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["role"] == "reviewer"
            return httpx.Response(
                200,
                json={"username": "newuser", "role": "reviewer"},
            )

        client = _make_client(handler)
        result = client.admin_create_user("newuser", role="reviewer")
        assert result["role"] == "reviewer"

    def test_admin_free_models_list_and_set(self):
        state = {"seen_put": None}

        def handler(request):
            if request.method == "GET":
                assert request.url.path == "/api/admin/free-models"
                return httpx.Response(
                    200,
                    json={"models": [{"provider": "EnMaaS", "model": "glm-5-3"}]},
                )
            state["seen_put"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={"models": [{"provider": "EnMaaS", "model": "glm-5-3"}]},
            )

        client = _make_client(handler)
        assert client.admin_list_free_models()["models"][0]["provider"] == "EnMaaS"
        client.admin_set_free_models([{"provider": "EnMaaS", "model": "glm-5-3"}])
        assert state["seen_put"] == {
            "models": [{"provider": "EnMaaS", "model": "glm-5-3"}]
        }

    def test_admin_server_providers_crud(self):
        CLI_TEST_KEY = "test-key-not-real"  # pragma: allowlist secret
        state = {"seen": {}}

        def handler(request):
            path = request.url.path
            state["seen"][request.method] = (path, json.loads(request.content or "{}"))
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "providers": [
                            {
                                "provider": "google",
                                "has_key": True,
                                "verified": True,
                                "verified_at": "",
                                "supports_key": True,
                                "models": [],
                            }
                        ]
                    },
                )
            if request.method == "DELETE":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "warnings": {"selected_models": [], "free_models": []},
                    },
                )
            if path.endswith("/refresh-models"):
                return httpx.Response(
                    200, json={"ok": True, "status": "supported", "model_count": 2}
                )
            return httpx.Response(200, json={"outcome": "accepted", "ok": True})

        client = _make_client(handler)
        listing = client.admin_list_server_providers()
        assert listing["providers"][0]["provider"] == "google"
        client.admin_add_server_provider("google", CLI_TEST_KEY, "gemini-2.5-pro")
        assert state["seen"]["POST"] == (
            "/api/admin/server-providers",
            {
                "provider": "google",
                "api_key": CLI_TEST_KEY,
                "verification_model": "gemini-2.5-pro",
            },
        )
        client.admin_rotate_server_provider_key(
            "google", CLI_TEST_KEY, "gemini-2.5-pro"
        )
        assert (
            state["seen"]["POST"][0] == "/api/admin/server-providers/google/rotate-key"
        )
        refreshed = client.admin_refresh_server_provider_models("google")
        assert refreshed == {"ok": True, "status": "supported", "model_count": 2}
        assert (
            state["seen"]["POST"][0]
            == "/api/admin/server-providers/google/refresh-models"
        )
        client.admin_set_server_provider_models(
            "google", [{"id": "gemini-2.5-pro", "included": True, "free": False}]
        )
        assert state["seen"]["PUT"] == (
            "/api/admin/server-providers/google/models",
            {"models": [{"id": "gemini-2.5-pro", "included": True, "free": False}]},
        )
        removed = client.admin_delete_server_provider("google")
        assert removed["ok"] is True
        assert state["seen"]["DELETE"][0] == "/api/admin/server-providers/google"

    def test_admin_store_deployment_server_provider_key(self):
        """No key in the body: the server promotes its own credential (#378)."""
        state = {}

        def handler(request):
            state["path"] = request.url.path
            state["body"] = json.loads(request.content or "{}")
            return httpx.Response(
                200,
                json={"outcome": "accepted", "ok": True, "model_count": 3},
            )

        client = _make_client(handler)
        result = client.admin_store_deployment_server_provider_key("EnMaaS", "glm-5-3")
        assert result["model_count"] == 3
        assert (
            state["path"] == "/api/admin/server-providers/EnMaaS/store-deployment-key"
        )
        assert state["body"] == {"verification_model": "glm-5-3"}

    def test_admin_delete_user(self):
        def handler(request):
            assert request.method == "DELETE"
            assert "/api/admin/users/oldadmin" in str(request.url)
            return httpx.Response(200, json={"deleted": "oldadmin"})

        client = _make_client(handler)
        result = client.admin_delete_user("oldadmin")
        assert result["deleted"] == "oldadmin"

    def test_admin_rotate_key(self):
        def handler(request):
            assert request.method == "POST"
            assert "/api/admin/users/myuser/rotate-key" in str(request.url)
            return httpx.Response(
                200,
                json={
                    "username": "myuser",
                    "new_api_key": "not-a-real-key",  # pragma: allowlist secret
                },
            )

        client = _make_client(handler)
        result = client.admin_rotate_key("myuser")
        assert result["username"] == "myuser"
        assert result["new_api_key"] == "not-a-real-key"  # pragma: allowlist secret

    def test_admin_change_role(self):
        def handler(request):
            assert request.url.path == "/api/admin/users/myuser/role"
            assert request.method == "PUT"
            body = json.loads(request.content)
            assert body["role"] == "admin"
            return httpx.Response(
                200,
                json={
                    "username": "myuser",
                    "role": "admin",
                    "api_key": "not-a-real-key",  # pragma: allowlist secret
                },
            )

        client = _make_client(handler, api_key="test-key")
        result = client.admin_change_role("myuser", "admin")
        assert result["role"] == "admin"
        assert result["api_key"] == "not-a-real-key"  # pragma: allowlist secret

    def test_admin_create_user_forbidden(self):
        client = _make_client(
            lambda request: httpx.Response(
                403, json={"detail": "Admin access required"}
            )
        )
        with pytest.raises(RootCozError) as exc_info:
            client.admin_create_user("newadmin", role="admin")
        assert exc_info.value.status_code == 403


class TestAdminSettings:
    def test_admin_list_settings(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/settings"
            return httpx.Response(
                200,
                json=[
                    {
                        "env_var": "JENKINS_URL",
                        "value": "http://jenkins",
                        "source": "env",
                        "category": "jenkins",
                    }
                ],
            )

        client = _make_client(handler)
        result = client.admin_list_settings()
        assert len(result) == 1
        assert result[0]["env_var"] == "JENKINS_URL"

    def test_admin_results_retention_preview(self):
        seen: list[dict[str, str]] = []

        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/results-retention"
            seen.append(dict(request.url.params))
            return httpx.Response(
                200,
                json={"enabled": True, "jobs": 1, "rows": {"results": 1}},
            )

        client = _make_client(handler)
        result = client.admin_results_retention_preview()
        assert result["jobs"] == 1
        # Nothing given, nothing sent: the server's stored settings decide.
        assert seen == [{}]

        client.admin_results_retention_preview(retention_days=30)
        assert seen[-1] == {"retention_days": "30"}

        client.admin_results_retention_preview(retention_days=0, max_rows=2)
        assert seen[-1] == {"retention_days": "0", "max_rows": "2"}

    def test_admin_set_setting(self):
        def handler(request):
            assert request.method == "PUT"
            assert request.url.path == "/api/admin/settings"
            body = json.loads(request.content)
            assert body == {"settings": {"jenkins_url": "http://new"}}
            return httpx.Response(200, json={"updated": {"jenkins_url": "http://new"}})

        client = _make_client(handler)
        result = client.admin_set_setting("jenkins_url", "http://new")
        assert result["updated"]["jenkins_url"] == "http://new"

    def test_admin_reset_setting(self):
        def handler(request):
            assert request.method == "DELETE"
            assert "/api/admin/settings/jenkins_url" in str(request.url)
            return httpx.Response(200, json={"reset": "jenkins_url"})

        client = _make_client(handler)
        result = client.admin_reset_setting("jenkins_url")
        assert result["reset"] == "jenkins_url"

    def test_admin_persist_setting(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/admin/settings/jenkins_url/persist"
            return httpx.Response(200, json={"key": "jenkins_url", "source": "db"})

        client = _make_client(handler)
        result = client.admin_persist_setting("jenkins_url")
        assert result == {"key": "jenkins_url", "source": "db"}

    def test_admin_export_settings(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/settings/export"
            assert "include_sensitive=true" in str(request.url)
            return httpx.Response(
                200,
                json={
                    "version": 1,
                    "exported_at": "2025-01-01T00:00:00+00:00",
                    "settings": {"jenkins_url": "http://jenkins"},
                },
            )

        client = _make_client(handler)
        result = client.admin_export_settings(include_sensitive=True)
        assert result["settings"] == {"jenkins_url": "http://jenkins"}

    def test_admin_export_settings_default_excludes_sensitive(self):
        def handler(request):
            assert "include_sensitive" not in str(request.url)
            return httpx.Response(200, json={"version": 1, "settings": {}})

        client = _make_client(handler)
        client.admin_export_settings()

    def test_admin_import_settings(self):
        document = {"version": 1, "settings": {"jenkins_url": "http://new"}}

        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/admin/settings/import"
            body = json.loads(request.content)
            assert body == {**document, "dry_run": True}
            return httpx.Response(
                200,
                json={
                    "applied": {"jenkins_url": {"from": None, "to": "http://new"}},
                    "unchanged": [],
                    "restart_required": [],
                    "dry_run": True,
                },
            )

        client = _make_client(handler)
        result = client.admin_import_settings(document, dry_run=True)
        assert result["dry_run"] is True

    @pytest.mark.parametrize("document", [[], None, "not an object"])
    def test_admin_import_settings_rejects_non_object(self, document):
        """Non-object documents fail before the mapping expansion — a
        controlled client error, never a TypeError."""
        client = _make_client(lambda request: None)
        with pytest.raises(RootCozError, match="import document must be a JSON object"):
            client.admin_import_settings(document)

    def test_test_integration(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/admin/settings/test/jenkins"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "message": "Jenkins reachable and credentials valid",
                    "details": {"authenticated_user": "testuser"},
                },
            )

        client = _make_client(handler)
        result = client.test_integration("jenkins")
        assert result["ok"] is True
        assert result["details"]["authenticated_user"] == "testuser"


class TestTokenUsage:
    def test_get_token_usage_no_params(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/token-usage"
            return httpx.Response(
                200,
                json={"total_calls": 5, "total_cost_usd": 0.12, "breakdown": []},
            )

        client = _make_client(handler)
        result = client.get_token_usage()
        assert result["total_calls"] == 5

    def test_get_token_usage_with_filters(self):
        def handler(request):
            assert request.url.params["start_date"] == "2026-01-01"
            assert request.url.params["ai_provider"] == "claude"
            assert request.url.params["group_by"] == "model"
            assert request.url.params["credential_source"] == "server"
            assert request.url.params["username"] == "alice"
            assert request.url.params["search"] == "opus"
            assert request.url.params["limit"] == "5"
            # Params not provided should be stripped (None-filtering)
            assert "end_date" not in request.url.params
            return httpx.Response(
                200,
                json={"total_calls": 3, "breakdown": [{"group_key": "claude-sonnet"}]},
            )

        client = _make_client(handler)
        result = client.get_token_usage(
            start_date="2026-01-01",
            ai_provider="claude",
            group_by="model",
            credential_source="server",
            username="alice",
            search="opus",
            limit=5,
        )
        assert result["total_calls"] == 3
        assert len(result["breakdown"]) == 1

    def test_get_token_usage_summary(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/admin/token-usage/summary"
            assert request.url.params.get("credential_source") == "server"
            return httpx.Response(
                200,
                json={"today": {"calls": 10}, "this_week": {"calls": 50}},
            )

        client = _make_client(handler)
        result = client.get_token_usage_summary(credential_source="server")
        assert result["today"]["calls"] == 10

    def test_get_token_usage_for_job(self):
        def handler(request):
            assert request.method == "GET"
            assert "/api/admin/token-usage/job-123" in str(request.url)
            assert request.url.params.get("credential_source") == "user"
            assert request.url.params.get("username") == "alice"
            return httpx.Response(
                200,
                json={
                    "job_id": "job-123",
                    "records": [{"call_type": "analysis", "input_tokens": 100}],
                },
            )

        client = _make_client(handler)
        result = client.get_token_usage_for_job(
            "job-123", credential_source="user", username="alice"
        )
        assert result["job_id"] == "job-123"
        assert len(result["records"]) == 1

    def test_get_user_token_usage(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/user/token-usage"
            assert request.url.params["search"] == "sonnet"
            assert request.url.params["group_by"] == "model"
            return httpx.Response(
                200,
                json={
                    "total_calls": 2,
                    "breakdown": [{"group_key": "claude / sonnet"}],
                },
            )

        client = _make_client(handler)
        result = client.get_user_token_usage(search="sonnet", group_by="model")
        assert result["total_calls"] == 2

    def test_get_user_token_usage_for_job(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/user/token-usage/job-456"
            return httpx.Response(
                200,
                json={"job_id": "job-456", "records": [{"call_type": "chat"}]},
            )

        client = _make_client(handler)
        result = client.get_user_token_usage_for_job("job-456")
        assert result["job_id"] == "job-456"

    def test_get_token_usage_forbidden(self):
        client = _make_client(
            lambda request: httpx.Response(
                403, json={"detail": "Admin access required"}
            )
        )
        with pytest.raises(RootCozError) as exc_info:
            client.get_token_usage()
        assert exc_info.value.status_code == 403


class TestAnalyzeCommentIntent:
    def test_analyze_comment_intent(self):
        expected = {"suggests_reviewed": True, "reason": "Bug filed"}

        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/analyze-comment-intent"
            return httpx.Response(200, json=expected)

        client = _make_client(handler)
        result = client.analyze_comment_intent(comment="Filed JIRA-123")
        assert result == expected

    def test_analyze_comment_intent_with_ai_config(self):
        def check_payload(request):
            assert request.method == "POST"
            assert request.url.path == "/api/analyze-comment-intent"
            body = json.loads(request.content)
            assert body["comment"] == "Filed JIRA-123"
            assert body["ai_provider"] == "claude"
            assert body["ai_model"] == "claude-sonnet-4-20250514"
            return httpx.Response(
                200, json={"suggests_reviewed": True, "reason": "Bug filed"}
            )

        client = _make_client(check_payload)
        result = client.analyze_comment_intent(
            comment="Filed JIRA-123",
            ai_provider="claude",
            ai_model="claude-sonnet-4-20250514",
        )
        assert result["suggests_reviewed"] is True

    def test_analyze_comment_intent_without_ai_config(self):
        def check_payload(request):
            assert request.method == "POST"
            assert request.url.path == "/api/analyze-comment-intent"
            body = json.loads(request.content)
            assert "ai_provider" not in body
            assert "ai_model" not in body
            return httpx.Response(200, json={"suggests_reviewed": False, "reason": ""})

        client = _make_client(check_payload)
        client.analyze_comment_intent(comment="test")

    def test_analyze_comment_intent_with_job_id(self):
        def check_payload(request):
            assert request.method == "POST"
            assert request.url.path == "/api/analyze-comment-intent"
            body = json.loads(request.content)
            assert body["comment"] == "Fixed in PR #42"
            assert body["job_id"] == "job-abc-123"
            return httpx.Response(
                200, json={"suggests_reviewed": True, "reason": "PR reference"}
            )

        client = _make_client(check_payload)
        result = client.analyze_comment_intent(
            comment="Fixed in PR #42", job_id="job-abc-123"
        )
        assert result["suggests_reviewed"] is True

    def test_analyze_comment_intent_failure(self):
        client = _make_client(
            lambda request: httpx.Response(500, json={"detail": "Internal error"})
        )
        with pytest.raises(RootCozError) as exc_info:
            client.analyze_comment_intent(comment="test")
        assert exc_info.value.status_code == 500


class TestRootCozClientAiModels:
    def test_list_ai_models_empty_string_provider_omits_query_param(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/ai-models"
            assert request.url.params.get("provider") is None
            return httpx.Response(200, json={"providers": {}})

        client = _make_client(handler)
        result = client.list_ai_models(provider="")
        assert result == {"providers": {}}

    def test_list_ai_models_no_provider(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/ai-models"
            # No provider param
            assert request.url.params.get("provider") is None
            return httpx.Response(
                200,
                json={
                    "providers": {
                        "claude": [
                            {"id": "claude-sonnet-4", "name": "Claude Sonnet 4"}
                        ],
                        "cursor": [],
                    }
                },
            )

        client = _make_client(handler)
        result = client.list_ai_models()
        assert "providers" in result
        assert len(result["providers"]["claude"]) == 1

    def test_list_ai_models_with_provider(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/ai-models"
            assert request.url.params["provider"] == "claude"
            return httpx.Response(
                200,
                json={
                    "provider": "claude",
                    "models": [{"id": "claude-sonnet-4", "name": "Claude Sonnet 4"}],
                },
            )

        client = _make_client(handler)
        result = client.list_ai_models(provider="claude")
        assert result["provider"] == "claude"
        assert len(result["models"]) == 1

    def test_list_ai_models_empty(self):
        def handler(request):
            return httpx.Response(200, json={"provider": "cursor", "models": []})

        client = _make_client(handler)
        result = client.list_ai_models(provider="cursor")
        assert result["models"] == []


class TestRootCozClientRefreshAiModels:
    def test_refresh_ai_models(self):
        """Test refresh_ai_models sends POST to /api/admin/ai-models/refresh."""
        models = [
            {"id": "claude-sonnet-4", "name": "Claude Sonnet 4"},
            {"id": "gemini-2.5-pro", "name": "Gemini 2.5 Pro"},
        ]

        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/admin/ai-models/refresh"
            return httpx.Response(200, json={"models": models, "count": 2})

        client = _make_client(handler)
        result = client.refresh_ai_models()
        assert result["count"] == 2
        assert len(result["models"]) == 2

    def test_refresh_ai_models_error(self):
        """Test refresh_ai_models raises on server error."""

        def handler(request):
            return httpx.Response(
                502, json={"detail": "Failed to refresh AI models from sidecar"}
            )

        client = _make_client(handler)
        with pytest.raises(RootCozError) as exc_info:
            client.refresh_ai_models()
        assert exc_info.value.status_code == 502


class TestRootCozClientAbort:
    def test_abort_job(self):
        """Test abort_job sends POST to /results/{job_id}/abort."""

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/abort" in str(request.url)
            return httpx.Response(200, json={"status": "aborted", "job_id": "job-123"})

        client = _make_client(handler)
        result = client.abort_job(job_id="job-123")
        assert result["status"] == "aborted"

    def test_abort_job_already_completed(self):
        """Test abort_job for already completed job."""

        def handler(request):
            assert request.method == "POST"
            assert "/results/job-123/abort" in str(request.url)
            return httpx.Response(
                200,
                json={"status": "completed", "message": "Job already completed"},
            )

        client = _make_client(handler)
        result = client.abort_job(job_id="job-123")
        assert result["status"] == "completed"

    def test_abort_job_not_found(self):
        """Test abort_job for non-existent job."""
        client = _make_client(
            lambda request: httpx.Response(404, json={"detail": "Job not found"})
        )
        with pytest.raises(RootCozError) as exc_info:
            client.abort_job(job_id="job-123")
        assert exc_info.value.status_code == 404

    def test_abort_job_forbidden(self):
        """Test abort_job returns error for non-owner non-admin."""
        client = _make_client(
            lambda request: httpx.Response(
                403,
                json={"detail": "Only the submitter or an admin can abort this job"},
            )
        )
        with pytest.raises(RootCozError) as exc_info:
            client.abort_job(job_id="job-123")
        assert exc_info.value.status_code == 403


class TestRootCozClientApiKeyHeader:
    def test_api_key_sent_as_bearer_header(self):
        def check_header(request):
            auth = request.headers.get("authorization", "")
            assert auth == "Bearer test-api-key"
            return httpx.Response(
                200,
                json={"username": "admin", "role": "admin", "is_admin": True},
            )

        client = _make_client(check_header, api_key="test-api-key")
        client.auth_me()

    def test_no_api_key_no_auth_header(self):
        def check_no_auth(request):
            auth = request.headers.get("authorization", "")
            assert auth == ""
            return httpx.Response(200, json={"status": "ok"})

        client = _make_client(check_no_auth)
        client.health()


class TestRootCozClientChat:
    def test_init_chat(self):
        """A 202 is the success answer: preparation is a background task."""
        response_data = {
            "ready": False,
            "preparing": {"phase": "preparing", "detail": ""},
        }

        def handler(request):
            assert request.method == "POST"
            assert "/api/chat/test-job-id/init" in str(request.url)
            return httpx.Response(202, json=response_data)

        client = _make_client(handler)
        result = client.init_chat("test-job-id", "openai", "m")
        assert result["ready"] is False
        assert result["preparing"] == {"phase": "preparing", "detail": ""}

    def test_get_chat_history(self):
        sample = {
            "messages": [
                {"role": "user", "content": "Why did this test fail?"},
                {"role": "assistant", "content": "The test failed due to a timeout."},
            ],
            "total": 2,
        }

        def handler(request):
            assert request.method == "GET"
            assert "/api/chat/job-1" in str(request.url)
            assert request.url.params["limit"] == "200"
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_chat_history("job-1")
        assert result["total"] == 2
        assert len(result["messages"]) == 2
        assert result["messages"][0]["role"] == "user"

    def test_get_chat_history_custom_limit(self):
        def handler(request):
            assert request.url.params["limit"] == "10"
            return httpx.Response(200, json={"messages": [], "total": 0})

        client = _make_client(handler)
        result = client.get_chat_history("job-1", limit=10)
        assert result["total"] == 0

    def test_get_chat_history_with_offset(self):
        def handler(request):
            assert request.url.params["limit"] == "100"
            assert request.url.params["offset"] == "50"
            return httpx.Response(200, json={"messages": [], "total": 0})

        client = _make_client(handler)
        result = client.get_chat_history("job-1", limit=100, offset=50)
        assert result == {"messages": [], "total": 0}

    def test_send_chat_message(self):
        response_data = {
            "user_message": {
                "role": "user",
                "content": "Why did this test fail?",
                "status": "completed",
            },
        }

        def handler(request):
            assert request.method == "POST"
            assert "/api/chat/job-1" in str(request.url)
            body = json.loads(request.content)
            assert body["message"] == "Why did this test fail?"
            assert "ai_provider" not in body
            assert "ai_model" not in body
            return httpx.Response(202, json=response_data)

        client = _make_client(handler)
        result = client.send_chat_message("job-1", "Why did this test fail?")
        assert result["user_message"]["role"] == "user"
        assert result["user_message"]["status"] == "completed"

    def test_send_chat_message_with_ai_config(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["message"] == "Explain the error"
            assert body["ai_provider"] == "claude"
            assert body["ai_model"] == "opus-4"
            return httpx.Response(
                202,
                json={
                    "user_message": {
                        "role": "user",
                        "content": "Explain the error",
                        "status": "completed",
                    },
                },
            )

        client = _make_client(handler)
        result = client.send_chat_message(
            "job-1", "Explain the error", ai_provider="claude", ai_model="opus-4"
        )
        assert result["user_message"]["status"] == "completed"

    def test_clear_chat(self):
        calls = []

        def handler(request):
            calls.append(request.method)
            assert "/api/chat/job-1" in str(request.url)
            if request.method == "GET":
                return httpx.Response(
                    200, json={"active_session_version": "opaque-job"}
                )
            assert request.headers["If-Match"] == "opaque-job"
            return httpx.Response(200, json={"deleted": 1})

        client = _make_client(handler)
        assert client.clear_chat("job-1")["deleted"] == 1
        assert calls == ["GET", "DELETE"]

    def test_get_chat_history_not_found(self):
        client = _make_client(
            lambda request: httpx.Response(404, json={"detail": "Job not found"})
        )
        with pytest.raises(RootCozError) as exc_info:
            client.get_chat_history("nonexistent")
        assert exc_info.value.status_code == 404


class TestRootCozClientAdminChat:
    """Tests for admin chat client methods."""

    def test_init_chat_explicit_selection(self):
        with patch.object(
            RootCozClient, "_request", return_value={"ready": True}
        ) as request:
            client = RootCozClient(server_url="http://localhost:8000")
            client.init_chat("job", "openai", "m")
            request.assert_called_once_with(
                "POST",
                "/api/chat/job/init",
                json={"ai_provider": "openai", "ai_model": "m"},
                accept_statuses=(202,),
            )

    def test_init_admin_chat_explicit_selection(self):
        def handler(request):
            assert request.url.path == "/api/admin/chat/init"
            assert json.loads(request.content) == {
                "ai_provider": "openai",
                "ai_model": "m",
            }
            return httpx.Response(200, json={"ready": True, "session_id": "sid"})

        assert _make_client(handler).init_admin_chat("openai", "m")["session_id"] == (
            "sid"
        )

    def test_init_admin_chat(self):
        response_data = {"ready": True}

        def handler(request):
            assert request.method == "POST"
            assert "/api/admin/chat/init" in str(request.url)
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.init_admin_chat("openai", "m")
        assert result["ready"] is True

    def test_get_admin_chat_history(self):
        sample = {
            "messages": [
                {"role": "user", "content": "What is the server status?"},
                {"role": "assistant", "content": "All systems operational."},
            ],
            "total": 2,
        }

        def handler(request):
            assert request.method == "GET"
            assert "/api/admin/chat" in str(request.url)
            assert request.url.params["limit"] == "200"
            return httpx.Response(200, json=sample)

        client = _make_client(handler)
        result = client.get_admin_chat_history()
        assert result["total"] == 2
        assert len(result["messages"]) == 2

    def test_get_admin_chat_history_custom_limit(self):
        def handler(request):
            assert request.url.params["limit"] == "10"
            return httpx.Response(200, json={"messages": [], "total": 0})

        client = _make_client(handler)
        result = client.get_admin_chat_history(limit=10)
        assert result["total"] == 0

    def test_get_admin_chat_history_with_offset(self):
        def handler(request):
            assert request.url.params["limit"] == "100"
            assert request.url.params["offset"] == "50"
            return httpx.Response(200, json={"messages": [], "total": 0})

        client = _make_client(handler)
        result = client.get_admin_chat_history(limit=100, offset=50)
        assert result == {"messages": [], "total": 0}

    def test_send_admin_chat_message(self):
        response_data = {
            "user_message": {
                "role": "user",
                "content": "Server status?",
                "status": "completed",
            },
        }

        def handler(request):
            assert request.method == "POST"
            assert "/api/admin/chat" in str(request.url)
            assert "/init" not in str(request.url)
            body = json.loads(request.content)
            assert body["message"] == "Server status?"
            assert "ai_provider" not in body
            assert "ai_model" not in body
            return httpx.Response(202, json=response_data)

        client = _make_client(handler)
        result = client.send_admin_chat_message("Server status?")
        assert result["user_message"]["status"] == "completed"

    def test_send_admin_chat_message_with_ai_config(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["message"] == "Explain"
            assert body["ai_provider"] == "claude"
            assert body["ai_model"] == "opus-4"
            return httpx.Response(
                202,
                json={
                    "user_message": {
                        "role": "user",
                        "content": "Explain",
                        "status": "completed",
                    },
                },
            )

        client = _make_client(handler)
        result = client.send_admin_chat_message(
            "Explain", ai_provider="claude", ai_model="opus-4"
        )
        assert result["user_message"]["status"] == "completed"

    def test_clear_admin_chat(self):
        calls = []

        def handler(request):
            calls.append(request.method)
            assert "/api/admin/chat" in str(request.url)
            if request.method == "GET":
                return httpx.Response(
                    200, json={"active_session_version": "opaque-admin"}
                )
            assert request.headers["If-Match"] == "opaque-admin"
            return httpx.Response(200, json={"deleted": 3})

        client = _make_client(handler)
        assert client.clear_admin_chat()["deleted"] == 3
        assert calls == ["GET", "DELETE"]

    def test_abort_admin_chat(self):
        def handler(request):
            assert request.method == "POST"
            assert "/api/admin/chat/abort" in str(request.url)
            return httpx.Response(200, json={"aborted": True})

        client = _make_client(handler)
        result = client.abort_admin_chat()
        assert result["aborted"] is True

    def test_save_admin_chat_artifact(self):
        def handler(request):
            assert request.method == "POST"
            assert "/api/admin-chat/artifacts" in str(request.url)
            body = json.loads(request.content)
            assert body["html_content"] == "<html>report</html>"
            assert body["filename"] == "report.html"
            return httpx.Response(
                200,
                json={
                    "artifact_id": "abc-123",
                    "download_url": "/api/admin-chat/artifacts/abc-123",
                    "filename": "report.html",
                },
            )

        client = _make_client(handler)
        result = client.save_admin_chat_artifact("<html>report</html>", "report.html")
        assert result["artifact_id"] == "abc-123"
        assert result["download_url"] == "/api/admin-chat/artifacts/abc-123"

    def test_download_admin_chat_artifact(self):
        html_content = b"<html><body>Report</body></html>"

        def handler(request):
            assert request.method == "GET"
            assert "/api/admin-chat/artifacts/" in str(request.url)
            return httpx.Response(
                200,
                content=html_content,
                headers={"Content-Type": "text/html"},
            )

        client = _make_client(handler)
        result = client.download_admin_chat_artifact("test-uuid")
        assert result == html_content

    def test_download_admin_chat_artifact_not_found(self):
        def handler(request):
            return httpx.Response(404, json={"detail": "Artifact not found"})

        client = _make_client(handler)
        with pytest.raises(RootCozError) as exc_info:
            client.download_admin_chat_artifact("missing-uuid")
        assert exc_info.value.status_code == 404


class TestReports:
    def test_report_totals(self):
        def handler(request):
            assert request.method == "GET"
            assert "/api/reports/totals" in str(request.url)
            return httpx.Response(
                200,
                json={
                    "total_jobs": 5,
                    "total_failures": 10,
                    "total_reviewed": 3,
                    "total_details": 5,
                    "jobs": [],
                },
            )

        client = _make_client(handler)
        result = client.report_totals()
        assert result["total_jobs"] == 5

    def test_report_totals_with_filters(self):
        def handler(request):
            url = str(request.url)
            assert "team=alpha" in url
            assert "from=2025-01-01" in url
            assert "to=2025-06-01" in url
            return httpx.Response(
                200,
                json={
                    "total_jobs": 1,
                    "total_failures": 2,
                    "total_reviewed": 1,
                    "total_details": 1,
                    "jobs": [],
                },
            )

        client = _make_client(handler)
        result = client.report_totals(
            team="alpha", date_from="2025-01-01", date_to="2025-06-01"
        )
        assert result["total_jobs"] == 1

    def test_report_totals_sends_the_test_name_pair(self):
        def handler(request):
            url = str(request.url)
            assert "test_name=prefix_needle_suffix" in url
            assert "test_name_mode=exact" in url
            return httpx.Response(
                200,
                json={
                    "total_jobs": 0,
                    "total_failures": 0,
                    "total_reviewed": 0,
                    "total_details": 0,
                    "jobs": [],
                },
            )

        client = _make_client(handler)
        client.report_totals(test_name="prefix_needle_suffix", test_name_mode="exact")

    def test_report_totals_leaves_the_default_mode_out(self):
        def handler(request):
            url = str(request.url)
            assert "test_name=needle" in url
            assert "test_name_mode" not in url
            return httpx.Response(
                200,
                json={
                    "total_jobs": 0,
                    "total_failures": 0,
                    "total_reviewed": 0,
                    "total_details": 0,
                    "jobs": [],
                },
            )

        client = _make_client(handler)
        client.report_totals(test_name="needle")

    def test_report_classification_overrides(self):
        def handler(request):
            assert "/api/reports/classification-overrides" in str(request.url)
            return httpx.Response(
                200,
                json={"total": 3, "groups": [], "details": []},
            )

        client = _make_client(handler)
        result = client.report_classification_overrides()
        assert result["total"] == 3

    def test_report_classification_overrides_returns_breakdown_fields(self):
        expected = {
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

        def handler(request):
            assert "/api/reports/classification-overrides" in str(request.url)
            return httpx.Response(200, json=expected)

        client = _make_client(handler)
        result = client.report_classification_overrides()
        assert result == expected

    def test_report_issues_created(self):
        def handler(request):
            assert "/api/reports/issues-created" in str(request.url)
            return httpx.Response(
                200,
                json={"total": 2, "github_total": 1, "jira_total": 1, "issues": []},
            )

        client = _make_client(handler)
        result = client.report_issues_created()
        assert result["total"] == 2
        assert result["github_total"] == 1

    def test_build_report_params_empty(self):
        client = _make_client(lambda r: httpx.Response(200, json={}))
        params = client._build_report_params()
        assert params == {}

    def test_build_report_params_with_values(self):
        client = _make_client(lambda r: httpx.Response(200, json={}))
        params = client._build_report_params(
            team="a",
            tier="1",
            version="v1",
            date_from="2025-01-01",
            date_to="2025-12-31",
        )
        assert params == {
            "team": "a",
            "tier": "1",
            "version": "v1",
            "date_from": "2025-01-01",
            "date_to": "2025-12-31",
        }

    def test_build_report_params_with_status_and_tags(self):
        client = _make_client(lambda r: httpx.Response(200, json={}))
        params = client._build_report_params(
            status="completed",
            tags=["nightly", "smoke"],
        )
        assert params == {
            "status": "completed",
            "tags": "nightly,smoke",
        }

    def test_build_report_params_with_exclude_tags(self):
        client = _make_client(lambda r: httpx.Response(200, json={}))
        params = client._build_report_params(
            tags=["nightly"],
            exclude_tags=["flaky", "wip"],
        )
        assert params == {
            "tags": "nightly",
            "exclude_tags": "flaky,wip",
        }

    def test_report_totals_with_status_and_tags(self):
        def handler(request):
            url = str(request.url)
            assert "status=completed" in url
            assert "tags=nightly" in url
            return httpx.Response(
                200,
                json={
                    "total_jobs": 1,
                    "total_failures": 0,
                    "total_reviewed": 0,
                    "total_details": 1,
                    "jobs": [],
                },
            )

        client = _make_client(handler)
        result = client.report_totals(status="completed", tags=["nightly"])
        assert result["total_jobs"] == 1

    def test_report_totals_with_review_status(self):
        def handler(request):
            url = str(request.url)
            assert "review_status=reviewed" in url
            return httpx.Response(
                200,
                json={
                    "total_jobs": 2,
                    "total_failures": 5,
                    "total_reviewed": 3,
                    "total_details": 2,
                    "jobs": [],
                },
            )

        client = _make_client(handler)
        result = client.report_totals(review_status="reviewed")
        assert result["total_jobs"] == 2

    def test_report_endpoints_send_and_omit_test_result(self):
        seen: list[tuple[str, str | None]] = []

        def handler(request):
            seen.append((request.url.path, request.url.params.get("test_result")))
            return httpx.Response(200, json={})

        client = _make_client(handler)
        client.report_totals(test_result="passed")
        client.report_classification_overrides(test_result="has_failures")
        client.report_issues_created(test_result="no_failures")
        client.report_totals(test_result="all")
        client.report_totals(test_result="")

        assert seen == [
            ("/api/reports/totals", "passed"),
            ("/api/reports/classification-overrides", "has_failures"),
            ("/api/reports/issues-created", "no_failures"),
            ("/api/reports/totals", None),
            ("/api/reports/totals", None),
        ]


class TestDefaultServerSettings:
    def test_get_default_server_settings(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/default-server-settings"
            return httpx.Response(
                200,
                json={
                    "ai_provider": "gemini",
                    "ai_model": "gemini-2.5-pro",
                    "ai_call_timeout": 10,
                    "tests_repo_url": "",
                    "tests_repo_ref": "",
                    "additional_repos": [],
                    "peer_ai_configs": [],
                    "peer_analysis_max_rounds": 3,
                    "enable_jira": False,
                    "jira_url": "",
                    "jira_project_key": "",
                    "get_job_artifacts": True,
                    "jenkins_artifacts_max_size_mb": 500,
                    "wait_for_completion": True,
                    "poll_interval_minutes": 2,
                    "max_wait_minutes": 0,
                    "jenkins_url": "",
                    "jenkins_ssl_verify": True,
                },
            )

        client = _make_client(handler)
        result = client.get_default_server_settings()
        assert result["ai_provider"] == "gemini"
        assert result["ai_model"] == "gemini-2.5-pro"
        assert result["enable_jira"] is False
        assert result["peer_ai_configs"] == []


class TestRootCozClientSaveUserTokens:
    """Tests for save_user_tokens SA sentinel semantics."""

    def test_sa_token_omitted_when_none(self):
        """None (default) omits jira_sa_token — the stored value is preserved."""
        captured = {}

        def handler(request):
            captured["json"] = json.loads(request.content)
            return httpx.Response(200, json={"status": "ok"})

        client = _make_client(handler)
        client.save_user_tokens(jira_token="tok")
        assert "jira_sa_token" not in captured["json"]
        assert captured["json"]["jira_token"] == "tok"

    def test_sa_token_cleared_with_empty_string(self):
        """An explicit empty string clears the stored SA token."""
        captured = {}

        def handler(request):
            captured["json"] = json.loads(request.content)
            return httpx.Response(200, json={"status": "ok"})

        client = _make_client(handler)
        client.save_user_tokens(jira_sa_token="")
        assert captured["json"] == {"jira_sa_token": ""}

    def test_sa_token_sent_when_set(self):
        captured = {}

        def handler(request):
            captured["json"] = json.loads(request.content)
            return httpx.Response(200, json={"status": "ok"})

        client = _make_client(handler)
        client.save_user_tokens(jira_sa_token="ATST-tok")
        assert captured["json"] == {"jira_sa_token": "ATST-tok"}


class TestRootCozClientTestUserToken:
    """Tests for test_user_token — the route takes no credential."""

    def test_posts_to_the_user_scoped_route(self):
        captured = {}

        def handler(request):
            captured["method"] = request.method
            captured["path"] = request.url.path
            captured["body"] = request.content
            return httpx.Response(
                200, json={"ok": True, "message": "GitHub connection successful"}
            )

        client = _make_client(handler)
        result = client.test_user_token("github")
        assert captured["method"] == "POST"
        assert captured["path"] == "/api/user/tokens/test/github"
        # Nothing is sent: the server tests the SAVED row only.
        assert captured["body"] == b""
        assert result["ok"] is True

    def test_jira_integration_path(self):
        def handler(request):
            assert request.url.path == "/api/user/tokens/test/jira"
            return httpx.Response(200, json={"ok": False, "message": "nope"})

        assert _make_client(handler).test_user_token("jira")["ok"] is False


class TestRootCozClientTranscripts:
    """Tests for admin transcript client methods."""

    def test_list_transcripts_no_filter(self):
        def handler(request):
            assert request.url.path == "/api/admin/transcripts"
            assert "job_id" not in str(request.url)
            return httpx.Response(
                200,
                json={
                    "count": 0,
                    "items": [],
                    "recording_enabled": True,
                },
            )

        client = _make_client(handler)
        data = client.admin_list_transcripts()
        assert data["count"] == 0

    def test_list_transcripts_job_filter(self):
        def handler(request):
            assert request.url.params.get("job_id") == "job-1"
            return httpx.Response(
                200, json={"count": 1, "items": [{"session_id": "s"}]}
            )

        client = _make_client(handler)
        data = client.admin_list_transcripts(job_id="job-1")
        assert data["count"] == 1

    def test_download_transcript_returns_raw_text(self):
        payload = '{"turn":1}\n{"turn":2}\n'

        def handler(request):
            assert (
                request.url.path
                == "/api/admin/transcripts/00000000-0000-0000-0000-000000000001"
            )
            return httpx.Response(
                200,
                content=payload.encode(),
                headers={"Content-Type": "application/x-ndjson"},
            )

        client = _make_client(handler)
        content = client.admin_download_transcript(
            "00000000-0000-0000-0000-000000000001"
        )
        assert content == payload

    def test_download_transcript_error_detail(self):
        def handler(request):
            return httpx.Response(404, json={"detail": "Transcript not found"})

        client = _make_client(handler)
        with pytest.raises(RootCozError) as exc_info:
            client.admin_download_transcript("00000000-0000-0000-0000-000000000002")
        assert "Transcript not found" in str(exc_info.value)

    def test_download_transcript_to_stdout_is_untouched(self, capsys):
        """``-`` keeps streaming straight to stdout, no temp file involved."""
        session = "00000000-0000-0000-0000-000000000007"
        payload = '{"type": "turn"}\n'

        def handler(request):
            return httpx.Response(200, content=payload.encode())

        written = _make_client(handler).admin_download_transcript_to_file(session, "-")
        assert written == len(payload)
        assert capsys.readouterr().out == payload

    def test_download_transcript_to_file_streams(self, tmp_path):
        """--output streams chunks to disk instead of buffering the download."""
        session = "00000000-0000-0000-0000-000000000003"
        payload = '{"type": "turn"}\n' * 500
        seen_streaming = []

        def handler(request):
            assert request.url.path == f"/api/admin/transcripts/{session}"

            def chunks():
                for i in range(10):
                    seen_streaming.append(i)
                    yield payload.encode()

            return httpx.Response(
                200,
                content=chunks(),
                headers={"Content-Type": "application/x-ndjson"},
            )

        client = _make_client(handler)
        target = tmp_path / "out.jsonl"
        written = client.admin_download_transcript_to_file(session, str(target))
        assert written == len(payload.encode()) * 10
        assert target.read_text() == payload * 10

    def test_download_transcript_to_file_error_detail(self, tmp_path):
        def handler(request):
            return httpx.Response(404, json={"detail": "Transcript not found"})

        client = _make_client(handler)
        with pytest.raises(RootCozError) as exc_info:
            client.admin_download_transcript_to_file(
                "00000000-0000-0000-0000-000000000004", str(tmp_path / "x.jsonl")
            )
        assert "Transcript not found" in str(exc_info.value)

    def test_download_transcript_to_file_bad_path_is_clean_error(self, tmp_path):
        """An unwritable output path raises RootCozError, not a traceback."""
        session = "00000000-0000-0000-0000-000000000005"

        def handler(request):
            return httpx.Response(200, content=b'{"type": "turn"}\n')

        client = _make_client(handler)
        bad = tmp_path / "missing-dir" / "out.jsonl"
        with pytest.raises(RootCozError) as exc_info:
            client.admin_download_transcript_to_file(session, str(bad))
        assert "Cannot write" in str(exc_info.value)

    def test_get_latest_release(self):
        response_data = {
            "version": "4.7.0",
            "name": "v4.7.0",
            "body": "- **Feature** — description (#1)",
            "published_at": "2026-10-17T00:00:00Z",
            "html_url": "https://github.com/myk-org/rootcoz/releases/tag/v4.7.0",
            "server_version": "4.6.0",
            "update_available": True,
            "releases": [
                {
                    "version": "4.6.1",
                    "name": "v4.6.1",
                    "body": "- **Fix** — something (#2)",
                    "published_at": "2026-10-16T00:00:00Z",
                    "html_url": "https://github.com/myk-org/rootcoz/releases/tag/v4.6.1",
                }
            ],
        }

        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/releases/latest"
            return httpx.Response(200, json=response_data)

        client = _make_client(handler)
        result = client.get_latest_release()
        assert result["version"] == "4.7.0"
        assert result["server_version"] == "4.6.0"
        assert result["update_available"] is True
        # The new #341 releases array passes through without breaking the CLI
        assert result["releases"][0]["version"] == "4.6.1"


class TestRootCozClientFilterPresets:
    """Tests for filter preset client methods (#179)."""

    def test_list_filter_presets(self):
        def handler(request):
            assert request.method == "GET"
            assert request.url.path == "/api/user/filter-presets"
            assert request.url.params["page"] == "dashboard"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "Storage",
                        "page": "dashboard",
                        "scope": "user",
                        "filters": {"team": ["storage"]},
                        "created_at": "2026-01-01T00:00:00",
                        "updated_at": "2026-01-01T00:00:00",
                    }
                ],
            )

        client = _make_client(handler)
        result = client.list_filter_presets("dashboard")
        assert result[0]["name"] == "Storage"

    def test_create_filter_preset(self):
        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/user/filter-presets"
            body = json.loads(request.content)
            assert body == {
                "name": "My preset",
                "page": "dashboard",
                "scope": "server",
                "filters": {"team": ["storage"]},
            }
            return httpx.Response(
                201,
                json={
                    "id": 7,
                    "name": "My preset",
                    "page": "dashboard",
                    "scope": "server",
                    "filters": {"team": ["storage"]},
                    "created_at": "2026-01-01T00:00:00",
                    "updated_at": "2026-01-01T00:00:00",
                },
            )

        client = _make_client(handler)
        result = client.create_filter_preset(
            "My preset", "dashboard", {"team": ["storage"]}, scope="server"
        )
        assert result["id"] == 7

    def test_update_filter_preset(self):
        def handler(request):
            assert request.method == "PUT"
            assert request.url.path == "/api/user/filter-presets/7"
            body = json.loads(request.content)
            assert body == {"name": "Renamed"}
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "name": "Renamed",
                    "page": "dashboard",
                    "scope": "user",
                    "filters": {},
                    "created_at": "2026-01-01T00:00:00",
                    "updated_at": "2026-01-02T00:00:00",
                },
            )

        client = _make_client(handler)
        result = client.update_filter_preset(7, name="Renamed")
        assert result["name"] == "Renamed"

    def test_update_filter_preset_omits_unset_fields(self):
        def handler(request):
            body = json.loads(request.content)
            assert body == {"name": "Renamed"}
            return httpx.Response(200, json={})

        client = _make_client(handler)
        client.update_filter_preset(7, name="Renamed")

    def test_delete_filter_preset_204(self):
        def handler(request):
            assert request.method == "DELETE"
            assert request.url.path == "/api/user/filter-presets/7"
            return httpx.Response(204)

        client = _make_client(handler)
        assert client.delete_filter_preset(7) is None


class TestIssueAttachmentsClient:
    """Tests for issue #505 CLI client attachment encoding, feedback, and downloads."""

    @pytest.mark.parametrize(
        ("method", "args", "expected_path"),
        [
            (
                "create_github_issue",
                ("job-1", "test_case", "Title", "Body"),
                "/results/job-1/create-github-issue",
            ),
            (
                "create_jira_bug",
                ("job-1", "test_case", "Title", "Body"),
                "/results/job-1/create-jira-bug",
            ),
            (
                "propose_chat_issue",
                ("github", "Title", "Body"),
                "/api/chat-issue/propose",
            ),
            (
                "create_chat_issue",
                ("github", "Title", "Body", "draft-1", "CODE12"),
                "/api/chat-issue",
            ),
            (
                "feedback_create",
                ("Title", "Body"),
                "/api/feedback/create",
            ),
        ],
    )
    def test_attachment_payload_uses_basename_and_base64_in_order(
        self, tmp_path, method, args, expected_path
    ):
        nested = tmp_path / "nested"
        nested.mkdir()
        first = nested / "evidence.log"
        first.write_bytes(b"evidence")
        second = nested / "shot.png"
        second.write_bytes(b"\x89PNG\r\n\x1a\n")

        def handler(request):
            assert request.method == "POST"
            assert request.url.path == expected_path
            payload = json.loads(request.content)
            assert _CREDENTIAL_KEYS.isdisjoint(payload)
            assert payload["attachments"] == [
                {"filename": "evidence.log", "data_b64": "ZXZpZGVuY2U="},
                {"filename": "shot.png", "data_b64": "iVBORw0KGgo="},
            ]
            return httpx.Response(
                201,
                json={
                    "url": "https://example.com/1",
                    "issue_url": "https://example.com/1",
                },
            )

        getattr(_make_client(handler), method)(
            *args, attachments=[str(first), str(second)]
        )

    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("create_github_issue", ("job-1", "test_case", "Title", "Body")),
            ("create_jira_bug", ("job-1", "test_case", "Title", "Body")),
            ("propose_chat_issue", ("github", "Title", "Body")),
            ("create_chat_issue", ("github", "Title", "Body", "draft-1", "CODE12")),
            ("feedback_create", ("Title", "Body")),
        ],
    )
    def test_no_attachments_omits_attachments_key(self, method, args):
        def handler(request):
            payload = json.loads(request.content)
            assert "attachments" not in payload
            return httpx.Response(201, json={"url": "https://example.com/1"})

        getattr(_make_client(handler), method)(*args)
        getattr(_make_client(handler), method)(*args, attachments=[])

    def test_feedback_create_direct_and_signed_preview_body_shape(self):
        """feedback_create sends only FeedbackCreateRequest fields (no ai_used/token wire keys)."""
        seen_payloads: list[dict[str, object]] = []

        def handler(request):
            assert request.method == "POST"
            assert request.url.path == "/api/feedback/create"
            payload = json.loads(request.content)
            seen_payloads.append(payload)
            return httpx.Response(
                201,
                json={
                    "issue_url": "https://github.com/myk-org/rootcoz/issues/505",
                    "issue_number": 505,
                    "title": payload["title"],
                },
            )

        client = _make_client(handler)
        client.feedback_create("Direct title", "Plain user feedback", labels=["bug"])
        preview_body = "Formatted body\n<!--rootcoz-ai:signed-token-->"
        client.feedback_create("Preview title", preview_body)

        assert seen_payloads == [
            {
                "title": "Direct title",
                "body": "Plain user feedback",
                "labels": ["bug"],
            },
            {
                "title": "Preview title",
                "body": preview_body,
                "labels": [],
            },
        ]

    @pytest.mark.parametrize(
        "kind", ["missing", "symlink", "directory", "empty", "too_large", "fifo"]
    )
    def test_local_file_errors_name_path_never_send_http_or_leak_bytes(
        self, tmp_path, kind
    ):
        import os

        secret_bytes = b"SUPER_SECRET_SENTINEL_BYTES_505"
        path = tmp_path / "offending-evidence.log"
        if kind == "symlink":
            target = tmp_path / "secret-target.log"
            target.write_bytes(secret_bytes)
            path.symlink_to(target)
        elif kind == "directory":
            path.mkdir()
        elif kind == "empty":
            path.touch()
        elif kind == "too_large":
            path.write_bytes(b"a" * (5 * 1024 * 1024 + 1))
        elif kind == "fifo":
            if not hasattr(os, "mkfifo"):
                pytest.skip("mkfifo unavailable on this platform")
            os.mkfifo(path)

        def handler(request):
            pytest.fail("HTTP request must never be sent for invalid local attachment")

        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).propose_chat_issue(
                "github", "t", "b", attachments=[str(path)]
            )
        assert "offending-evidence.log" in str(exc_info.value)
        assert "SUPER_SECRET_SENTINEL_BYTES_505" not in str(exc_info.value)

    def test_unreadable_file_names_path_and_sends_no_http(self, tmp_path):
        import os

        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root bypasses 0000 mode check")
        path = tmp_path / "unreadable.log"
        path.write_text("cannot read me")
        path.chmod(0)
        try:
            with pytest.raises(RootCozError, match="unreadable.log"):
                _make_client(
                    lambda request: pytest.fail("HTTP must not be sent")
                ).feedback_create("t", "b", attachments=[str(path)])
        finally:
            path.chmod(0o600)

    def test_count_and_total_limits_name_exact_offending_path(self, tmp_path):
        files = []
        for idx in range(4):
            item = tmp_path / f"item-{idx}.log"
            item.write_bytes(b"ok")
            files.append(str(item))

        with pytest.raises(RootCozError) as count_exc:
            _make_client(
                lambda request: pytest.fail("HTTP must not be sent")
            ).create_github_issue("job-1", "test_a", "t", "b", attachments=files)
        assert "item-3.log" in str(count_exc.value)
        assert "maximum 3" in str(count_exc.value)

        chunk_5m = b"z" * (5 * 1024 * 1024)
        f1 = tmp_path / "first-5m.log"
        f2 = tmp_path / "second-5m.log"
        f3 = tmp_path / "third-overflow.log"
        f1.write_bytes(chunk_5m)
        f2.write_bytes(chunk_5m)
        f3.write_bytes(b"!")

        # Exact 10 MiB across two 5 MiB files succeeds locally.
        seen_lengths: list[int] = []

        def ok_handler(request):
            payload = json.loads(request.content)
            seen_lengths.append(len(payload["attachments"]))
            return httpx.Response(201, json={"url": "https://example.com/1"})

        _make_client(ok_handler).create_jira_bug(
            "job-1", "test_a", "t", "b", attachments=[str(f1), str(f2)]
        )
        assert seen_lengths == [2]

        # 10 MiB + 1 byte names the 3rd offending file and sends zero HTTP.
        with pytest.raises(RootCozError) as total_exc:
            _make_client(
                lambda request: pytest.fail("HTTP must not be sent")
            ).create_jira_bug(
                "job-1",
                "test_a",
                "t",
                "b",
                attachments=[str(f1), str(f2), str(f3)],
            )
        assert "third-overflow.log" in str(total_exc.value)
        assert "10 MiB" in str(total_exc.value)

    def test_create_chat_issue_rereads_file_bytes_and_never_auto_reproposes(
        self, tmp_path
    ):
        path = tmp_path / "trace.log"
        path.write_bytes(b"v1")
        requests_seen: list[tuple[str, str]] = []

        def handler(request):
            payload = json.loads(request.content)
            requests_seen.append(
                (request.url.path, payload["attachments"][0]["data_b64"])
            )
            if request.url.path == "/api/chat-issue/propose":
                return httpx.Response(
                    201,
                    json={
                        "confirmation_id": "cid-1",
                        "confirmation_code": "ABCDEF",
                        "title": "t",
                        "body": "b",
                    },
                )
            return httpx.Response(
                400,
                json={
                    "detail": "No issue was filed: attachments do not match the approved draft."
                },
            )

        client = _make_client(handler)
        client.propose_chat_issue("github", "t", "b", attachments=[str(path)])
        path.write_bytes(b"v2-modified")
        with pytest.raises(RootCozError) as exc_info:
            client.create_chat_issue(
                "github", "t", "b", "cid-1", "ABCDEF", attachments=[str(path)]
            )
        assert exc_info.value.status_code == 400
        assert requests_seen == [
            ("/api/chat-issue/propose", "djE="),
            ("/api/chat-issue", "djItbW9kaWZpZWQ="),
        ]

    def test_attachment_encoding_escapes_terminal_controls_and_never_logs_names_or_bytes(
        self, tmp_path, caplog
    ):
        import logging

        valid = tmp_path / "sensitive-name.log"
        valid.write_bytes(b"SECRET_PAYLOAD_VALUE")
        with caplog.at_level(logging.DEBUG, logger="rootcoz.cli.client"):
            _make_client(
                lambda request: httpx.Response(
                    201, json={"url": "https://example.com/1"}
                )
            ).feedback_create("t", "b", attachments=[str(valid)])

        log_text = "\n".join(record.getMessage() for record in caplog.records)
        assert "Encoded 1 issue attachment(s)" in log_text
        assert "sensitive-name.log" not in log_text
        assert "SECRET_PAYLOAD_VALUE" not in log_text
        assert "U0VDUkVUX1BBWUxPQURfVkFMVUU=" not in log_text

        evil_path = str(tmp_path / "bad\x1b]52;c;evil\x07name.log")
        with pytest.raises(RootCozError) as exc_info:
            _make_client(
                lambda request: pytest.fail("HTTP must not be sent")
            ).feedback_create("t", "b", attachments=[evil_path])
        assert "\x1b" not in exc_info.value.detail
        assert "\\x1b" in exc_info.value.detail

    def test_download_issue_attachment_file_stdout_and_atomic_part_cleanup(
        self, tmp_path, capsysbinary
    ):
        binary = b"\x00\x89PNG\r\n\x1a\n\xff"

        def ok_handler(request):
            assert request.method == "GET"
            assert request.url.raw_path == b"/api/issue-attachments/att%2Fid"
            return httpx.Response(200, content=binary)

        dest = tmp_path / "evidence.bin"
        client = _make_client(ok_handler)
        assert client.download_issue_attachment("att/id", str(dest)) == len(binary)
        assert dest.read_bytes() == binary
        assert not (tmp_path / "evidence.bin.part").exists()

        # '-' streams raw binary straight to stdout buffer with zero noise.
        assert client.download_issue_attachment("att/id", "-") == len(binary)
        captured = capsysbinary.readouterr()
        assert captured.out == binary
        assert captured.err == b""

        # Interrupted stream leaves destination untouched and removes .part.
        existing = tmp_path / "keep.bin"
        existing.write_bytes(b"original")

        def drop_handler(request):
            def broken_chunks():
                yield b"partial"
                raise httpx.ReadError("dropped")

            return httpx.Response(200, content=broken_chunks())

        with pytest.raises(RootCozError):
            _make_client(drop_handler).download_issue_attachment("att-1", str(existing))
        assert existing.read_bytes() == b"original"
        assert not (tmp_path / "keep.bin.part").exists()

        # Symlink destination and planted .part symlink are refused safely.
        sentinel = tmp_path / "sentinel.txt"
        sentinel.write_bytes(b"keep-safe")
        link_dest = tmp_path / "link-dest.bin"
        link_dest.symlink_to(sentinel)
        with pytest.raises(RootCozError, match="Cannot write"):
            client.download_issue_attachment("att/id", str(link_dest))
        assert sentinel.read_bytes() == b"keep-safe"

        real_dest = tmp_path / "real-dest.bin"
        planted_part = tmp_path / "real-dest.bin.part"
        planted_part.symlink_to(sentinel)
        with pytest.raises(RootCozError, match="Cannot write"):
            client.download_issue_attachment("att/id", str(real_dest))
        assert planted_part.is_symlink()
        assert sentinel.read_bytes() == b"keep-safe"

    def test_delete_issue_attachment_and_empty_id_validation(self):
        seen: list[tuple[str, bytes]] = []

        def del_handler(request):
            seen.append((request.method, request.url.raw_path))
            return httpx.Response(
                200,
                json={
                    "status": "deleted",
                    "attachment_id": "att/id",
                    "freed_bytes": 4096,
                },
            )

        client = _make_client(del_handler)
        resp = client.delete_issue_attachment("  att/id  ")
        assert resp == {
            "status": "deleted",
            "attachment_id": "att/id",
            "freed_bytes": 4096,
        }
        assert seen == [("DELETE", b"/api/issue-attachments/att%2Fid")]

        with pytest.raises(RootCozError, match="must not be empty"):
            client.delete_issue_attachment("   ")
        assert len(seen) == 1

    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("create_github_issue", ("job-1", "test_case", "Title", "Body")),
            ("create_jira_bug", ("job-1", "test_case", "Title", "Body")),
            ("propose_chat_issue", ("jira", "Title", "Body")),
            ("create_chat_issue", ("jira", "Title", "Body", "draft-1", "CODE12")),
            ("feedback_create", ("Title", "Body")),
        ],
    )
    def test_attachment_calls_enforce_150s_minimum_timeout_and_preserve_larger_timeout(
        self, tmp_path, method, args
    ):
        att_file = tmp_path / "evidence.log"
        att_file.write_bytes(b"timeout-check\n")
        seen_timeouts: list[dict[str, float | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_timeouts.append(dict(request.extensions.get("timeout") or {}))
            return httpx.Response(
                201,
                json={
                    "url": "https://example.com/1",
                    "issue_url": "https://example.com/1",
                },
            )

        def _client_with_timeout(timeout_s: float) -> RootCozClient:
            client = RootCozClient(BASE_URL, timeout=timeout_s)
            client._client.close()
            client._client = httpx.Client(
                transport=httpx.MockTransport(handler),
                base_url=BASE_URL,
                timeout=timeout_s,
            )
            return client

        # 1) Default 30s client: text-only stays 30s, attachments bump to 150s.
        default_client = _client_with_timeout(30.0)
        getattr(default_client, method)(*args)
        getattr(default_client, method)(*args, attachments=[])
        getattr(default_client, method)(*args, attachments=[str(att_file)])

        # 2) Smaller custom timeout (15s): attachments still enforce >= 150s.
        short_client = _client_with_timeout(15.0)
        getattr(short_client, method)(*args, attachments=[str(att_file)])

        # 3) Larger custom timeout (180s): preserved when attachments are passed.
        long_client = _client_with_timeout(180.0)
        getattr(long_client, method)(*args, attachments=[str(att_file)])

        assert [t["read"] for t in seen_timeouts] == [
            30.0,
            30.0,
            150.0,
            150.0,
            180.0,
        ]
        assert all(
            seen_timeouts[idx][phase] == expected
            for idx, expected in ((2, 150.0), (3, 150.0), (4, 180.0))
            for phase in ("connect", "read", "write", "pool")
        )

    @pytest.mark.parametrize(
        ("method", "args", "creates_issue"),
        [
            ("create_github_issue", ("job-1", "test_case", "Title", "Body"), True),
            ("create_jira_bug", ("job-1", "test_case", "Title", "Body"), True),
            (
                "create_chat_issue",
                ("jira", "Title", "Body", "draft-1", "CODE12"),
                True,
            ),
            ("feedback_create", ("Title", "Body"), True),
            ("propose_chat_issue", ("jira", "Title", "Body"), False),
        ],
    )
    def test_attachment_timeout_warns_duplicate_for_creates_only(
        self, tmp_path, method, args, creates_issue
    ):
        att_file = tmp_path / "evidence.log"
        att_file.write_bytes(b"timeout-duplicate-check\n")

        def raise_timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("Read timed out", request=request)

        client = _make_client(raise_timeout)
        with pytest.raises(RootCozError) as exc_info:
            getattr(client, method)(*args, attachments=[str(att_file)])

        err = exc_info.value
        assert err.status_code == 0
        detail_lower = err.detail.lower()
        assert "timed out" in detail_lower
        if creates_issue:
            assert "may already have been filed" in detail_lower
            assert "check the tracker before retrying" in detail_lower
            assert "duplicate" in detail_lower
        else:
            assert "filed" not in detail_lower
            assert "duplicate" not in detail_lower


class TestRootCozClientTagFacets:
    def test_get_filter_facets(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["path"] = request.url.path
            return httpx.Response(
                200,
                json={
                    "facets": [
                        {
                            "id": "platform",
                            "name": "Platform",
                            "options": [
                                {
                                    "label": "AWS",
                                    "tags": ["aws"],
                                    "count": 4,
                                    "missing_tags": [],
                                }
                            ],
                        }
                    ]
                },
            )

        client = _make_client(handler)
        data = client.get_filter_facets()
        assert seen == {"method": "GET", "path": "/api/filters/facets"}
        assert data["facets"][0]["id"] == "platform"

    def test_admin_set_and_reset_tag_facets(self):
        calls: list[tuple[str, str, bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path, request.content))
            return httpx.Response(200, json={"updated": ["tag_facets"]})

        client = _make_client(handler)
        facets = [
            {
                "id": "platform",
                "name": "Platform",
                "options": [{"label": "AWS", "tags": ["aws"]}],
            }
        ]
        client.admin_set_tag_facets(facets)
        client.admin_reset_tag_facets()
        assert calls[0][0] == "PUT"
        assert calls[0][1] == "/api/admin/settings"
        sent = json.loads(calls[0][2])
        assert json.loads(sent["settings"]["tag_facets"]) == facets
        assert calls[1][0] == "DELETE"
        assert calls[1][1] == "/api/admin/settings/tag_facets"


class TestRootCozClientGreenwavePolicies:
    def test_get_greenwave_policies_with_and_without_params(self):
        requests: list[tuple[str, str, dict[str, str]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(
                (request.method, request.url.path, dict(request.url.params))
            )
            return httpx.Response(
                200,
                json={
                    "policy_url": "https://greenwave.example.com/api/v1.0",
                    "matched_policies": 2,
                    "total_policies": 3,
                    "subject_types": ["product-build"],
                    "product_version_patterns": [
                        "hco-bundle-registry-container-v5.0.*"
                    ],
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
                },
            )

        client = _make_client(handler)
        default_data = client.get_greenwave_policies()
        explicit_none_data = client.get_greenwave_policies(query=None)
        empty_query_data = client.get_greenwave_policies(query="")
        filtered_data = client.get_greenwave_policies(
            query="hco-bundle", policy_url="https://gw.example.com"
        )
        assert default_data["matched_policies"] == 2
        assert explicit_none_data["matched_policies"] == 2
        assert empty_query_data["matched_policies"] == 2
        assert filtered_data["matched_policies"] == 2
        assert requests == [
            ("GET", "/api/admin/greenwave/policies", {}),
            ("GET", "/api/admin/greenwave/policies", {}),
            ("GET", "/api/admin/greenwave/policies", {"query": ""}),
            (
                "GET",
                "/api/admin/greenwave/policies",
                {"query": "hco-bundle", "policy_url": "https://gw.example.com"},
            ),
        ]

    def test_get_greenwave_suggestions_with_scope_overrides_and_encoding(self):
        requests: list[tuple[str, str, dict[str, str]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
            requests.append((request.method, raw_path, dict(request.url.params)))
            return httpx.Response(
                200,
                json={
                    "configured": True,
                    "subject_type": "product-build",
                    "subject_identifier": "hco-bundle-registry-container-v5.0.1.rhel9-32",
                    "product_version": "hco-bundle-registry-container-v5.0.1",
                    "recommended_testcase": "cnv-qe.tier-2.network-gating",
                    "decision_checked": True,
                    "candidates": [
                        {
                            "testcase": "cnv-qe.tier-2.network-gating",
                            "status": "failed",
                            "score": 3,
                            "decision_context": "cvp_release",
                        }
                    ],
                },
            )

        client = _make_client(handler)
        minimal = client.get_greenwave_suggestions("job/with space")
        scoped = client.get_greenwave_suggestions(
            "job-123",
            child_job_name="child-net",
            child_build_number=42,
            subject_identifier="subj-1",
            product_version="pv-1",
        )
        assert minimal["recommended_testcase"] == "cnv-qe.tier-2.network-gating"
        assert scoped["decision_checked"] is True
        assert requests == [
            ("GET", "/api/results/job%2Fwith%20space/greenwave-suggestions", {}),
            (
                "GET",
                "/api/results/job-123/greenwave-suggestions",
                {
                    "child_job_name": "child-net",
                    "child_build_number": "42",
                    "subject_identifier": "subj-1",
                    "product_version": "pv-1",
                },
            ),
        ]
