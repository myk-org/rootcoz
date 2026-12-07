"""Tests for Pydantic models."""

from datetime import UTC, datetime
from typing import ClassVar

import pytest
from pydantic import ValidationError

from rootcoz.models import (
    AdditionalRepo,
    AiConfigEntry,
    AnalysisDetail,
    AnalysisResult,
    AnalyzeRequest,
    ChildJobAnalysis,
    CodeFix,
    CreateIssueRequest,
    CreateIssueResponse,
    FailureAnalysis,
    JiraMatch,
    JobStatus,
    OverrideClassificationRequest,
    PeerDebate,
    PeerRound,
    PreviewIssueRequest,
    PreviewIssueResponse,
    ProductBugReport,
    PushSubscriptionRequest,
    ReAnalyzeFailureRequest,
    ReAnalyzeRequest,
    SetTrackedInRequest,
    SimilarIssue,
    UnifiedAnalyzeRequest,
    UnsubscribeRequest,
)


def _required_fields(model) -> dict:
    """The fields each request model needs besides ``tests_repo_url``."""
    if model is AnalyzeRequest:
        return {"job_name": "j", "build_number": 1}
    if model is UnifiedAnalyzeRequest:
        return {"type": "raw", "failures": [{"test_name": "t"}]}
    return {}


class TestAnalyzeRequest:
    """Tests for the AnalyzeRequest model."""

    def test_analyze_request_creation(self) -> None:
        """Test creating a valid AnalyzeRequest."""
        request = AnalyzeRequest(
            job_name="test",
            build_number=123,
            tests_repo_url="https://github.com/example/repo",
        )
        assert request.job_name == "test"
        assert request.build_number == 123
        assert request.tests_repo_url == "https://github.com/example/repo"

    def test_analyze_request_without_tests_repo_url(self) -> None:
        """Test creating AnalyzeRequest without tests_repo_url (now optional)."""
        request = AnalyzeRequest(
            job_name="test",
            build_number=123,
        )
        assert request.job_name == "test"
        assert request.build_number == 123
        assert request.tests_repo_url is None

    @pytest.mark.parametrize(
        "tests_repo_url",
        [
            "https://github.com/org/repo:develop",
            "https://gitlab.internal:8443/org/repo:v1.0.0",
            "git://host/repo",
            "",
            None,
        ],
    )
    @pytest.mark.parametrize(
        "model", [AnalyzeRequest, ReAnalyzeRequest, UnifiedAnalyzeRequest]
    )
    def test_tests_repo_url_accepts_valid_urls(self, model, tests_repo_url) -> None:
        request = model(tests_repo_url=tests_repo_url, **_required_fields(model))
        assert request.tests_repo_url == tests_repo_url

    @pytest.mark.parametrize(
        "tests_repo_url",
        [
            "not-a-valid-url",
            "https://[bad/repo",
            ":orphan-ref",
            "http://github.com/org/repo",
            "https://github.com:badport/org/repo",
            "https://github.com/org/repo with space",
            "https://github.com/org/repo\x00z",
            "https://github.com/org/repo\x1b[31m",
            "https://github.com/org\x07/repo",
            "https://github.com/org/repo\x7f",
            "https://github.com/org/\u200brepo",
        ],
    )
    @pytest.mark.parametrize(
        "model", [AnalyzeRequest, ReAnalyzeRequest, UnifiedAnalyzeRequest]
    )
    def test_tests_repo_url_rejects_malformed_urls(self, model, tests_repo_url) -> None:
        with pytest.raises(ValidationError) as excinfo:
            model(tests_repo_url=tests_repo_url, **_required_fields(model))
        assert "tests_repo_url" in str(excinfo.value)

    def test_failure_reanalysis_request_validates_urls(self) -> None:
        """The failure re-analysis body is validated at the boundary, not in the handler."""
        assert (
            ReAnalyzeFailureRequest(
                tests_repo_url="https://github.com/org/repo:dev"
            ).tests_repo_url
            == "https://github.com/org/repo:dev"
        )
        with pytest.raises(ValidationError) as excinfo:
            ReAnalyzeFailureRequest(tests_repo_url="https://[bad/x")
        assert "tests_repo_url" in str(excinfo.value)
        with pytest.raises(ValidationError) as excinfo:
            ReAnalyzeFailureRequest(
                additional_repos=[{"name": "a", "url": "https://[bad/y"}]
            )
        assert "additional_repos" in str(excinfo.value)

    @pytest.mark.parametrize("stored", ["https://[bad/x", "https://h/repo\x00z"])
    def test_stored_replay_preserves_malformed_tests_repo_url(self, stored) -> None:
        """A stored value degrades later; it must never raise on replay."""
        request = UnifiedAnalyzeRequest.model_validate(
            {
                "type": "raw",
                "failures": [{"test_name": "t"}],
                "tests_repo_url": stored,
            },
            context={"stored_replay": True},
        )
        assert request.tests_repo_url == stored

    def test_jenkins_url_validation(self) -> None:
        assert (
            UnifiedAnalyzeRequest(
                type="raw", failures=[{"test_name": "t"}], jenkins_url="http://j"
            ).jenkins_url
            == "http://j"
        )
        assert (
            UnifiedAnalyzeRequest(
                type="raw",
                failures=[{"test_name": "t"}],
                jenkins_url="https://jenkins.example.com:8443",
            ).jenkins_url
            == "https://jenkins.example.com:8443"
        )
        for bad in (
            "http://j\x00",
            "https://jenkins.example.com:badport",
            "https://[bad/jenkins",
        ):
            with pytest.raises(ValidationError) as excinfo:
                UnifiedAnalyzeRequest(
                    type="raw", failures=[{"test_name": "t"}], jenkins_url=bad
                )
            assert "jenkins_url" in str(excinfo.value)

    def test_jira_site_url_validation(self) -> None:
        assert (
            UnifiedAnalyzeRequest(
                type="raw",
                failures=[{"test_name": "t"}],
                jira_site_url="https://site.atlassian.net",
            ).jira_site_url
            == "https://site.atlassian.net"
        )
        for bad in (
            "https://site.atlassian.net:badport",
            "https://site.atlassian.net\x00",
            "https://[bad/site",
            "https://api.atlassian.com/ex/jira/123",
        ):
            with pytest.raises(ValidationError) as excinfo:
                UnifiedAnalyzeRequest(
                    type="raw", failures=[{"test_name": "t"}], jira_site_url=bad
                )
            assert "jira_site_url" in str(excinfo.value)

    def test_set_tracked_in_url_uses_the_shared_validator(self) -> None:
        assert SetTrackedInRequest(test_name="t", url="").url == ""
        assert (
            SetTrackedInRequest(test_name="t", url="https://x/1").url == "https://x/1"
        )
        for bad in (
            "https://x/1\x00",
            "https://x/1\x1b",
            # The plan wrote ``https://x/1:badport``, but there the bad port
            # sits in the *path* and ``urlparse`` reports ``port None``, so the
            # shared predicate correctly accepts it; the authority form is the
            # one a port check can reject.
            "https://x:badport/1",
            "../relative",
        ):
            with pytest.raises(ValidationError) as excinfo:
                SetTrackedInRequest(test_name="t", url=bad)
            assert "url" in str(excinfo.value)

    def test_wait_for_completion_defaults(self) -> None:
        """Test wait_for_completion fields have correct defaults."""
        request = AnalyzeRequest(job_name="test", build_number=1)
        assert request.wait_for_completion is True
        assert request.poll_interval_minutes == 2
        assert request.max_wait_minutes == 0

    def test_wait_for_completion_custom_values(self) -> None:
        """Test overriding wait_for_completion fields."""
        request = AnalyzeRequest(
            job_name="test",
            build_number=1,
            wait_for_completion=False,
            poll_interval_minutes=5,
            max_wait_minutes=60,
        )
        assert request.wait_for_completion is False
        assert request.poll_interval_minutes == 5
        assert request.max_wait_minutes == 60

    def test_poll_interval_rejects_zero(self) -> None:
        """Test that poll_interval_minutes rejects zero."""
        with pytest.raises(ValidationError):
            AnalyzeRequest(job_name="test", build_number=1, poll_interval_minutes=0)

    @pytest.mark.parametrize("field", ["poll_interval_minutes", "max_wait_minutes"])
    def test_wait_fields_reject_negative(self, field: str) -> None:
        """Test that poll_interval_minutes and max_wait_minutes reject negative values."""
        with pytest.raises(ValidationError):
            AnalyzeRequest(job_name="test", build_number=1, **{field: -1})

    def test_max_wait_minutes_accepts_zero(self) -> None:
        """Test that max_wait_minutes=0 is valid (means no limit)."""
        request = AnalyzeRequest(job_name="test", build_number=1, max_wait_minutes=0)
        assert request.max_wait_minutes == 0


