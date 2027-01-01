"""Tests for Pydantic model validators and normalization."""

import pytest
from pydantic import ValidationError

from rootcoz.models import (
    AdditionalRepo,
    AiConfigEntry,
    AnalysisDetail,
    AnalyzeRequest,
    ChildJobAnalysis,
    CreateIssueRequest,
    FailureAnalysis,
    PeerDebate,
    PreviewIssueRequest,
    PushSubscriptionRequest,
    ReAnalyzeFailureRequest,
    ReAnalyzeRequest,
    SetTrackedInRequest,
    UnifiedAnalyzeRequest,
    UnsubscribeRequest,
    _normalize_string_list,
)


def _required_fields(model) -> dict:
    """Fields each request model needs besides ``tests_repo_url``."""
    if model is AnalyzeRequest:
        return {"job_name": "j", "build_number": 1}
    if model is UnifiedAnalyzeRequest:
        return {"type": "raw", "failures": [{"test_name": "t"}]}
    return {}


class TestRequestUrlValidation:
    """Tests for URL validators on analysis and tracking request models."""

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
        assert "analysis_repos.0.url" in str(excinfo.value)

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
        for ok in ("http://j", "https://jenkins.example.com:8443"):
            assert (
                UnifiedAnalyzeRequest(
                    type="raw", failures=[{"test_name": "t"}], jenkins_url=ok
                ).jenkins_url
                == ok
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
            "https://x:badport/1",
            "../relative",
        ):
            with pytest.raises(ValidationError) as excinfo:
                SetTrackedInRequest(test_name="t", url=bad)
            assert "url" in str(excinfo.value)


class TestIssueRequestValidators:
    """Tests for custom validators on issue preview and create requests."""

    def test_child_job_fields_cross_validation(self) -> None:
        req = PreviewIssueRequest(
            test_name="tests.TestFoo.test_bar",
            child_job_name="child-job",
            child_build_number=0,
        )
        assert (req.child_job_name, req.child_build_number) == ("child-job", 0)
        with pytest.raises(ValidationError):
            PreviewIssueRequest(
                test_name="tests.TestFoo.test_bar", child_build_number=5
            )

    @pytest.mark.parametrize("bad_title", ["", "   "])
    def test_create_issue_rejects_blank_title(self, bad_title: str) -> None:
        with pytest.raises(ValidationError):
            CreateIssueRequest(
                test_name="tests.TestFoo.test_bar", title=bad_title, body="some body"
            )


class TestAiConfigEntry:
    """Tests for custom provider/model normalization on AiConfigEntry."""

    def test_provider_and_model_normalization(self) -> None:
        entry = AiConfigEntry(ai_provider="  OpenAI  ", ai_model="  opus  ")
        assert (entry.ai_provider, entry.ai_model) == ("openai", "opus")

    @pytest.mark.parametrize("bad_model", ["", "   "])
    def test_blank_model_rejected(self, bad_model: str) -> None:
        with pytest.raises(ValidationError):
            AiConfigEntry(ai_provider="claude", ai_model=bad_model)


class TestPeerDebate:
    """Tests for PeerDebate execution IDs and extra-field tolerance."""

    def test_each_debate_execution_gets_its_own_id(self) -> None:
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
        assert first.debate_id and first.debate_id != second.debate_id
        assert first.model_dump(mode="json")["debate_id"] == first.debate_id

    def test_ai_configs_extra_fields_ignored(self) -> None:
        """peer_analysis passes dicts with 'role', which AiConfigEntry ignores."""
        debate = PeerDebate(
            consensus_reached=True,
            rounds_used=1,
            max_rounds=3,
            ai_configs=[
                {"ai_provider": "claude", "ai_model": "opus", "role": "orchestrator"},
                {"ai_provider": "gemini", "ai_model": "pro", "role": "peer"},
            ],
            rounds=[],
        )
        assert [c.ai_provider for c in debate.ai_configs] == ["claude", "gemini"]


