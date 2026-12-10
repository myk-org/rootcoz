"""Tests for Issue #759: file/raw build identity, separate display_name/job_name, and Datadog correlation."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from rootcoz import ai_client
from rootcoz.config import Settings
from rootcoz.main import _build_export_context, _reconstruct_from_params
from rootcoz.models import UnifiedAnalyzeRequest
from rootcoz.sources.file_source import FileSource
from rootcoz.sources.raw_source import RawSource
from tests.conftest import admin_login, make_app_client

SAMPLE_XML = (
    '<testsuite name="default-suite" tests="2" failures="1">'
    '<testcase classname="pkg.tests" name="test_pass" time="0.1"/>'
    '<testcase classname="pkg.tests" name="test_fail" time="0.2">'
    '<failure message="AssertionError: expected 200">Traceback...</failure>'
    "</testcase>"
    "</testsuite>"
)

SAMPLE_FAILURES = [
    {
        "test_name": "pkg.tests.test_fail",
        "error_message": "AssertionError: expected 200",
        "stack_trace": "Traceback...",
    }
]


@pytest.fixture
def test_client(temp_db_path: Path):
    """Authenticated admin TestClient backed by a fresh temp DB."""
    ai_client.update_model_catalog(
        [{"provider": "claude", "id": "test-model", "name": "Test Model"}]
    )
    try:
        for client in make_app_client(temp_db_path):
            admin_login(client)
            yield client
    finally:
        ai_client.update_model_catalog([])


class TestFileRawBuildIdentityValidation:
    """Validation rules for build_number and build_url on UnifiedAnalyzeRequest."""

    @pytest.mark.parametrize("source_type", ["file", "raw"])
    def test_accepts_positive_build_number_and_safe_build_url(
        self, source_type: str
    ) -> None:
        kwargs: dict = {
            "type": source_type,
            "name": "cli-suite-8.3.3-ga-direct",
            "job_name": "cli-suite",
            "build_number": 310,
            "build_url": "https://user:pass@ci.example.com/job/cli-suite/310/",  # pragma: allowlist secret
        }
        if source_type == "file":
            kwargs["raw_xml"] = SAMPLE_XML
        else:
            kwargs["failures"] = SAMPLE_FAILURES

        req = UnifiedAnalyzeRequest(**kwargs)
        assert req.name == "cli-suite-8.3.3-ga-direct"
        assert req.job_name == "cli-suite"
        assert req.build_number == 310
        # Embedded credentials must be stripped at the request boundary.
        assert req.build_url == "https://ci.example.com/job/cli-suite/310/"

    @pytest.mark.parametrize("source_type", ["file", "raw"])
    def test_build_url_strips_query_and_fragment_and_enforces_length_cap(
        self, source_type: str
    ) -> None:
        base: dict = {"type": source_type}
        if source_type == "file":
            base["raw_xml"] = SAMPLE_XML
        else:
            base["failures"] = SAMPLE_FAILURES

        req = UnifiedAnalyzeRequest(
            **base,
            build_url="https://user:pass@ci.example.com/job/cli-suite/310/?token=secret#frag",  # pragma: allowlist secret
        )
        assert req.build_url == "https://ci.example.com/job/cli-suite/310/"

        oversized = "https://ci.example.com/" + "a" * 2100
        with pytest.raises(ValidationError, match="2048"):
            UnifiedAnalyzeRequest(**base, build_url=oversized)

    @pytest.mark.parametrize("source_type", ["file", "raw"])
    @pytest.mark.parametrize("bad_build", [0, -1, -99, True, False, 2**53, 2**63])
    def test_rejects_non_positive_or_bool_build_number(
        self, source_type: str, bad_build: object
    ) -> None:
        kwargs: dict = {"type": source_type, "build_number": bad_build}
        if source_type == "file":
            kwargs["raw_xml"] = SAMPLE_XML
        else:
            kwargs["failures"] = SAMPLE_FAILURES

        with pytest.raises(ValidationError):
            UnifiedAnalyzeRequest(**kwargs)

    @pytest.mark.parametrize("source_type", ["file", "raw"])
    @pytest.mark.parametrize(
        "bad_url",
        [
            "javascript:alert(1)",
            "ftp://ci.example.com/build/1",
            "file:///etc/passwd",
            "https://ci.example.com/build/1\nX-Injected: 1",
            "not-a-url",
        ],
    )
    def test_rejects_unsafe_build_url(self, source_type: str, bad_url: str) -> None:
        kwargs: dict = {"type": source_type, "build_url": bad_url}
        if source_type == "file":
            kwargs["raw_xml"] = SAMPLE_XML
        else:
            kwargs["failures"] = SAMPLE_FAILURES

        with pytest.raises(ValidationError, match="build_url"):
            UnifiedAnalyzeRequest(**kwargs)

    def test_blank_build_url_normalizes_to_none(self) -> None:
        req = UnifiedAnalyzeRequest(type="file", raw_xml=SAMPLE_XML, build_url="   ")
        assert req.build_url is None

    def test_jenkins_and_prow_reject_build_url_on_live_request(self) -> None:
        with pytest.raises(ValidationError, match="build_url"):
            UnifiedAnalyzeRequest(
                type="jenkins",
                job_name="j1",
                build_number=5,
                build_url="https://ci.example.com/job/j1/5/",
            )
        with pytest.raises(ValidationError, match="build_url"):
            UnifiedAnalyzeRequest(
                type="prow",
                prow_job_name="pull-ci-job",
                build_id="1234567890",
                build_url="https://prow.example.com/view/1",
            )

    def test_stored_replay_degrades_malformed_build_url_and_non_positive_build(
        self,
    ) -> None:
        req = UnifiedAnalyzeRequest.model_validate(
            {
                "type": "file",
                "raw_xml": SAMPLE_XML,
                "build_number": 0,
                "build_url": "javascript:alert(1)",
            },
            context={"stored_replay": True},
        )
        assert req.build_number is None
        assert req.build_url is None

        # Non-string stored build_url and out-of-range stored build_number also degrade cleanly.
        req_bad_types = UnifiedAnalyzeRequest.model_validate(
            {
                "type": "file",
                "raw_xml": SAMPLE_XML,
                "build_number": 2**53,
                "build_url": ["not", "a", "string"],
            },
            context={"stored_replay": True},
        )
        assert req_bad_types.build_number is None
        assert req_bad_types.build_url is None

        # Unicode superscript digits or huge stored digit strings degrade cleanly in CISource.
        assert FileSource._normalize_build_number("²") is None
        assert FileSource._normalize_build_number("9" * 5000) is None
        assert FileSource._normalize_build_number(str(2**53)) is None
        assert FileSource._normalize_build_number(str(2**53 - 1)) == 2**53 - 1
        assert FileSource._normalize_build_number("310") == 310

        jenkins_replay = UnifiedAnalyzeRequest.model_validate(
            {
                "type": "jenkins",
                "job_name": "j1",
                "build_number": 5,
                "build_url": "https://jenkins.example.com/job/j1/5/",
            },
            context={"stored_replay": True},
        )
        assert jenkins_replay.build_url == "https://jenkins.example.com/job/j1/5/"


class TestFileRawSourceIdentityPlugins:
    """FileSource and RawSource fetch, request_params, and replay identity."""

    def test_file_source_fetch_and_params_round_trip(self) -> None:
        req = UnifiedAnalyzeRequest(
            type="file",
            raw_xml=SAMPLE_XML,
            name="cli-suite-8.3.3-ga-direct",
            job_name="cli-suite",
            build_number=310,
            build_url="https://ci.example.com/job/cli-suite/310/",
        )
        assert FileSource.pre_persist_identity_from_request(req) == {
            "job_name": "cli-suite",
            "build_number": 310,
        }
        assert (
            FileSource.pre_enqueue_build_url(req, None)
            == "https://ci.example.com/job/cli-suite/310/"
        )
        src = FileSource.from_analyze_request(req, None)
        res = asyncio.run(src.fetch())
        assert res.identity == {"job_name": "cli-suite", "build_number": 310}
        assert res.build_url == "https://ci.example.com/job/cli-suite/310/"

        params = FileSource.build_request_params(req, None, {})
        assert params["job_name"] == "cli-suite"
        assert params["build_number"] == 310
        assert params["build_url"] == "https://ci.example.com/job/cli-suite/310/"

        restored = FileSource.restore_reanalyze_fields(params)
        assert restored == {
            "raw_xml": SAMPLE_XML,
            "job_name": "cli-suite",
            "build_number": 310,
            "build_url": "https://ci.example.com/job/cli-suite/310/",
        }

    def test_raw_source_fetch_and_params_round_trip(self) -> None:
        req = UnifiedAnalyzeRequest(
            type="raw",
            failures=SAMPLE_FAILURES,
            name="raw-suite-8.3.3-ga",
            job_name="raw-suite",
            build_number=42,
            build_url="https://ci.example.com/job/raw-suite/42/",
        )
        assert RawSource.pre_persist_identity_from_request(req) == {
            "job_name": "raw-suite",
            "build_number": 42,
        }
        assert (
            RawSource.pre_enqueue_build_url(req, None)
            == "https://ci.example.com/job/raw-suite/42/"
        )
        src = RawSource.from_analyze_request(req, None)
        res = asyncio.run(src.fetch())
        assert res.identity == {"job_name": "raw-suite", "build_number": 42}
        assert res.build_url == "https://ci.example.com/job/raw-suite/42/"

        params = RawSource.build_request_params(req, None, {})
        assert params["job_name"] == "raw-suite"
        assert params["build_number"] == 42
        assert params["build_url"] == "https://ci.example.com/job/raw-suite/42/"

        restored = RawSource.restore_reanalyze_fields(params)
        assert restored["job_name"] == "raw-suite"
        assert restored["build_number"] == 42
        assert restored["build_url"] == "https://ci.example.com/job/raw-suite/42/"
        assert len(restored["failures"]) == 1

    def test_reconstruct_from_params_restores_file_build_url_and_original_name(
        self,
    ) -> None:
        result_data = {
            "job_name": "cli-suite",
            "display_name": "cli-suite-8.3.3-ga-direct",
            "build_number": 310,
            "build_url": "https://ci.example.com/job/cli-suite/310/",
            "request_params": {
                "analysis_type": "file",
                "original_name": "cli-suite-8.3.3-ga-direct",
                "job_name": "cli-suite",
                "build_number": 310,
                "build_url": "https://ci.example.com/job/cli-suite/310/",
                "raw_xml": SAMPLE_XML,
            },
        }
        body, _settings = _reconstruct_from_params(result_data)
        assert body.type == "file"
        assert body.name == "cli-suite-8.3.3-ga-direct"
        assert body.job_name == "cli-suite"
        assert body.build_number == 310
        assert body.build_url == "https://ci.example.com/job/cli-suite/310/"


def _wait_for_completed(test_client, job_id: str, timeout: float = 5.0) -> dict:
    """Poll GET /results/{job_id} until background ingest completes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = test_client.get(f"/results/{job_id}").json()
        if res.get("status") == "completed":
            return res
        time.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not complete within {timeout}s")