class TestAnalysisResultWaitingStatus:
    """Tests for 'waiting' status support in AnalysisResult and JobStatus."""

    def test_analysis_result_accepts_waiting_status(self) -> None:
        """Test that AnalysisResult accepts 'waiting' as a valid status."""
        result = AnalysisResult(
            job_id="test-id",
            status="waiting",
            summary="Waiting for Jenkins job to complete",
        )
        assert result.status == "waiting"

    def test_job_status_accepts_waiting_status(self) -> None:
        """Test that JobStatus accepts 'waiting' as a valid status."""
        status = JobStatus(
            job_id="test-id",
            status="waiting",
            created_at=datetime.now(tz=UTC),
        )
        assert status.status == "waiting"


class TestProductBugReport:
    """Tests for the ProductBugReport model."""

    def test_creation_with_defaults(self) -> None:
        """Test creating with all defaults."""
        report = ProductBugReport()
        assert report.title == ""
        assert report.severity == ""
        assert report.component == ""

    def test_creation_with_values(self) -> None:
        """Test creating with all fields."""
        report = ProductBugReport(
            title="Bug title",
            severity="high",
            component="auth",
            description="Something is broken",
            evidence="Stack trace here",
        )
        assert report.title == "Bug title"
        assert report.severity == "high"


class TestCodeFix:
    """Tests for the CodeFix model."""

    def test_creation_with_defaults(self) -> None:
        """Test creating with all defaults."""
        fix = CodeFix()
        assert fix.file == ""
        assert fix.line == ""
        assert fix.change == ""
        assert fix.original_code is None
        assert fix.suggested_code is None

    def test_creation_with_values(self) -> None:
        """Test creating with all fields."""
        fix = CodeFix(file="src/main.py", line="42", change="Fix the bug")
        assert fix.file == "src/main.py"
        assert fix.line == "42"

    def test_creation_with_code_fields(self) -> None:
        """Test creating with original_code and suggested_code."""
        fix = CodeFix(
            file="src/main.py",
            line="42",
            change="Replace broken assertion",
            original_code="assert x == 1",
            suggested_code="assert x == 2",
        )
        assert fix.original_code == "assert x == 1"
        assert fix.suggested_code == "assert x == 2"

    def test_code_fields_optional_backward_compatible(self) -> None:
        """Test that existing data without code fields still works."""
        data = {"file": "test.py", "line": "10", "change": "fix it"}
        fix = CodeFix(**data)
        assert fix.original_code is None
        assert fix.suggested_code is None

    def test_serialization_includes_code_fields(self) -> None:
        """Test that code fields appear in serialized output when set."""
        fix = CodeFix(
            file="a.py",
            line="1",
            change="fix",
            original_code="old",
            suggested_code="new",
        )
        data = fix.model_dump()
        assert data["original_code"] == "old"
        assert data["suggested_code"] == "new"

    def test_serialization_with_none_code_fields(self) -> None:
        """Test that None code fields are serialized as None."""
        fix = CodeFix(file="a.py", line="1", change="fix")
        data = fix.model_dump()
        assert data["original_code"] is None
        assert data["suggested_code"] is None


class TestAnalysisDetail:
    """Tests for the AnalysisDetail model."""

    def test_creation_with_defaults(self) -> None:
        """Test creating with all defaults."""
        detail = AnalysisDetail()
        assert detail.classification == ""
        assert detail.affected_tests == []
        assert detail.details == ""
        assert detail.code_fix is False
        assert detail.product_bug_report is False

    def test_creation_with_code_fix(self) -> None:
        """Test creating with a code fix."""
        detail = AnalysisDetail(
            classification="CODE ISSUE",
            details="Missing import",
            code_fix=CodeFix(file="test.py", line="1", change="Add import"),
        )
        assert detail.code_fix
        assert detail.code_fix.file == "test.py"
        assert not detail.product_bug_report

    def test_creation_with_bug_report(self) -> None:
        """Test creating with a product bug report."""
        detail = AnalysisDetail(
            classification="PRODUCT BUG",
            details="API broken",
            product_bug_report=ProductBugReport(title="API bug", severity="high"),
        )
        assert detail.product_bug_report
        assert detail.product_bug_report.title == "API bug"
        assert not detail.code_fix


class TestFailureAnalysis:
    """Tests for the FailureAnalysis model."""

    def test_failure_analysis_creation(self) -> None:
        """Test creating a valid FailureAnalysis."""
        analysis = FailureAnalysis(
            test_name="test_example",
            error="AssertionError: Expected True, got False",
            analysis=AnalysisDetail(
                classification="CODE ISSUE",
                details="The test assertion is wrong",
            ),
        )
        assert analysis.test_name == "test_example"
        assert analysis.error == "AssertionError: Expected True, got False"
        assert analysis.analysis.classification == "CODE ISSUE"

    def test_failure_analysis_with_full_detail(self) -> None:
        """Test FailureAnalysis with full AnalysisDetail content."""
        analysis = FailureAnalysis(
            test_name="test_login",
            error="HTTP 500 Internal Server Error",
            analysis=AnalysisDetail(
                classification="PRODUCT BUG",
                affected_tests=["test_login"],
                details="The authentication service is failing with a 500 error.",
                product_bug_report=ProductBugReport(
                    title="Authentication fails with valid credentials",
                    severity="high",
                    component="auth",
                    description="Users cannot log in",
                    evidence="HTTP 500 response",
                ),
            ),
        )
        assert analysis.test_name == "test_login"
        assert analysis.analysis.classification == "PRODUCT BUG"
        assert analysis.analysis.product_bug_report
        assert (
            analysis.analysis.product_bug_report.title
            == "Authentication fails with valid credentials"
        )

    def test_failure_analysis_required_fields(self) -> None:
        """Test that all required fields must be provided."""
        with pytest.raises(ValidationError):
            FailureAnalysis(
                test_name="test_example",
                # missing error and analysis
            )

        with pytest.raises(ValidationError):
            FailureAnalysis(
                test_name="test_example",
                error="Error message",
                # missing analysis
            )