class TestAdditionalRepo:
    """Tests for custom name, ref, and URL validators on AdditionalRepo."""

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            (
                {"name": "  infra  ", "url": "https://github.com/org/infra"},
                ("infra", "", None),
            ),
            (
                {
                    "name": "infra",
                    "url": "https://github.com/org/infra",
                    "ref": "  main  ",
                    "token": "tok",
                },
                ("infra", "main", "tok"),
            ),
            (
                {
                    "name": "infra",
                    "url": "https://github.com/org/infra",
                    "ref": "   ",
                    "token": None,
                },
                ("infra", "", None),
            ),
        ],
    )
    def test_valid_and_normalized_fields(self, kwargs: dict, expected: tuple) -> None:
        repo = AdditionalRepo(**kwargs)
        assert (repo.name, repo.ref, repo.token) == expected

    @pytest.mark.parametrize(
        ("name", "url"),
        [
            ("", "https://github.com/org/infra"),
            ("  ", "https://github.com/org/infra"),
            ("../evil", "https://github.com/org/repo"),
            ("foo/bar", "https://github.com/org/repo"),
            ("foo\\bar", "https://github.com/org/repo"),
            (".hidden", "https://github.com/org/repo"),
            (".", "https://github.com/org/repo"),
            (".git", "https://github.com/org/repo"),
            ("build-artifacts", "https://github.com/org/repo"),
            ("infra", "not-a-url"),
        ],
    )
    def test_invalid_name_or_url_rejected(self, name: str, url: str) -> None:
        with pytest.raises(ValidationError):
            AdditionalRepo(name=name, url=url)


class TestAdditionalReposDuplicateNames:
    """Tests for duplicate name rejection in additional_repos."""

    def test_duplicate_names_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AnalyzeRequest(
                job_name="test",
                build_number=1,
                additional_repos=[
                    {"name": "infra", "url": "https://github.com/org/infra"},
                    {"name": "infra", "url": "https://github.com/org/other"},
                ],
            )

    @pytest.mark.parametrize("request_type", [AnalyzeRequest, ReAnalyzeRequest])
    def test_unique_and_thirteen_repos_accepted(self, request_type: type) -> None:
        repos = [
            {"name": f"repo{i}", "url": f"https://example.com/repo{i}"}
            for i in range(13)
        ]
        request = request_type(job_name="test", build_number=1, additional_repos=repos)
        assert [r.name for r in request.additional_repos] == [r["name"] for r in repos]
        assert (
            request_type(
                job_name="test", build_number=1, additional_repos=[]
            ).additional_repos
            == []
        )


class TestBaseAnalysisRequestLabels:
    """Tests for legacy metadata_labels alias migration."""

    def test_metadata_labels_alias_migrated(self) -> None:
        req = UnifiedAnalyzeRequest(
            type="jenkins",
            jenkins_url="http://j",
            job_name="j",
            build_number="1",
            metadata_labels=["a", "b"],
        )
        assert req.labels == ["a", "b"]


class TestAutoGeneratedUUIDs:
    """Tests for auto-generated unique UUIDs on FailureAnalysis and ChildJobAnalysis."""

    def test_failure_and_child_job_generate_unique_uuids_and_roundtrip(self) -> None:
        fa1 = FailureAnalysis(
            test_name="test_a", error="err", analysis=AnalysisDetail()
        )
        fa2 = FailureAnalysis(
            test_name="test_b", error="err", analysis=AnalysisDetail()
        )
        assert len(fa1.id) == 36 and fa1.id != fa2.id
        assert FailureAnalysis.model_validate(fa1.model_dump(mode="json")).id == fa1.id

        c1 = ChildJobAnalysis(job_name="a", build_number=1)
        c2 = ChildJobAnalysis(job_name="b", build_number=2)
        assert len(c1.id) == 36 and c1.id != c2.id


class TestNormalizeStringList:
    """Tests for the shared _normalize_string_list helper."""

    @pytest.mark.parametrize(
        ("items", "kwargs", "expected"),
        [
            (["  a ", "b", " a", "c"], {}, ["a", "b", "c"]),
            (["Foo", "BAR", "foo"], {"lowercase": True}, ["foo", "bar"]),
            (
                ["ok", "blocked", "fine"],
                {"blocked": frozenset({"blocked"})},
                ["ok", "fine"],
            ),
            (
                ["Re-Analyze", "good"],
                {"lowercase": True, "blocked": frozenset({"re-analyze"})},
                ["good"],
            ),
            (["a", 42, None, "b"], {}, ["a", "b"]),
            (["", "  ", "a", ""], {}, ["a"]),
            (["Nightly", "CNV", "nightly"], {}, ["Nightly", "CNV", "nightly"]),
        ],
    )
    def test_normalization_cases(
        self, items: list, kwargs: dict, expected: list[str]
    ) -> None:
        assert _normalize_string_list(items, **kwargs) == expected

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({}, "items must be a list"),
            ({"field_name": "my_field"}, "my_field must be a list"),
        ],
    )
    def test_non_list_raises_type_error(self, kwargs: dict, match: str) -> None:
        with pytest.raises(TypeError, match=match):
            _normalize_string_list("not-a-list", **kwargs)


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

_EXPLICIT_JOB_NAME_REQUESTS = [
    pytest.param({"type": "file", "raw_xml": "<testsuites/>"}, id="file"),
    pytest.param(
        {"type": "raw", "failures": [{"test_name": "t1", "error_message": "boom"}]},
        id="raw",
    ),
]