class TestFileRawEndToEndIdentityAndExport:
    """API ingest, dashboard, history, re-analysis, and ExportContext integration."""

    @pytest.mark.parametrize("source_type", ["file", "raw"])
    def test_submit_persists_separate_display_name_and_build_identity(
        self, test_client, source_type: str
    ) -> None:
        payload: dict = {
            "type": source_type,
            "name": "suite-8.3.3-ga-direct",
            "job_name": "stable-pipeline-suite",
            "build_number": 310,
            "build_url": "https://ci.example.com/job/stable-pipeline-suite/310/",
            "tags": ["REPOSITORY=ga", "APP_VERSION=8.3.3"],
            "team": "platform",
            "tier": "tier1",
            "version": "8.3.3",
        }
        if source_type == "file":
            payload["raw_xml"] = SAMPLE_XML
        else:
            payload["failures"] = SAMPLE_FAILURES

        resp = test_client.post("/submit", json=payload)
        assert resp.status_code == 202, resp.text
        job_id = resp.json()["job_id"]

        res = _wait_for_completed(test_client, job_id)
        assert (
            res["build_url"] == "https://ci.example.com/job/stable-pipeline-suite/310/"
        )
        result_data = res["result"]
        assert result_data["display_name"] == "suite-8.3.3-ga-direct"
        assert result_data["job_name"] == "stable-pipeline-suite"
        assert result_data["build_number"] == 310
        assert (
            result_data["build_url"]
            == "https://ci.example.com/job/stable-pipeline-suite/310/"
        )
        assert "repository=ga" in result_data["tags"]
        assert "app_version=8.3.3" in result_data["tags"]

        # Dashboard returns both display_name and stable job_name, and search
        # matches either one.
        dash = test_client.get("/api/dashboard").json()
        matching = [j for j in dash if j["job_id"] == job_id]
        assert len(matching) == 1
        assert matching[0]["display_name"] == "suite-8.3.3-ga-direct"
        assert matching[0]["job_name"] == "stable-pipeline-suite"
        assert matching[0]["build_number"] == 310
        assert (
            matching[0]["build_url"]
            == "https://ci.example.com/job/stable-pipeline-suite/310/"
        )

        by_display = test_client.get(
            "/api/dashboard/filtered", params={"search": "8.3.3-ga-direct"}
        ).json()
        assert [j["job_id"] for j in by_display["jobs"]] == [job_id]

        by_job = test_client.get(
            "/api/dashboard/filtered", params={"search": "stable-pipeline-suite"}
        ).json()
        assert [j["job_id"] for j in by_job["jobs"]] == [job_id]

        # ExportContext carries stable job_name, build_number, build_url,
        # structured metadata, and user tags (excluding system/submitter tags).
        ctx = asyncio.run(
            _build_export_context(
                job_id=job_id,
                result_data=result_data,
                settings=Settings(),
                pushed_by="alice",
                fetch_history=False,
                fetch_tracked_in_links=False,
                build_url=res["build_url"],
            )
        )
        assert ctx.job_name == "stable-pipeline-suite"
        assert ctx.build_number == "310"
        assert ctx.build_url == "https://ci.example.com/job/stable-pipeline-suite/310/"
        assert ctx.job_metadata["team"] == "platform"
        assert ctx.job_metadata["tier"] == "tier1"
        assert ctx.job_metadata["version"] == "8.3.3"
        assert ctx.tags == ["repository=ga", "app_version=8.3.3"]

    def test_reanalyze_and_analyze_submitted_preserve_file_build_identity(
        self, test_client
    ) -> None:
        resp = test_client.post(
            "/submit",
            json={
                "type": "file",
                "raw_xml": SAMPLE_XML,
                "name": "suite-8.3.3-ga-direct",
                "job_name": "stable-pipeline-suite",
                "build_number": 310,
                "build_url": "https://ci.example.com/job/stable-pipeline-suite/310/",
                "tags": ["REPOSITORY=ga"],
            },
        )
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]
        _wait_for_completed(test_client, job_id)

        # Re-analyze replays name, job_name, build_number, and build_url verbatim.
        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mock_process:
            re_resp = test_client.post(
                f"/re-analyze/{job_id}",
                json={"ai_provider": "claude", "ai_model": "test-model"},
            )
        assert re_resp.status_code == 202, re_resp.text
        re_job_id = re_resp.json()["job_id"]
        re_body = mock_process.await_args.kwargs["body"]
        assert re_body.name == "suite-8.3.3-ga-direct"
        assert re_body.job_name == "stable-pipeline-suite"
        assert re_body.build_number == 310
        assert (
            re_body.build_url == "https://ci.example.com/job/stable-pipeline-suite/310/"
        )
        assert mock_process.await_args.kwargs["display_name"] == "suite-8.3.3-ga-direct"

        re_stored = test_client.get(f"/results/{re_job_id}").json()
        assert (
            re_stored["build_url"]
            == "https://ci.example.com/job/stable-pipeline-suite/310/"
        )
        assert re_stored["result"]["display_name"] == "suite-8.3.3-ga-direct"
        assert re_stored["result"]["job_name"] == "stable-pipeline-suite"
        assert re_stored["result"]["build_number"] == 310

        # Analyze submitted job in place also preserves identity.
        with patch(
            "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
        ) as mock_analyze:
            an_resp = test_client.post(
                f"/results/{job_id}/analyze",
                json={"ai_provider": "claude", "ai_model": "test-model"},
            )
        assert an_resp.status_code == 202, an_resp.text
        an_body = mock_analyze.await_args.kwargs["body"]
        assert an_body.name == "suite-8.3.3-ga-direct"
        assert an_body.job_name == "stable-pipeline-suite"
        assert an_body.build_number == 310
        assert (
            an_body.build_url == "https://ci.example.com/job/stable-pipeline-suite/310/"
        )

    def test_history_groups_by_stable_job_name_across_distinct_display_names(
        self, test_client
    ) -> None:
        from rootcoz.storage import get_test_history, populate_failure_history

        for build_num, disp in (
            (310, "suite-8.3.3-ga-direct"),
            (311, "suite-8.3.4-stage-indirect"),
        ):
            resp = test_client.post(
                "/submit",
                json={
                    "type": "file",
                    "raw_xml": SAMPLE_XML,
                    "name": disp,
                    "job_name": "stable-pipeline-suite",
                    "build_number": build_num,
                },
            )
            assert resp.status_code == 202
            jid = resp.json()["job_id"]
            stored = _wait_for_completed(test_client, jid)["result"]
            asyncio.run(populate_failure_history(jid, stored))

        history = asyncio.run(
            get_test_history("pkg.tests.test_fail", job_name="stable-pipeline-suite")
        )
        assert history["failures"] == 2
        assert {r["build_number"] for r in history["recent_runs"]} == {310, 311}
        assert all(
            r["job_name"] == "stable-pipeline-suite" for r in history["recent_runs"]
        )

    def test_submit_422_redacts_rejected_schemeless_build_url(
        self, test_client
    ) -> None:
        from rootcoz.main import _mask_pydantic_error

        resp = test_client.post(
            "/submit",
            json={
                "type": "file",
                "raw_xml": SAMPLE_XML,
                "build_url": "ci.example.com/job/a/1?token=super_secret_tok_999",  # pragma: allowlist secret
            },
        )
        assert resp.status_code == 422
        assert "super_secret_tok_999" not in resp.text

        # Even outside _BODY_LOGGING_SKIP_PATHS, _mask_pydantic_error redacts build_url.
        masked = _mask_pydantic_error(
            {
                "loc": ("body", "build_url"),
                "msg": "invalid",
                "input": "ci.example.com/job/a/1?token=super_secret_tok_999",  # pragma: allowlist secret
            }
        )
        assert masked["input"] == "***"

    def test_child_export_context_does_not_inherit_parent_build_url(self) -> None:
        result_data = {
            "job_name": "parent-pipeline",
            "build_number": 100,
            "build_url": "https://ci.example.com/job/parent/100/",
            "child_job_analyses": [
                {
                    "job_name": "child-job",
                    "build_number": 7,
                    "failures": [{"test_name": "t1", "analysis": {}}],
                }
            ],
        }
        ctx = asyncio.run(
            _build_export_context(
                job_id="job-child-test",
                result_data=result_data,
                settings=Settings(),
                child_job_name="child-job",
                child_build_number=7,
                pushed_by="alice",
                fetch_history=False,
                fetch_tracked_in_links=False,
                fetch_effective_classifications=False,
                build_url="https://ci.example.com/job/parent/100/",
            )
        )
        assert ctx.job_name == "child-job"
        assert ctx.build_number == "7"
        assert ctx.build_url == ""