class TestAnalysisResult:
    """Tests for the AnalysisResult model."""

    def test_analysis_result_creation(self) -> None:
        """Test creating a valid AnalysisResult."""
        result = AnalysisResult(
            job_id="job-123",
            jenkins_url="https://jenkins.example.com/job/test/123/",
            status="completed",
            summary="Analysis complete",
            failures=[],
        )
        assert result.job_id == "job-123"
        assert result.status == "completed"
        assert result.failures == []

    def test_analysis_result_with_failures(
        self, sample_failure_analysis: FailureAnalysis
    ) -> None:
        """Test AnalysisResult with failure list."""
        result = AnalysisResult(
            job_id="job-123",
            jenkins_url="https://jenkins.example.com/job/test/123/",
            status="completed",
            summary="1 failure found",
            failures=[sample_failure_analysis],
        )
        assert len(result.failures) == 1
        assert result.failures[0].test_name == sample_failure_analysis.test_name

    @pytest.mark.parametrize("status", ["pending", "running", "completed", "failed"])
    def test_analysis_result_valid_statuses(self, status: str) -> None:
        """Test that valid status values are accepted."""
        result = AnalysisResult(
            job_id="job-123",
            jenkins_url="https://jenkins.example.com/job/test/123/",
            status=status,
            summary="Summary",
        )
        assert result.status == status

    def test_analysis_result_invalid_status(self) -> None:
        """Test that invalid status raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            AnalysisResult(
                job_id="job-123",
                jenkins_url="https://jenkins.example.com/job/test/123/",
                status="invalid",
                summary="Summary",
            )
        errors = exc_info.value.errors()
        assert any("status" in str(e) for e in errors)

    def test_analysis_result_default_failures(self) -> None:
        """Test that failures defaults to empty list."""
        result = AnalysisResult(
            job_id="job-123",
            jenkins_url="https://jenkins.example.com/job/test/123/",
            status="completed",
            summary="Summary",
        )
        assert result.failures == []


class TestJobStatus:
    """Tests for the JobStatus model."""

    def test_job_status_creation(self) -> None:
        """Test creating a valid JobStatus."""
        now = datetime.now(tz=UTC)
        status = JobStatus(
            job_id="job-123",
            status="running",
            created_at=now,
        )
        assert status.job_id == "job-123"
        assert status.status == "running"
        assert status.created_at == now

    @pytest.mark.parametrize(
        "status_val", ["pending", "running", "completed", "failed"]
    )
    def test_job_status_valid_statuses(self, status_val: str) -> None:
        """Test that valid status values are accepted."""
        status = JobStatus(
            job_id="job-123",
            status=status_val,
            created_at=datetime.now(tz=UTC),
        )
        assert status.status == status_val

    def test_job_status_invalid_status(self) -> None:
        """Test that invalid status raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            JobStatus(
                job_id="job-123",
                status="invalid",
                created_at=datetime.now(tz=UTC),
            )
        errors = exc_info.value.errors()
        assert any("status" in str(e) for e in errors)


class TestJiraMatch:
    """Tests for the JiraMatch model."""

    def test_creation_with_required_fields(self) -> None:
        """Test creating with only required fields."""
        match = JiraMatch(key="PROJ-123", summary="Bug title")
        assert match.key == "PROJ-123"
        assert match.summary == "Bug title"
        assert match.status == ""
        assert match.priority == ""
        assert match.url == ""
        assert match.score == 0.0

    def test_creation_with_all_fields(self) -> None:
        """Test creating with all fields."""
        match = JiraMatch(
            key="PROJ-456",
            summary="Login fails",
            status="Open",
            priority="High",
            url="https://jira.example.com/browse/PROJ-456",
            score=0.85,
        )
        assert match.key == "PROJ-456"
        assert match.status == "Open"
        assert match.score == 0.85


class TestProductBugReportJiraFields:
    """Tests for Jira-related fields on ProductBugReport."""

    def test_defaults_to_empty_lists(self) -> None:
        """Jira fields default to empty lists for backward compatibility."""
        report = ProductBugReport()
        assert report.jira_search_keywords == []
        assert report.jira_matches == []

    def test_with_search_keywords(self) -> None:
        """Test creating with search keywords."""
        report = ProductBugReport(
            title="Bug",
            jira_search_keywords=["login", "auth"],
        )
        assert report.jira_search_keywords == ["login", "auth"]

    def test_with_jira_matches(self) -> None:
        """Test creating with Jira matches."""
        matches = [
            JiraMatch(key="PROJ-1", summary="Match 1"),
            JiraMatch(key="PROJ-2", summary="Match 2"),
        ]
        report = ProductBugReport(
            title="Bug",
            jira_matches=matches,
        )
        assert len(report.jira_matches) == 2
        assert report.jira_matches[0].key == "PROJ-1"

    def test_serialization_includes_jira_fields(self) -> None:
        """Test that Jira fields are included in serialization."""
        report = ProductBugReport(
            title="Bug",
            jira_search_keywords=["kw1"],
            jira_matches=[JiraMatch(key="PROJ-1", summary="Match")],
        )
        data = report.model_dump()
        assert "jira_search_keywords" in data
        assert "jira_matches" in data
        assert len(data["jira_matches"]) == 1


class TestPreviewIssueRequest:
    """Tests for the PreviewIssueRequest model."""

    def test_valid_request(self) -> None:
        """Test creating a valid PreviewIssueRequest."""
        req = PreviewIssueRequest(test_name="tests.TestFoo.test_bar")
        assert req.test_name == "tests.TestFoo.test_bar"
        assert req.child_job_name == ""
        assert req.child_build_number == 0

    def test_child_job_name_with_zero_build_number_allowed(self) -> None:
        """Test that child_job_name with build_number=0 is allowed (match any build)."""
        req = PreviewIssueRequest(
            test_name="tests.TestFoo.test_bar",
            child_job_name="child-job",
            child_build_number=0,
        )
        assert req.child_job_name == "child-job"
        assert req.child_build_number == 0