class TestExplicitJobNameValidation:
    """Validation tests for optional job_name on type=file (#637) and type=raw (#733)."""

    @pytest.mark.parametrize("base", _EXPLICIT_JOB_NAME_REQUESTS)
    @pytest.mark.parametrize("job_name", _VALID_EXPLICIT_JOB_NAMES)
    def test_valid_explicit_job_name_accepted(self, base: dict, job_name: str) -> None:
        req = UnifiedAnalyzeRequest(**base, job_name=f"  {job_name}  ")
        assert req.job_name == job_name

    @pytest.mark.parametrize("base", _EXPLICIT_JOB_NAME_REQUESTS)
    def test_omitted_explicit_job_name_allowed(self, base: dict) -> None:
        assert UnifiedAnalyzeRequest(**base).job_name is None

    @pytest.mark.parametrize("base", _EXPLICIT_JOB_NAME_REQUESTS)
    @pytest.mark.parametrize("hostile", _HOSTILE_EXPLICIT_JOB_NAMES)
    def test_hostile_explicit_job_name_rejected_without_echo(
        self, base: dict, hostile: str
    ) -> None:
        with pytest.raises(ValidationError) as exc_info:
            UnifiedAnalyzeRequest(**base, job_name=hostile)
        msg = exc_info.value.errors()[0]["msg"]
        if len(hostile.strip()) > 2:
            assert hostile.strip() not in msg

    @pytest.mark.parametrize("base", _EXPLICIT_JOB_NAME_REQUESTS)
    def test_non_string_explicit_job_name_rejected_cleanly(self, base: dict) -> None:
        with pytest.raises(ValidationError):
            UnifiedAnalyzeRequest(**base, job_name=123)  # type: ignore[arg-type]

    def test_jenkins_folder_job_name_still_allowed(self) -> None:
        req = UnifiedAnalyzeRequest(
            type="jenkins", job_name="folder/my-job", build_number=42
        )
        assert req.job_name == "folder/my-job"

    def test_stored_replay_preserves_legacy_raw_job_name(self) -> None:
        req = UnifiedAnalyzeRequest.model_validate(
            {
                "type": "raw",
                "failures": [{"test_name": "t1", "error_message": "boom"}],
                "job_name": "legacy/folder/job",
            },
            context={"stored_replay": True},
        )
        assert req.job_name == "legacy/folder/job"


class TestAnalysisRequestMetadataScalars:
    """Tests for team/tier/version validation on BaseAnalysisRequest (#657)."""

    def test_valid_values_trimmed_and_accepted(self) -> None:
        req = UnifiedAnalyzeRequest(
            type="raw",
            failures=[{"test_name": "t1", "error_message": "boom"}],
            team="  storage-platform\n",
            tier="\t2\r\n",
            version=" 5.1\n",
        )
        assert (req.team, req.tier, req.version) == ("storage-platform", "2", "5.1")

    def test_exact_max_lengths_accepted(self) -> None:
        req = UnifiedAnalyzeRequest(
            type="raw",
            failures=[{"test_name": "t1", "error_message": "boom"}],
            team="a" * 64,
            tier="b" * 32,
            version="c" * 64,
        )
        assert (req.team, req.tier, req.version) == ("a" * 64, "b" * 32, "c" * 64)

    @pytest.mark.parametrize("blank", ["", "   ", " \t "])
    def test_empty_and_whitespace_strings_normalize_to_none(self, blank: str) -> None:
        req = UnifiedAnalyzeRequest(
            type="raw",
            failures=[{"test_name": "t1", "error_message": "boom"}],
            team=blank,
            tier=blank,
            version=blank,
        )
        assert (req.team, req.tier, req.version) == (None, None, None)

    @pytest.mark.parametrize(
        ("field", "value"),
        [("team", "a" * 65), ("tier", "b" * 33), ("version", "c" * 65)],
    )
    def test_over_length_values_rejected(self, field: str, value: str) -> None:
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
        with pytest.raises(ValidationError) as exc_info:
            UnifiedAnalyzeRequest(
                type="raw",
                failures=[{"test_name": "t1", "error_message": "boom"}],
                **{field: bad},
            )
        assert "control or non-printable" in str(exc_info.value)

    @pytest.mark.parametrize("field", ["team", "tier", "version"])
    def test_non_string_rejected(self, field: str) -> None:
        with pytest.raises(ValidationError):
            UnifiedAnalyzeRequest(
                type="raw",
                failures=[{"test_name": "t1", "error_message": "boom"}],
                **{field: 123},  # type: ignore[arg-type]
            )