class TestCreateIssueRequest:
    """Tests for the CreateIssueRequest model."""

    def test_valid_request(self) -> None:
        """Test creating a valid CreateIssueRequest."""
        req = CreateIssueRequest(
            test_name="tests.TestFoo.test_bar",
            title="Bug: login fails",
            body="## Details\nLogin returns 500",
        )
        assert req.title == "Bug: login fails"
        assert req.body == "## Details\nLogin returns 500"

    def test_title_required(self) -> None:
        """Test that empty title is rejected."""
        with pytest.raises(ValueError):
            CreateIssueRequest(
                test_name="tests.TestFoo.test_bar",
                title="",
                body="some body",
            )

    def test_whitespace_only_title_rejected(self) -> None:
        """Test that whitespace-only title is rejected."""
        with pytest.raises(ValueError):
            CreateIssueRequest(
                test_name="tests.TestFoo.test_bar",
                title="   ",
                body="some body",
            )


class TestOverrideClassificationRequest:
    """Tests for the OverrideClassificationRequest model."""

    def test_valid_code_issue(self) -> None:
        """Test CODE ISSUE classification."""
        req = OverrideClassificationRequest(
            test_name="tests.TestFoo.test_bar",
            classification="CODE ISSUE",
        )
        assert req.classification == "CODE ISSUE"

    def test_valid_product_bug(self) -> None:
        """Test PRODUCT BUG classification."""
        req = OverrideClassificationRequest(
            test_name="tests.TestFoo.test_bar",
            classification="PRODUCT BUG",
        )
        assert req.classification == "PRODUCT BUG"

    def test_invalid_classification(self) -> None:
        """Test that invalid classification is rejected."""
        with pytest.raises(ValueError):
            OverrideClassificationRequest(
                test_name="tests.TestFoo.test_bar",
                classification="UNKNOWN",
            )


class TestSimilarIssue:
    """Tests for the SimilarIssue model."""

    def test_defaults(self) -> None:
        """Test default values."""
        issue = SimilarIssue()
        assert issue.number is None
        assert issue.key == ""
        assert issue.title == ""
        assert issue.url == ""
        assert issue.status == ""

    def test_github_style(self) -> None:
        """Test GitHub-style similar issue."""
        issue = SimilarIssue(
            number=42,
            title="Login fails",
            url="https://github.com/org/repo/issues/42",
            status="open",
        )
        assert issue.number == 42
        assert issue.title == "Login fails"

    def test_jira_style(self) -> None:
        """Test Jira-style similar issue."""
        issue = SimilarIssue(
            key="PROJ-123",
            title="DNS timeout",
            url="https://jira.example.com/browse/PROJ-123",
            status="Open",
        )
        assert issue.key == "PROJ-123"


class TestPreviewIssueResponse:
    """Tests for the PreviewIssueResponse model."""

    def test_creation(self) -> None:
        """Test creating a PreviewIssueResponse."""
        resp = PreviewIssueResponse(
            title="Bug title",
            body="## Details",
            similar_issues=[SimilarIssue(number=1, title="Similar")],
        )
        assert resp.title == "Bug title"
        assert len(resp.similar_issues) == 1

    def test_empty_similar_issues(self) -> None:
        """Test that similar_issues defaults to empty list."""
        resp = PreviewIssueResponse(title="Bug", body="Details")
        assert resp.similar_issues == []


class TestCreateIssueResponse:
    """Tests for the CreateIssueResponse model."""

    def test_creation(self) -> None:
        """Test creating a CreateIssueResponse."""
        resp = CreateIssueResponse(
            url="https://github.com/org/repo/issues/99",
            title="Bug fix",
            comment_id=42,
        )
        assert resp.url == "https://github.com/org/repo/issues/99"
        assert resp.key == ""
        assert resp.comment_id == 42

    def test_jira_response(self) -> None:
        """Test Jira-style CreateIssueResponse."""
        resp = CreateIssueResponse(
            url="https://jira.example.com/browse/PROJ-456",
            key="PROJ-456",
            title="DNS timeout",
        )
        assert resp.key == "PROJ-456"
        assert resp.comment_id == 0

    def test_number_field_exists(self) -> None:
        """Finding 3: CreateIssueResponse should have a number field."""
        resp = CreateIssueResponse(
            url="https://github.com/org/repo/issues/99",
            title="Bug fix",
            number=99,
        )
        assert resp.number == 99

    def test_number_field_defaults_to_zero(self) -> None:
        """Finding 3: number field should default to 0."""
        resp = CreateIssueResponse(
            url="https://github.com/org/repo/issues/99",
            title="Bug fix",
        )
        assert resp.number == 0


class TestAiConfigEntry:
    """Tests for the AiConfigEntry model."""

    def test_valid_entry(self) -> None:
        """Test creating a valid AiConfigEntry."""
        entry = AiConfigEntry(ai_provider="claude", ai_model="opus")
        assert entry.ai_provider == "claude"
        assert entry.ai_model == "opus"

    @pytest.mark.parametrize(
        "provider",
        ["claude", "gemini", "openai"],
    )
    def test_valid_providers(self, provider: str) -> None:
        """Test all valid AI providers are accepted."""
        entry = AiConfigEntry(ai_provider=provider, ai_model="model-1")
        assert entry.ai_provider == provider

    def test_provider_normalizes_case_and_whitespace(self) -> None:
        entry = AiConfigEntry(ai_provider="  OpenAI  ", ai_model="model-1")
        assert entry.ai_provider == "openai"

    def test_catalog_provider_is_retained_for_sidecar_validation(self) -> None:
        """Provider/model membership is validated against the live sidecar catalog."""
        entry = AiConfigEntry(ai_provider="openai", ai_model="gpt4")
        assert entry.ai_provider == "openai"

    def test_empty_model_rejected(self) -> None:
        """Test that empty ai_model string is rejected (min_length=1)."""
        with pytest.raises(ValidationError):
            AiConfigEntry(ai_provider="claude", ai_model="")

    def test_whitespace_only_model_rejected(self) -> None:
        """Test that whitespace-only ai_model is rejected after stripping."""
        with pytest.raises(ValidationError):
            AiConfigEntry(ai_provider="claude", ai_model="   ")

    def test_model_with_surrounding_whitespace_stripped(self) -> None:
        """Test that ai_model is stripped of surrounding whitespace."""
        entry = AiConfigEntry(ai_provider="claude", ai_model="  opus  ")
        assert entry.ai_model == "opus"


class TestPeerRound:
    """Tests for the PeerRound model."""

    def test_creation(self) -> None:
        """Test creating a valid PeerRound."""
        r = PeerRound(
            round=1,
            ai_provider="claude",
            ai_model="opus",
            role="orchestrator",
            classification="CODE ISSUE",
            details="test",
        )
        assert r.round == 1
        assert r.role == "orchestrator"
        assert r.agrees_with_orchestrator is None

    def test_peer_role(self) -> None:
        """Test PeerRound with peer role and agreement set."""
        r = PeerRound(
            round=2,
            ai_provider="gemini",
            ai_model="pro",
            role="peer",
            classification="PRODUCT BUG",
            details="disagree",
            agrees_with_orchestrator=False,
        )
        assert r.role == "peer"
        assert r.agrees_with_orchestrator is False

    def test_invalid_role(self) -> None:
        """Test that invalid role is rejected."""
        with pytest.raises(ValidationError):
            PeerRound(
                round=1,
                ai_provider="claude",
                ai_model="opus",
                role="observer",
                classification="CODE ISSUE",
                details="test",
            )

    def test_diagnostics_default_to_none_on_legacy_rows(self) -> None:
        """#569: a stored round written before these fields deserializes cleanly."""
        legacy = {
            "round": 1,
            "ai_provider": "claude",
            "ai_model": "opus",
            "role": "peer",
            "classification": "",
            "details": "old row",
            "agrees_with_orchestrator": None,
        }
        r = PeerRound.model_validate(legacy)
        assert r.error is None
        assert r.warning is None

    def test_diagnostics_round_trip(self) -> None:
        r = PeerRound(
            round=1,
            ai_provider="gemini",
            ai_model="pro",
            role="peer",
            classification="CODE ISSUE",
            details="reasoning",
            agrees_with_orchestrator=True,
            error=None,
            warning="503 Service Unavailable",
        )
        dumped = r.model_dump()
        assert dumped["warning"] == "503 Service Unavailable"
        assert dumped["error"] is None
        assert PeerRound.model_validate(dumped) == r


class TestPeerDebate:
    """Tests for the PeerDebate model."""

    def test_creation(self) -> None:
        """Test creating a valid PeerDebate."""
        d = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[{"ai_provider": "claude", "ai_model": "opus"}],
            rounds=[],
        )
        assert d.consensus_reached is True
        assert d.rounds_used == 1
        assert d.max_rounds == 3
        assert len(d.ai_configs) == 1

    def test_each_debate_execution_gets_its_own_id(self) -> None:
        """Independent debates differ by id; one execution shared across failures does not."""
        first = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[],
            rounds=[],
        )
        second = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[],
            rounds=[],
        )
        assert first.debate_id
        assert first.debate_id != second.debate_id
        # siblings share the instance, so the serialized id is identical for them
        assert first.model_dump(mode="json")["debate_id"] == first.debate_id

    def test_ai_configs_are_ai_config_entry_instances(self) -> None:
        """Test that ai_configs items are coerced to AiConfigEntry instances."""
        d = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[{"ai_provider": "claude", "ai_model": "opus"}],
            rounds=[],
        )
        assert isinstance(d.ai_configs[0], AiConfigEntry)
        assert d.ai_configs[0].ai_provider == "claude"
        assert d.ai_configs[0].ai_model == "opus"

    def test_ai_configs_retain_catalog_provider_for_sidecar_validation(self) -> None:
        """Peer config provider/model membership is checked against the sidecar catalog."""
        debate = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[{"ai_provider": "openai", "ai_model": "gpt4"}],
            rounds=[],
        )
        assert debate.ai_configs[0].ai_provider == "openai"

    def test_ai_configs_reject_empty_model(self) -> None:
        """Test that ai_configs rejects empty ai_model."""
        with pytest.raises(ValidationError):
            PeerDebate(
                consensus_reached=True,
                rounds_used=1,
                max_rounds=3,
                ai_configs=[{"ai_provider": "claude", "ai_model": ""}],
                rounds=[],
            )

    def test_ai_configs_accept_model_instances(self) -> None:
        """Test that ai_configs accepts AiConfigEntry instances directly."""
        entry = AiConfigEntry(ai_provider="gemini", ai_model="pro")
        d = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[entry],
            rounds=[],
        )
        assert d.ai_configs[0] is entry

    def test_ai_configs_extra_fields_ignored(self) -> None:
        """Test that extra fields in ai_configs dicts are silently ignored.

        The peer_analysis module passes dicts with a 'role' key that
        AiConfigEntry does not define. Pydantic v2 ignores extra fields
        by default, so this should work without error.
        """
        d = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[
                {"ai_provider": "claude", "ai_model": "opus", "role": "orchestrator"},
                {"ai_provider": "gemini", "ai_model": "pro", "role": "peer"},
            ],
            rounds=[],
        )
        assert len(d.ai_configs) == 2
        assert d.ai_configs[0].ai_provider == "claude"
        assert d.ai_configs[1].ai_provider == "gemini"

    def test_with_rounds(self) -> None:
        """Test PeerDebate with actual rounds."""
        r = PeerRound(
            round=1,
            ai_provider="claude",
            ai_model="opus",
            role="orchestrator",
            classification="CODE ISSUE",
            details="root cause",
        )
        d = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[],
            rounds=[r],
        )
        assert len(d.rounds) == 1
        assert d.rounds[0].classification == "CODE ISSUE"


class TestFailureAnalysisPeerDebate:
    """Tests for peer_debate field on FailureAnalysis."""

    def test_peer_debate_none_by_default(self) -> None:
        """Test that peer_debate is None when not provided."""
        fa = FailureAnalysis(
            test_name="t",
            error="e",
            analysis=AnalysisDetail(details="d"),
            error_signature="sig",
        )
        data = fa.model_dump(mode="json")
        assert data.get("peer_debate") is None

    def test_with_peer_debate(self) -> None:
        """Test FailureAnalysis with a peer debate attached."""
        debate = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[],
            rounds=[],
        )
        fa = FailureAnalysis(
            test_name="t",
            error="e",
            analysis=AnalysisDetail(details="d"),
            error_signature="sig",
            peer_debate=debate,
        )
        data = fa.model_dump(mode="json")
        assert data["peer_debate"]["consensus_reached"] is True


class TestAdditionalRepo:
    """Tests for AdditionalRepo model."""

    def test_valid_additional_repo(self) -> None:
        repo = AdditionalRepo(name="infra", url="https://github.com/org/infra")
        assert repo.name == "infra"
        assert str(repo.url) == "https://github.com/org/infra"

    def test_blank_name_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AdditionalRepo(name="  ", url="https://github.com/org/infra")

    def test_empty_name_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AdditionalRepo(name="", url="https://github.com/org/infra")

    def test_invalid_url_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AdditionalRepo(name="infra", url="not-a-url")

    def test_name_stripped(self) -> None:
        repo = AdditionalRepo(name="  infra  ", url="https://github.com/org/infra")
        assert repo.name == "infra"

    def test_path_traversal_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AdditionalRepo(name="../evil", url="https://github.com/org/repo")

    def test_slash_in_name_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AdditionalRepo(name="foo/bar", url="https://github.com/org/repo")

    def test_backslash_in_name_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AdditionalRepo(name="foo\\bar", url="https://github.com/org/repo")

    def test_dot_prefixed_name_rejected(self) -> None:
        """Dot-prefixed names like '.hidden' must be rejected."""
        with pytest.raises(ValidationError):
            AdditionalRepo(name=".hidden", url="https://github.com/org/repo")

    def test_dot_name_rejected(self) -> None:
        """Single dot '.' name must be rejected."""
        with pytest.raises(ValidationError):
            AdditionalRepo(name=".", url="https://github.com/org/repo")

    def test_dotgit_name_rejected(self) -> None:
        """'.git' name must be rejected."""
        with pytest.raises(ValidationError):
            AdditionalRepo(name=".git", url="https://github.com/org/repo")

    def test_reserved_name_rejected(self) -> None:
        """Reserved name 'build-artifacts' must be rejected."""
        with pytest.raises(ValidationError):
            AdditionalRepo(name="build-artifacts", url="https://github.com/org/repo")

    def test_ref_whitespace_stripped(self) -> None:
        """Leading/trailing whitespace in ref is stripped."""
        repo = AdditionalRepo(
            name="infra", url="https://github.com/org/infra", ref="  main  "
        )
        assert repo.ref == "main"

    def test_ref_whitespace_only_becomes_empty(self) -> None:
        """Whitespace-only ref is stripped to empty string."""
        repo = AdditionalRepo(
            name="infra", url="https://github.com/org/infra", ref="   "
        )
        assert repo.ref == ""

    def test_token_optional(self) -> None:
        """Token defaults to None when not provided."""
        repo = AdditionalRepo(name="infra", url="https://github.com/org/infra")
        assert repo.token is None

    def test_token_accepted(self) -> None:
        """Token field accepts a string value."""
        repo = AdditionalRepo(
            name="infra",
            url="https://github.com/org/infra",
            token="tok",
        )
        assert repo.token == "tok"

    def test_token_none_explicit(self) -> None:
        """Explicitly passing None for token is accepted."""
        repo = AdditionalRepo(
            name="infra", url="https://github.com/org/infra", token=None
        )
        assert repo.token is None

    def test_backward_compat_no_token(self) -> None:
        """AdditionalRepo created without token field is backward compatible."""
        data = {"name": "infra", "url": "https://github.com/org/infra"}
        repo = AdditionalRepo(**data)
        assert repo.token is None
        dumped = repo.model_dump(mode="json")
        assert "token" in dumped
        assert dumped["token"] is None


class TestAdditionalReposDuplicateNames:
    """Tests for duplicate name rejection in additional_repos."""

    def test_duplicate_names_rejected(self) -> None:
        """Duplicate additional repo names are rejected by validation."""
        with pytest.raises(ValidationError):
            AnalyzeRequest(
                job_name="test",
                build_number=1,
                additional_repos=[
                    {"name": "infra", "url": "https://github.com/org/infra"},
                    {"name": "infra", "url": "https://github.com/org/other"},
                ],
            )

    def test_unique_names_accepted(self) -> None:
        """Distinct additional repo names pass validation."""
        request = AnalyzeRequest(
            job_name="test",
            build_number=1,
            additional_repos=[
                {"name": "infra", "url": "https://github.com/org/infra"},
                {"name": "product", "url": "https://github.com/org/product"},
            ],
        )
        assert len(request.additional_repos) == 2

    @pytest.mark.parametrize("request_type", [AnalyzeRequest, ReAnalyzeRequest])
    def test_thirteen_repos_accepted(self, request_type: type) -> None:
        repos = [
            {"name": f"repo{i}", "url": f"https://example.com/repo{i}"}
            for i in range(13)
        ]
        request = request_type(job_name="test", build_number=1, additional_repos=repos)
        assert [repo.name for repo in request.additional_repos] == [
            repo["name"] for repo in repos
        ]

    def test_none_additional_repos_accepted(self) -> None:
        """None value for additional_repos passes validation."""
        request = AnalyzeRequest(job_name="test", build_number=1, additional_repos=None)
        assert request.additional_repos is None

    def test_empty_list_accepted(self) -> None:
        """Empty list for additional_repos passes validation."""
        request = AnalyzeRequest(job_name="test", build_number=1, additional_repos=[])
        assert request.additional_repos == []


class TestAdditionalReposOnRequest:
    """Tests for additional_repos field on BaseAnalysisRequest."""

    def test_additional_repos_default_none(self) -> None:
        request = AnalyzeRequest(job_name="test", build_number=1)
        assert request.additional_repos is None

    def test_additional_repos_with_valid_entries(self) -> None:
        request = AnalyzeRequest(
            job_name="test",
            build_number=1,
            additional_repos=[
                {"name": "infra", "url": "https://github.com/org/infra"},
                {"name": "product", "url": "https://github.com/org/product"},
            ],
        )
        assert request.additional_repos is not None
        assert len(request.additional_repos) == 2
        assert request.additional_repos[0].name == "infra"

    def test_additional_repos_empty_list(self) -> None:
        request = AnalyzeRequest(job_name="test", build_number=1, additional_repos=[])
        assert request.additional_repos == []


class TestBaseAnalysisRequestLabels:
    """Tests for labels field and legacy metadata_labels alias."""

    def test_metadata_labels_alias_migrated(self) -> None:
        """Legacy ``metadata_labels`` key is accepted and mapped to ``labels``."""
        req = UnifiedAnalyzeRequest(
            type="jenkins",
            jenkins_url="http://j",
            job_name="j",
            build_number="1",
            metadata_labels=["a", "b"],
        )
        assert req.labels == ["a", "b"]


class TestBaseAnalysisRequestPeerFields:
    """Tests for peer analysis fields on BaseAnalysisRequest."""

    def test_no_peers_by_default(self) -> None:
        """Test that peer_ai_configs is None by default."""
        req = AnalyzeRequest(job_name="j", build_number=1)
        assert req.peer_ai_configs is None

    def test_default_max_rounds(self) -> None:
        """Test that peer_analysis_max_rounds defaults to 3."""
        req = AnalyzeRequest(job_name="j", build_number=1)
        assert req.peer_analysis_max_rounds == 3

    def test_with_peers(self) -> None:
        """Test AnalyzeRequest with peer AI configs."""
        req = AnalyzeRequest(
            job_name="j",
            build_number=1,
            peer_ai_configs=[
                AiConfigEntry(ai_provider="openai", ai_model="gpt-5.4"),
                AiConfigEntry(ai_provider="gemini", ai_model="gemini-2.5-pro"),
            ],
        )
        assert req.peer_ai_configs is not None
        assert len(req.peer_ai_configs) == 2
        assert req.peer_ai_configs[0].ai_provider == "openai"

    def test_max_rounds_lower_bound(self) -> None:
        """Test that peer_analysis_max_rounds rejects 0."""
        with pytest.raises(ValidationError):
            AnalyzeRequest(job_name="j", build_number=1, peer_analysis_max_rounds=0)

    def test_max_rounds_upper_bound(self) -> None:
        """Test that peer_analysis_max_rounds rejects 11."""
        with pytest.raises(ValidationError):
            AnalyzeRequest(job_name="j", build_number=1, peer_analysis_max_rounds=11)

    def test_max_rounds_valid_bounds(self) -> None:
        """Test that peer_analysis_max_rounds accepts 1 and 10."""
        req1 = AnalyzeRequest(job_name="j", build_number=1, peer_analysis_max_rounds=1)
        assert req1.peer_analysis_max_rounds == 1
        req10 = AnalyzeRequest(
            job_name="j", build_number=1, peer_analysis_max_rounds=10
        )
        assert req10.peer_analysis_max_rounds == 10


class TestFailureAnalysisUUID:
    """Tests for the UUID field on FailureAnalysis."""

    def test_failure_has_uuid(self) -> None:
        """FailureAnalysis should have an auto-generated UUID."""
        fa = FailureAnalysis(
            test_name="test_x",
            error="err",
            analysis=AnalysisDetail(classification="CODE ISSUE"),
        )
        assert fa.id
        assert len(fa.id) == 36  # UUID format

    def test_failure_uuid_unique(self) -> None:
        """Two FailureAnalysis instances should have different UUIDs."""
        fa1 = FailureAnalysis(
            test_name="test_a",
            error="err",
            analysis=AnalysisDetail(),
        )
        fa2 = FailureAnalysis(
            test_name="test_b",
            error="err",
            analysis=AnalysisDetail(),
        )
        assert fa1.id != fa2.id

    def test_failure_uuid_preserved_from_json(self) -> None:
        """UUID should survive JSON round-trip."""
        fa = FailureAnalysis(
            test_name="test_x",
            error="err",
            analysis=AnalysisDetail(),
        )
        data = fa.model_dump(mode="json")
        fa2 = FailureAnalysis.model_validate(data)
        assert fa2.id == fa.id


class TestChildJobAnalysisUUID:
    """Tests for the UUID field on ChildJobAnalysis."""

    def test_child_has_uuid(self) -> None:
        """ChildJobAnalysis should have an auto-generated UUID."""
        cja = ChildJobAnalysis(job_name="child-1", build_number=1)
        assert cja.id
        assert len(cja.id) == 36

    def test_child_uuid_unique(self) -> None:
        """Two ChildJobAnalysis instances should have different UUIDs."""
        c1 = ChildJobAnalysis(job_name="a", build_number=1)
        c2 = ChildJobAnalysis(job_name="b", build_number=2)
        assert c1.id != c2.id


class TestNormalizeStringList:
    """Tests for the shared _normalize_string_list helper."""

    def test_strips_and_deduplicates(self):
        from rootcoz.models import _normalize_string_list

        result = _normalize_string_list(["  a ", "b", " a", "c"])
        assert result == ["a", "b", "c"]

    def test_lowercase_mode(self):
        from rootcoz.models import _normalize_string_list

        result = _normalize_string_list(["Foo", "BAR", "foo"], lowercase=True)
        assert result == ["foo", "bar"]

    def test_blocked_values(self):
        from rootcoz.models import _normalize_string_list

        result = _normalize_string_list(
            ["ok", "blocked", "fine"],
            blocked=frozenset({"blocked"}),
        )
        assert result == ["ok", "fine"]

    def test_lowercase_with_blocked(self):
        from rootcoz.models import _normalize_string_list

        result = _normalize_string_list(
            ["Re-Analyze", "good"],
            lowercase=True,
            blocked=frozenset({"re-analyze"}),
        )
        assert result == ["good"]

    def test_non_list_raises(self):
        import pytest

        from rootcoz.models import _normalize_string_list

        with pytest.raises(TypeError, match="items must be a list"):
            _normalize_string_list("not-a-list")

    def test_non_string_items_skipped(self):
        from rootcoz.models import _normalize_string_list

        result = _normalize_string_list(["a", 42, None, "b"])
        assert result == ["a", "b"]

    def test_blanks_removed(self):
        from rootcoz.models import _normalize_string_list

        result = _normalize_string_list(["", "  ", "a", ""])
        assert result == ["a"]

    def test_preserves_case_by_default(self):
        from rootcoz.models import _normalize_string_list

        result = _normalize_string_list(["Nightly", "CNV", "nightly"])
        assert result == ["Nightly", "CNV", "nightly"]

    def test_custom_field_name_in_error(self):
        import pytest

        from rootcoz.models import _normalize_string_list

        with pytest.raises(TypeError, match="my_field must be a list"):
            _normalize_string_list("bad", field_name="my_field")


class TestProductBugReportGithubMatches:
    """Tests for the GitHub duplicate matches field (#501)."""

    def test_defaults_to_empty_list(self) -> None:
        assert ProductBugReport().github_matches == []

    def test_roundtrips_through_json(self) -> None:
        report = ProductBugReport(
            title="Bug",
            jira_search_keywords=["login 500"],
            github_matches=[
                SimilarIssue(
                    number=42,
                    title="Login fails",
                    url="https://github.com/org/repo/issues/42",
                    status="open",
                )
            ],
        )
        data = report.model_dump(mode="json")
        assert data["github_matches"][0]["number"] == 42
        assert ProductBugReport.model_validate(data).github_matches[0].title == (
            "Login fails"
        )

    def test_does_not_collide_with_tests_repo_matches(self) -> None:
        report = ProductBugReport(
            github_matches=[SimilarIssue(number=1, url="https://github.com/o/r/1")]
        )
        fix = CodeFix(
            tests_repo_matches=[SimilarIssue(number=2, url="https://github.com/o/r/2")]
        )
        assert [m.number for m in report.github_matches] == [1]
        assert [m.number for m in fix.tests_repo_matches] == [2]


class TestPushEndpointModels:
    """Tests for Web Push endpoint URL validation on push models (#599)."""

    @pytest.mark.parametrize(
        "endpoint",
        [
            "https://fcm.googleapis.com/fcm/send/abc123",
            "https://updates.push.services.mozilla.com/wpush/v2/abc123",
            "https://web.push.apple.com/QAbc123",
        ],
    )
    def test_accepts_public_https_push_endpoints(self, endpoint: str) -> None:
        sub = PushSubscriptionRequest(
            endpoint=endpoint,
            p256dh_key="p256dh-test",  # pragma: allowlist secret  # gitleaks:allow
            auth_key="auth-test",  # pragma: allowlist secret  # gitleaks:allow
        )
        assert sub.endpoint == endpoint
        assert UnsubscribeRequest(endpoint=endpoint).endpoint == endpoint

    @pytest.mark.parametrize(
        "endpoint",
        [
            "http://fcm.googleapis.com/fcm/send/abc123",
            "https://127.0.0.1/push",
            "https://[::1]/push",
            "https://169.254.169.254/latest/meta-data",
            "https://10.0.0.1/internal",
            "https://192.168.1.1/internal",
            "https://user:pass@fcm.googleapis.com/push",  # pragma: allowlist secret
            "https://localhost/push",
            "https://printer.local/push",
            "https://metadata.google.internal/computeMetadata",
        ],
    )
    def test_rejects_non_public_or_invalid_push_endpoints(self, endpoint: str) -> None:
        with pytest.raises(ValidationError):
            PushSubscriptionRequest(
                endpoint=endpoint,
                p256dh_key="p256dh-test",  # pragma: allowlist secret  # gitleaks:allow
                auth_key="auth-test",  # pragma: allowlist secret  # gitleaks:allow
            )

    def test_unsubscribe_allows_legacy_https_endpoints_but_rejects_http(self) -> None:
        assert (
            UnsubscribeRequest(endpoint="https://127.0.0.1/legacy").endpoint
            == "https://127.0.0.1/legacy"
        )
        assert (
            UnsubscribeRequest(endpoint="https://localhost/legacy").endpoint
            == "https://localhost/legacy"
        )
        with pytest.raises(ValidationError):
            UnsubscribeRequest(endpoint="http://fcm.googleapis.com/fcm/send/abc123")


_VALID_EXPLICIT_JOB_NAMES = [
    "qe-ui-check-submit",
    "TestSuite",
    "com.example.MyTestSuite",
    "Kubernetes e2e suite",
    "ocp-4.17_tier1:storage",
    "unit-tests (py3.12)",
    "suite+extra",
    "a" * 500,
]

_HOSTILE_EXPLICIT_JOB_NAMES = [
    "",
    "   ",
    "../etc/passwd",
    "foo/bar",
    "foo\\bar",
    "foo..bar",
    ".",
    "..",
    ".hidden",
    "suite\x00name",
    "suite\nname",
    "suite\r\nname",
    "suite\x1b[31mred",
    "suite\tname",
    "<script>alert(1)</script>",
    "suite; rm -rf /",
    "[user=admin]",
    "$(whoami)",
    "-leading-dash",
    "a" * 501,
]


class TestFileJobNameValidation:
    """Validation tests for optional job_name on type=file requests (#637)."""

    @pytest.mark.parametrize("job_name", _VALID_EXPLICIT_JOB_NAMES)
    def test_valid_file_job_name_accepted(self, job_name: str) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest(
            type="file", raw_xml="<testsuites/>", job_name=f"  {job_name}  "
        )
        assert req.job_name == job_name

    def test_omitted_file_job_name_allowed(self) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest(type="file", raw_xml="<testsuites/>")
        assert req.job_name is None

    @pytest.mark.parametrize("hostile", _HOSTILE_EXPLICIT_JOB_NAMES)
    def test_hostile_file_job_name_rejected(self, hostile: str) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        with pytest.raises(ValidationError):
            UnifiedAnalyzeRequest(
                type="file", raw_xml="<testsuites/>", job_name=hostile
            )

    def test_non_string_job_name_rejected_cleanly(self) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        with pytest.raises(ValidationError):
            UnifiedAnalyzeRequest(
                type="file",
                raw_xml="<testsuites/>",
                job_name=123,  # type: ignore[arg-type]
            )

    def test_jenkins_folder_job_name_still_allowed(self) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest(
            type="jenkins", job_name="folder/my-job", build_number=42
        )
        assert req.job_name == "folder/my-job"


class TestRawJobNameValidation:
    """Validation tests for optional job_name on type=raw requests (#733)."""

    _RAW_FAILURES: ClassVar[list[dict[str, str]]] = [
        {"test_name": "t1", "error_message": "boom"}
    ]

    @pytest.mark.parametrize("job_name", _VALID_EXPLICIT_JOB_NAMES)
    def test_valid_raw_job_name_accepted(self, job_name: str) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest(
            type="raw",
            failures=self._RAW_FAILURES,
            job_name=f"  {job_name}  ",
        )
        assert req.job_name == job_name

    def test_omitted_raw_job_name_allowed(self) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest(type="raw", failures=self._RAW_FAILURES)
        assert req.job_name is None

    @pytest.mark.parametrize("hostile", _HOSTILE_EXPLICIT_JOB_NAMES)
    def test_hostile_raw_job_name_rejected_without_echo(self, hostile: str) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        with pytest.raises(ValidationError) as exc_info:
            UnifiedAnalyzeRequest(
                type="raw",
                failures=self._RAW_FAILURES,
                job_name=hostile,
            )
        msg = exc_info.value.errors()[0]["msg"]
        if len(hostile.strip()) > 2:
            assert hostile.strip() not in msg

    def test_non_string_raw_job_name_rejected_cleanly(self) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        with pytest.raises(ValidationError):
            UnifiedAnalyzeRequest(
                type="raw",
                failures=self._RAW_FAILURES,
                job_name=123,  # type: ignore[arg-type]
            )

    def test_stored_replay_preserves_legacy_raw_job_name(self) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest.model_validate(
            {
                "type": "raw",
                "failures": self._RAW_FAILURES,
                "job_name": "legacy/folder/job",
            },
            context={"stored_replay": True},
        )
        assert req.job_name == "legacy/folder/job"


class TestAnalysisRequestMetadataScalars:
    """Tests for team/tier/version validation on BaseAnalysisRequest (#657)."""

    def test_valid_values_trimmed_and_accepted(self) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest(
            type="raw",
            failures=[{"test_name": "t1", "error_message": "boom"}],
            team="  storage-platform\n",
            tier="\t2\r\n",
            version=" 5.1\n",
        )
        assert req.team == "storage-platform"
        assert req.tier == "2"
        assert req.version == "5.1"

    def test_exact_max_lengths_accepted(self) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest(
            type="raw",
            failures=[{"test_name": "t1", "error_message": "boom"}],
            team="a" * 64,
            tier="b" * 32,
            version="c" * 64,
        )
        assert req.team == "a" * 64
        assert req.tier == "b" * 32
        assert req.version == "c" * 64

    @pytest.mark.parametrize("blank", ["", "   ", " \t "])
    def test_empty_and_whitespace_strings_normalize_to_none(self, blank: str) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        req = UnifiedAnalyzeRequest(
            type="raw",
            failures=[{"test_name": "t1", "error_message": "boom"}],
            team=blank,
            tier=blank,
            version=blank,
        )
        assert req.team is None
        assert req.tier is None
        assert req.version is None

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("team", "a" * 65),
            ("tier", "b" * 33),
            ("version", "c" * 65),
        ],
    )
    def test_over_length_values_rejected(self, field: str, value: str) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        with pytest.raises(ValidationError):
            UnifiedAnalyzeRequest(
                type="raw",
                failures=[{"test_name": "t1", "error_message": "boom"}],
                **{field: value},
            )

    @pytest.mark.parametrize(
        "bad",
        [
            "team\x00name",
            "team\nname",
            "team\rname",
            "team\tname",
            "team\x1b[31m",
            "team\x7f",
            "\x00",
            "\x1f",
        ],
    )
    @pytest.mark.parametrize("field", ["team", "tier", "version"])
    def test_control_characters_rejected_without_echo(
        self, field: str, bad: str
    ) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        with pytest.raises(ValidationError) as exc_info:
            UnifiedAnalyzeRequest(
                type="raw",
                failures=[{"test_name": "t1", "error_message": "boom"}],
                **{field: bad},
            )
        assert "control or non-printable" in str(exc_info.value)

    @pytest.mark.parametrize("field", ["team", "tier", "version"])
    def test_non_string_rejected(self, field: str) -> None:
        from rootcoz.models import UnifiedAnalyzeRequest

        with pytest.raises(ValidationError):
            UnifiedAnalyzeRequest(
                type="raw",
                failures=[{"test_name": "t1", "error_message": "boom"}],
                **{field: 123},  # type: ignore[arg-type]
            )
