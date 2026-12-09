"""Tests for the Prow CI source plugin and Prow URL/field validation helpers."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import rootcoz.sources.prow_source as prow_mod
from rootcoz.models import UnifiedAnalyzeRequest
from rootcoz.prow_validation import (
    normalize_gcs_bucket,
    normalize_prow_url,
    sanitize_http_href,
    strip_url_userinfo,
    validate_gcs_prefix_suffix,
    validate_prow_build_id,
    validate_prow_job_name,
)
from rootcoz.sources.base import resolve_display_build_id
from rootcoz.sources.prow_source import (
    _GCS_LIST_MAX_PAGES,
    _GCS_LIST_PAGE_SIZE,
    _MAX_SIZE_BUILD_LOG,
    _MAX_SIZE_FINISHED,
    _MAX_SIZE_JUNIT_XML,
    GCSAccessError,
    GCSOversizeError,
    ProwJobMetadata,
    ProwSource,
    _build_url,
    _download_gcs_artifacts,
    _fetch_gcs_bytes,
    _fetch_gcs_text,
    _fetch_pr_changes,
    _format_prow_context,
    _list_gcs_objects,
    _parse_junit_failures,
    _parse_prowjob_json,
    _prioritize_artifacts,
)
from rootcoz.url_utils import (
    mask_url_credentials_in_text,
    mask_url_query_in_text,
    mask_url_userinfo_in_text,
    strip_url_credentials,
    strip_url_userinfo_in_text,
)

pytestmark = pytest.mark.anyio

# ---------------------------------------------------------------------------
# Test constants and fixtures
# ---------------------------------------------------------------------------
_TEST_GCS_BUCKET = "test-platform-results"
_TEST_PROW_URL = "https://prow.ci.openshift.org"

FINISHED_JSON_SUCCESS = json.dumps({"result": "SUCCESS", "timestamp": 1700000000})
FINISHED_JSON_FAILURE = json.dumps({"result": "FAILURE", "timestamp": 1700000000})
FINISHED_JSON_ABORTED = json.dumps({"result": "ABORTED", "timestamp": 1700000000})

JUNIT_XML_WITH_FAILURES = """\
<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="e2e" tests="3" failures="2" errors="0">
  <testcase classname="e2e.aws" name="test_create_cluster" time="120.5">
    <failure message="cluster creation timed out">
      TimeoutError: cluster creation timed out after 30m
      at test_create_cluster:42
    </failure>
  </testcase>
  <testcase classname="e2e.aws" name="test_destroy_cluster" time="60.0">
    <failure message="cluster not found">
      NotFoundError: cluster not found
    </failure>
  </testcase>
  <testcase classname="e2e.aws" name="test_list_clusters" time="5.0"/>
</testsuite>
"""

JUNIT_XML_NO_FAILURES = """\
<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="e2e" tests="1" failures="0" errors="0">
  <testcase classname="e2e.aws" name="test_list_clusters" time="5.0"/>
</testsuite>
"""

BUILD_LOG = (
    "level=info msg='Build started'\n"
    "level=error msg='Pod crashed'\n"
    "level=info msg='Build finished'"
)

PROWJOB_JSON_PRESUBMIT = json.dumps(
    {
        "spec": {
            "type": "presubmit",
            "job": "pull-kubevirt-e2e",
            "refs": {
                "org": "kubevirt",
                "repo": "kubevirt",
                "base_ref": "main",
                "pulls": [{"number": 17509, "author": "dev-user", "sha": "abc123"}],
            },
        },
        "status": {"state": "failure"},
    }
)

PROWJOB_JSON_PERIODIC = json.dumps(
    {
        "spec": {
            "type": "periodic",
            "job": "periodic-ci-e2e",
            "refs": {"org": "kubevirt", "repo": "kubevirt", "base_ref": "main"},
        },
        "status": {"state": "failure"},
    }
)

PROWJOB_JSON_STEPS = json.dumps(
    {
        "spec": {
            "type": "periodic",
            "job": "periodic-ci-e2e",
            "refs": {"org": "kubevirt", "repo": "kubevirt", "base_ref": "main"},
            "pod_spec": {
                "containers": [
                    {"name": "step-fail"},
                    {"name": "step-pass"},
                    {"name": "gather-extra"},
                ]
            },
        },
        "status": {"state": "failure"},
    }
)

PROWJOB_JSON_SHARED_STEPS = json.dumps(
    {
        "spec": {
            "type": "periodic",
            "job": "periodic-ci-e2e",
            "refs": {"org": "kubevirt", "repo": "kubevirt", "base_ref": "main"},
            "pod_spec": {"containers": [{"name": "e2e"}, {"name": "gather"}]},
        },
        "status": {"state": "failure"},
    }
)

PROWJOB_JSON_SUCCESS = json.dumps(
    {
        "spec": {
            "type": "periodic",
            "job": "periodic-ci-e2e",
            "refs": {"org": "kubevirt", "repo": "kubevirt", "base_ref": "main"},
        },
        "status": {"state": "success"},
    }
)


def _patch_mkdtemp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, disable_cleanup: bool = False
) -> None:
    monkeypatch.setattr(
        "tempfile.mkdtemp",
        lambda suffix=None, prefix=None, dir=None: str(tmp_path / (prefix or "")),
    )
    if disable_cleanup:
        monkeypatch.setattr(ProwSource, "cleanup", lambda self: None, raising=False)


def _make_source(
    *,
    job_name: str = "my-job",
    build_id: str = "42",
    gcs_bucket: str = _TEST_GCS_BUCKET,
    prow_url: str = _TEST_PROW_URL,
    **kwargs,
) -> ProwSource:
    return ProwSource(
        job_name=job_name,
        build_id=build_id,
        gcs_bucket=gcs_bucket,
        prow_url=prow_url,
        **kwargs,
    )


def _make_gcs_handler(
    *,
    finished_json: str | None = FINISHED_JSON_FAILURE,
    build_log: str | None = BUILD_LOG,
    junit_files: list[str] | None = None,
    junit_xml: str = JUNIT_XML_WITH_FAILURES,
):
    if junit_files is None:
        junit_files = ["logs/my-job/42/artifacts/junit/junit_results.xml"]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/storage/v1/b/" in url:
            return httpx.Response(
                200, json={"items": [{"name": f} for f in junit_files]}
            )
        if url.endswith("prowjob.json") or "pr-logs/directory/" in url:
            return httpx.Response(404)
        if url.endswith("finished.json"):
            return (
                httpx.Response(404)
                if finished_json is None
                else httpx.Response(200, text=finished_json)
            )
        if url.endswith("build-log.txt"):
            return (
                httpx.Response(404)
                if build_log is None
                else httpx.Response(200, text=build_log)
            )
        if url.endswith(".xml"):
            return httpx.Response(200, text=junit_xml)
        return httpx.Response(404)

    return handler


def _make_pointer_handler(
    *,
    pointer_response: httpx.Response | None = None,
    prowjob_response: httpx.Response | None = None,
    finished_json: str = FINISHED_JSON_FAILURE,
    build_log: str | None = None,
    capture: list[str] | None = None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if capture is not None:
            capture.append(url)
        if url.endswith("prowjob.json"):
            return prowjob_response or httpx.Response(404)
        if "pr-logs/directory/" in url:
            return pointer_response or httpx.Response(404)
        if "/storage/v1/b/" in url:
            return httpx.Response(200, json={"items": []})
        if url.endswith("finished.json"):
            return httpx.Response(200, text=finished_json)
        if url.endswith("build-log.txt"):
            return (
                httpx.Response(404)
                if build_log is None
                else httpx.Response(200, text=build_log)
            )
        return httpx.Response(404)

    return handler


def _make_artifact_handler(
    *,
    finished_json: str = FINISHED_JSON_FAILURE,
    build_log: str | None = BUILD_LOG,
    junit_files: list[dict] | None = None,
    all_artifacts: list[dict] | None = None,
    junit_xml: str = JUNIT_XML_WITH_FAILURES,
    artifact_content: bytes = b"artifact data",
):
    if junit_files is None:
        junit_files = [
            {"name": "logs/my-job/42/artifacts/junit/junit_results.xml", "size": "500"}
        ]
    if all_artifacts is None:
        all_artifacts = junit_files + [
            {"name": "logs/my-job/42/artifacts/gather/pod.log", "size": "100"},
            {"name": "logs/my-job/42/artifacts/e2e/events.json", "size": "200"},
        ]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("prowjob.json") or "pr-logs/directory/" in url:
            return httpx.Response(404)
        if "/storage/v1/b/" in url:
            return httpx.Response(200, json={"items": all_artifacts})
        if url.endswith("finished.json"):
            return httpx.Response(200, text=finished_json)
        if url.endswith("build-log.txt"):
            return (
                httpx.Response(404)
                if build_log is None
                else httpx.Response(200, text=build_log)
            )
        if url.endswith(".xml"):
            return httpx.Response(200, text=junit_xml)
        if "pod.log" in url or "events.json" in url:
            return httpx.Response(200, content=artifact_content)
        return httpx.Response(404)

    return handler


def _pr_json(*, title="Fix bug", body="", changed_files=3, additions=10, deletions=2):
    return {
        "title": title,
        "body": body,
        "changed_files": changed_files,
        "additions": additions,
        "deletions": deletions,
        "html_url": "https://github.com/org/repo/pull/42",
    }


# ---------------------------------------------------------------------------
# Prow validation & URL credential stripping (folded from test_prow_validation.py)
# ---------------------------------------------------------------------------


class TestProwValidationAndUrlSanitization:
    """Shared Prow URL/field validators and URL userinfo/query-token stripping."""

    @pytest.mark.parametrize(
        ("url", "expected", "err_match"),
        [
            ("https://prow.example.com", "https://prow.example.com", None),
            ("", "", None),
            (None, "", None),
            ("http://prow.example.com", None, "https://"),
            (
                "https://user:pass@prow.example.com",  # pragma: allowlist secret
                None,
                "credentials",
            ),
            ("https://@prow.example.com", None, "credentials"),
            ("https://:@prow.example.com", None, "credentials"),
            ("https://[bad/prow", None, "prow_url"),
            ("https://prow.example.com:badport", None, "prow_url"),
            ("https://prow.example.com/bad space", None, "prow_url"),
            ("https://prow.example.com/bad\x00path", None, "prow_url"),
        ],
    )
    def test_normalize_prow_url(
        self, url: str | None, expected: str | None, err_match: str | None
    ) -> None:
        if err_match is not None:
            with pytest.raises(ValueError, match=err_match):
                normalize_prow_url(url)
        else:
            assert normalize_prow_url(url) == expected

    @pytest.mark.parametrize(
        ("fn", "args", "expected", "err_match"),
        [
            (
                normalize_gcs_bucket,
                ("test-platform-results",),
                "test-platform-results",
                None,
            ),
            (normalize_gcs_bucket, ("MyBucket",), None, "lowercase"),
            (
                validate_gcs_prefix_suffix,
                ("logs/my-job/42", "my-job", "42"),
                None,
                None,
            ),
            (
                validate_gcs_prefix_suffix,
                ("logs/other/99", "my-job", "42"),
                None,
                "must end with",
            ),
            (
                validate_prow_job_name,
                ("periodic-ci-e2e-aws",),
                "periodic-ci-e2e-aws",
                None,
            ),
            (validate_prow_job_name, ("job/name",), None, "alphanumeric"),
            (
                validate_prow_build_id,
                ("2072319655766134784",),
                "2072319655766134784",
                None,
            ),
            (validate_prow_build_id, ("abc",), None, "numeric"),
        ],
    )
    def test_prow_field_validators(
        self, fn, args: tuple, expected: str | None, err_match: str | None
    ) -> None:
        if err_match is not None:
            with pytest.raises(ValueError, match=err_match):
                fn(*args)
        else:
            assert fn(*args) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                "https://user:pass@prow.example.com/view/gs/b/p",  # pragma: allowlist secret
                "https://prow.example.com/view/gs/b/p",
            ),
            ("javascript:alert(1)", ""),
            (
                "https://prow.example.com/view/gs/bucket/logs/job/1",
                "https://prow.example.com/view/gs/bucket/logs/job/1",
            ),
        ],
    )
    def test_sanitize_http_href(self, raw: str, expected: str) -> None:
        assert sanitize_http_href(raw) == expected

    @pytest.mark.parametrize(
        ("url", "expected_strip", "expected_text_strip", "expected_text_mask"),
        [
            (
                "https://prow.example.com/path",
                "https://prow.example.com/path",
                None,
                None,
            ),
            (
                "https://@prow.example.com/path",
                "https://prow.example.com/path",
                None,
                None,
            ),
            (
                "https://:@prow.example.com/path",
                "https://prow.example.com/path",
                None,
                None,
            ),
            (
                "git://user:pass@host/repo",  # pragma: allowlist secret
                "git://host/repo",
                "see git://host/repo",
                "see git://***@host/repo",
            ),
            (
                "https://user:pass@[broken",  # pragma: allowlist secret
                "https://[broken",
                "see https://[broken",
                "see https://***@[broken",
            ),
        ],
    )
    def test_strip_and_mask_url_userinfo(
        self,
        url: str,
        expected_strip: str,
        expected_text_strip: str | None,
        expected_text_mask: str | None,
    ) -> None:
        assert strip_url_userinfo(url) == expected_strip
        if expected_text_strip is not None:
            assert strip_url_userinfo_in_text(f"see {url}") == expected_text_strip
        if expected_text_mask is not None:
            assert mask_url_userinfo_in_text(f"see {url}") == expected_text_mask

    @pytest.mark.parametrize(
        ("fn", "raw", "expected"),
        [
            (
                strip_url_credentials,
                "https://host/repo?token=SECRET",
                "https://host/repo",
            ),  # pragma: allowlist secret
            (strip_url_credentials, "https://host/repo#frag", "https://host/repo"),
            (
                strip_url_credentials,
                "https://u:p@host/repo?token=SECRET#frag",  # pragma: allowlist secret
                "https://host/repo",
            ),
            (strip_url_credentials, "https://host/repo", "https://host/repo"),
            (
                strip_url_credentials,
                "https://user:pass@[broken?token=SECRET",  # pragma: allowlist secret
                "https://[broken",
            ),
            (
                mask_url_query_in_text,
                "see https://host/repo?token=SECRET now",  # pragma: allowlist secret
                "see https://host/repo?*** now",
            ),
            (mask_url_query_in_text, "https://host/repo#frag", "https://host/repo?***"),
            (mask_url_query_in_text, "https://host/repo", "https://host/repo"),
            (
                mask_url_credentials_in_text,
                "https://user:pass@host/repo?token=SECRET",  # pragma: allowlist secret
                "https://***@host/repo?***",
            ),
            (
                mask_url_credentials_in_text,
                "https://user:pass@[broken?token=SECRET",  # pragma: allowlist secret
                "https://***@[broken?***",
            ),
        ],
    )
    def test_strip_and_mask_url_query_credentials(
        self, fn, raw: str, expected: str
    ) -> None:
        assert fn(raw) == expected


# ---------------------------------------------------------------------------
# JUnit & prowjob.json parsing
# ---------------------------------------------------------------------------


class TestParsing:
    """Tests for _parse_junit_failures and _parse_prowjob_json."""

    def test_parse_junit_failures(self) -> None:
        failures = _parse_junit_failures(JUNIT_XML_WITH_FAILURES)
        assert {f.test_name for f in failures} == {
            "e2e.aws.test_create_cluster",
            "e2e.aws.test_destroy_cluster",
        }
        assert _parse_junit_failures(JUNIT_XML_NO_FAILURES) == []
        assert _parse_junit_failures("not xml at all") == []

        warnings: list[str] = []
        assert (
            _parse_junit_failures(
                "not xml at all", warnings=warnings, label="artifacts/junit.xml"
            )
            == []
        )
        assert len(warnings) == 1
        assert "artifacts/junit.xml" in warnings[0]
        assert "Failed to parse JUnit XML" in warnings[0]

    def test_parse_prowjob_json_valid_and_batch(self) -> None:
        pre = _parse_prowjob_json(PROWJOB_JSON_PRESUBMIT)
        assert pre is not None
        assert (
            pre.job_type,
            pre.org,
            pre.repo,
            pre.base_ref,
            pre.pr_number,
            pre.pr_author,
            pre.state,
        ) == ("presubmit", "kubevirt", "kubevirt", "main", 17509, "dev-user", "failure")

        per = _parse_prowjob_json(PROWJOB_JSON_PERIODIC)
        assert (
            per is not None
            and per.job_type == "periodic"
            and per.pr_number is None
            and per.steps is None
        )

        steps = _parse_prowjob_json(PROWJOB_JSON_STEPS)
        assert steps is not None and steps.steps == [
            "step-fail",
            "step-pass",
            "gather-extra",
        ]

        empty = _parse_prowjob_json("{}")
        assert empty is not None and empty.job_type == "" and empty.state == ""

        no_refs = _parse_prowjob_json(
            json.dumps({"spec": {"type": "periodic"}, "status": {"state": "failure"}})
        )
        assert no_refs is not None and no_refs.org == "" and no_refs.pr_number is None

        # Batch jobs preserve every additional PR without truncation.
        pulls = [{"number": 1, "author": "lead"}] + [
            {"number": i, "author": f"dev{i}"} for i in range(2, 25)
        ]
        batch = _parse_prowjob_json(
            json.dumps(
                {
                    "spec": {
                        "type": "batch",
                        "refs": {"org": "kubevirt", "repo": "kubevirt", "pulls": pulls},
                    },
                    "status": {"state": "failure"},
                }
            )
        )
        assert batch is not None and batch.pr_number == 1 and batch.pr_author == "lead"
        assert batch.additional_prs is not None and len(batch.additional_prs) == 23
        assert batch.additional_prs[-1]["number"] == 24

    @pytest.mark.parametrize(
        ("payload", "expect_none"),
        [
            ("not json", True),
            ("[]", True),
            ('"hello"', True),
            ("42", True),
            (json.dumps({"spec": []}), True),
            (json.dumps({"spec": {"type": "periodic", "refs": []}}), False),
            (
                json.dumps(
                    {
                        "spec": {
                            "refs": {"org": "o", "repo": "r", "pulls": ["not-a-dict"]}
                        }
                    }
                ),
                False,
            ),
        ],
    )
    def test_parse_prowjob_json_defensive(
        self, payload: str, expect_none: bool
    ) -> None:
        meta = _parse_prowjob_json(payload)
        if expect_none:
            assert meta is None
        else:
            assert meta is not None and meta.pr_number is None


# ---------------------------------------------------------------------------
# GCS HTTP helpers (_fetch_gcs_text, _fetch_gcs_bytes, _list_gcs_objects)
# ---------------------------------------------------------------------------


class TestGcsHttpHelpers:
    """Tests for GCS text/bytes fetching, streaming oversize aborts, and object listing."""

    @pytest.mark.parametrize(
        ("as_bytes", "response", "expected", "error_status"),
        [
            (False, httpx.Response(200, text="hello"), "hello", None),
            (
                False,
                httpx.Response(
                    200, text="hello", headers={"content-length": "unknown"}
                ),
                "hello",
                None,
            ),
            (False, httpx.Response(404), None, None),
            (False, httpx.Response(403), None, 403),
            (False, httpx.Response(500), None, 500),
            (True, httpx.Response(200, content=b"\x00\x01\x02"), b"\x00\x01\x02", None),
            (True, httpx.Response(404), None, None),
            (True, httpx.Response(500), None, 500),
        ],
    )
    async def test_fetch_gcs_responses(
        self,
        as_bytes: bool,
        response: httpx.Response,
        expected: str | bytes | None,
        error_status: int | None,
    ) -> None:
        fn = _fetch_gcs_bytes if as_bytes else _fetch_gcs_text
        transport = httpx.MockTransport(lambda req: response)
        async with httpx.AsyncClient(transport=transport) as client:
            if error_status is not None:
                with pytest.raises(GCSAccessError) as exc_info:
                    await fn(client, "http://example.com/file", label="test")
                assert exc_info.value.status_code == error_status
            else:
                assert await fn(client, "http://example.com/file") == expected

    @pytest.mark.parametrize(
        ("as_bytes", "chunks", "content_length", "max_size", "expected_size"),
        [
            pytest.param(
                False,
                [b"x"],
                str(_MAX_SIZE_FINISHED + 1),
                _MAX_SIZE_FINISHED,
                _MAX_SIZE_FINISHED + 1,
                id="finished_content_length",
            ),
            pytest.param(
                False,
                [b"x"],
                str(_MAX_SIZE_BUILD_LOG + 1),
                _MAX_SIZE_BUILD_LOG,
                _MAX_SIZE_BUILD_LOG + 1,
                id="build_log_content_length",
            ),
            pytest.param(
                False,
                [b"x"],
                str(_MAX_SIZE_JUNIT_XML + 1),
                _MAX_SIZE_JUNIT_XML,
                _MAX_SIZE_JUNIT_XML + 1,
                id="junit_content_length",
            ),
            pytest.param(
                True,
                [b"x"],
                "999999999",
                100,
                999_999_999,
                id="bytes_content_length",
            ),
            pytest.param(
                False,
                [b"x" * 100, b"x" * 101],
                None,
                200,
                201,
                id="streaming_text_without_content_length",
            ),
            pytest.param(
                True,
                [b"x" * 100, b"x" * 101],
                None,
                200,
                201,
                id="streaming_bytes_without_content_length",
            ),
            pytest.param(
                False,
                [b"x" * 100, b"x" * 100],
                None,
                200,
                None,
                id="streaming_exact_limit_accepted",
            ),
        ],
    )
    async def test_fetch_gcs_oversize_aborts(
        self,
        as_bytes: bool,
        chunks: list[bytes],
        content_length: str | None,
        max_size: int,
        expected_size: int | None,
    ) -> None:
        class _ChunkStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for part in chunks:
                    yield part

        headers = (
            {"content-length": content_length} if content_length is not None else {}
        )
        response = httpx.Response(200, headers=headers, stream=_ChunkStream())
        if content_length is None:
            assert "content-length" not in response.headers

        fn = _fetch_gcs_bytes if as_bytes else _fetch_gcs_text
        transport = httpx.MockTransport(lambda req: response)
        async with httpx.AsyncClient(transport=transport) as client:
            if expected_size is None:
                expected: bytes | str = b"x" * max_size if as_bytes else "x" * max_size
                assert (
                    await fn(
                        client,
                        "http://example.com/exact",
                        label="test",
                        max_size=max_size,
                    )
                    == expected
                )
            else:
                with pytest.raises(GCSOversizeError) as exc_info:
                    await fn(
                        client,
                        "http://example.com/big",
                        label="test",
                        max_size=max_size,
                    )
                assert exc_info.value.max_size == max_size
                assert exc_info.value.size == expected_size

    async def test_list_gcs_objects_projection_filtering_and_non_dict_skip(
        self,
    ) -> None:
        captured_params: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_params.update(dict(request.url.params))
            return httpx.Response(
                200,
                json={
                    "items": [
                        "skip-me",
                        {"name": "prefix/file1.txt", "size": "100"},
                        42,
                        {"name": "prefix/file2.log", "size": "200"},
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            all_items = await _list_gcs_objects(client, "bucket", "prefix/")
            filtered = await _list_gcs_objects(
                client,
                "bucket",
                "prefix/",
                filter_fn=lambda item: item["name"].endswith(".log"),
            )

        assert captured_params.get("fields") == "items(name,size),nextPageToken"
        assert captured_params.get("maxResults") == str(_GCS_LIST_PAGE_SIZE)
        assert [i["name"] for i in all_items] == [
            "prefix/file1.txt",
            "prefix/file2.log",
        ]
        assert [i["name"] for i in filtered] == ["prefix/file2.log"]

    async def test_list_gcs_objects_pagination_and_budgets(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Multi-page pagination
        calls = 0

        def paged(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(
                    200, json={"items": [{"name": "p/a.txt"}], "nextPageToken": "tok2"}
                )
            return httpx.Response(200, json={"items": [{"name": "p/b.txt"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(paged)) as client:
            items = await _list_gcs_objects(client, "bucket", "p/")
        assert len(items) == 2 and calls == 2

        # Max-pages truncation warning
        page_calls = 0

        def endless(request: httpx.Request) -> httpx.Response:
            nonlocal page_calls
            page_calls += 1
            return httpx.Response(
                200,
                json={
                    "items": [{"name": f"p/f{page_calls}.txt"}],
                    "nextPageToken": f"tok-{page_calls}",
                },
            )

        warnings: list[str] = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(endless)) as client:
            items = await _list_gcs_objects(client, "bucket", "p/", warnings=warnings)
        assert page_calls == _GCS_LIST_MAX_PAGES and len(items) == _GCS_LIST_MAX_PAGES
        assert warnings and "truncated" in warnings[0].lower()

        # Hard object-count budget
        monkeypatch.setattr("rootcoz.sources.prow_source._MAX_GCS_LIST_OBJECTS", 3)
        obj_warnings: list[str] = []
        transport = httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "items": [{"name": f"p/f{i}.txt"} for i in range(10)],
                    "nextPageToken": "more",
                },
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:
            capped = await _list_gcs_objects(
                client, "bucket", "p/", warnings=obj_warnings
            )
        assert (
            len(capped) == 3 and obj_warnings and "truncated" in obj_warnings[0].lower()
        )

    @pytest.mark.parametrize(
        ("response", "exc_cls", "match", "page_bytes_cap"),
        [
            (httpx.Response(500), GCSAccessError, None, None),
            (
                httpx.Response(200, content=b'["not","an","object"]'),
                GCSAccessError,
                "gcs-listing-parse",
                None,
            ),
            (
                httpx.Response(
                    200, content=json.dumps({"items": {"bad": True}}).encode()
                ),
                GCSAccessError,
                "gcs-listing-parse",
                None,
            ),
            (
                httpx.Response(
                    200, content=json.dumps({"items": [{"name": "x" * 200}]}).encode()
                ),
                GCSOversizeError,
                None,
                50,
            ),
        ],
    )
    async def test_list_gcs_objects_errors(
        self,
        monkeypatch: pytest.MonkeyPatch,
        response: httpx.Response,
        exc_cls: type[Exception],
        match: str | None,
        page_bytes_cap: int | None,
    ) -> None:
        if page_bytes_cap is not None:
            monkeypatch.setattr(
                "rootcoz.sources.prow_source._MAX_GCS_LIST_PAGE_BYTES", page_bytes_cap
            )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: response)
        ) as client:
            with pytest.raises(exc_cls, match=match):
                await _list_gcs_objects(client, "bucket", "p/")


# ---------------------------------------------------------------------------
# GCS prefix & pointer resolution
# ---------------------------------------------------------------------------


class TestGcsPrefixResolution:
    """Automatic GCS prefix resolution, pointer normalization, and pointer security."""

    async def test_periodic_default_and_explicit_prefix_resolution(self) -> None:
        # 1. Periodic prowjob.json confirms path, includes metadata, skips finished.json.
        seen: list[str] = []
        source = _make_source(job_name="periodic-ci-e2e", build_id="456")
        handler = _make_pointer_handler(
            prowjob_response=httpx.Response(200, text=PROWJOB_JSON_PERIODIC),
            capture=seen,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await source._fetch_with_client(client)
        assert source._gcs_prefix == "logs/periodic-ci-e2e/456"
        assert not any("finished.json" in u for u in seen)
        assert result.source_metadata["job_type"] == "periodic"
        assert result.source_metadata["org"] == "kubevirt"

        # 2. Both 404 falls back to logs/<job>/<id> with no metadata.
        src_fallback = _make_source(job_name="my-job", build_id="456")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_make_pointer_handler())
        ) as client:
            await src_fallback._fetch_with_client(client)
        assert src_fallback._gcs_prefix == "logs/my-job/456"
        assert src_fallback._prowjob_metadata is None

        # 3. Explicit gcs_prefix skips pointer lookup but still loads prowjob.json metadata.
        seen_explicit: list[str] = []
        custom_prefix = "pr-logs/pull/org_repo/99/my-job/789"
        src_explicit = _make_source(
            job_name="my-job", build_id="789", gcs_prefix=custom_prefix
        )
        explicit_handler = _make_pointer_handler(
            prowjob_response=httpx.Response(200, text=PROWJOB_JSON_PRESUBMIT),
            capture=seen_explicit,
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(explicit_handler)
        ) as client:
            await src_explicit._fetch_with_client(client)
        assert not any("pr-logs/directory/" in u for u in seen_explicit)
        assert any("prowjob.json" in u for u in seen_explicit)
        assert src_explicit._gcs_prefix == custom_prefix
        assert src_explicit._prowjob_metadata is not None
        assert src_explicit._prowjob_metadata.job_type == "presubmit"

    @pytest.mark.parametrize(
        "default_prowjob_response",
        [
            pytest.param(httpx.Response(404), id="prowjob_404"),
            pytest.param(
                httpx.Response(200, text=PROWJOB_JSON_PRESUBMIT),
                id="presubmit_at_default",
            ),
            pytest.param(httpx.Response(200, text="{}"), id="empty_json_at_default"),
        ],
    )
    async def test_pr_job_resolves_via_pointer_file(
        self, default_prowjob_response: httpx.Response
    ) -> None:
        pr_prefix = "pr-logs/pull/kubevirt_kubevirt/17509/pull-kubevirt-e2e/123"
        base_handler = _make_pointer_handler(
            prowjob_response=default_prowjob_response,
            pointer_response=httpx.Response(
                200, text=f"gs://{_TEST_GCS_BUCKET}/{pr_prefix}"
            ),
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if f"{_TEST_GCS_BUCKET}/{pr_prefix}/prowjob.json" in str(request.url):
                return httpx.Response(200, text=PROWJOB_JSON_PRESUBMIT)
            return base_handler(request)

        source = _make_source(job_name="pull-kubevirt-e2e", build_id="123")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await source._fetch_with_client(client)

        assert source._gcs_prefix == pr_prefix
        assert "pr-logs/pull/" in source.build_url
        assert result.source_metadata["job_type"] == "presubmit"
        assert result.source_metadata["pr_number"] == 17509

    @pytest.mark.parametrize(
        "pointer_text",
        [
            "gs://test-bucket/pr-logs/pull/org_repo/42/my-job/123\n",
            "gs://test-bucket/pr-logs/pull/org_repo/42/my-job/123/",
        ],
    )
    async def test_pointer_strips_trailing_whitespace_and_slash(
        self, pointer_text: str
    ) -> None:
        handler = _make_pointer_handler(
            pointer_response=httpx.Response(200, text=pointer_text)
        )
        source = _make_source(
            job_name="my-job", build_id="123", gcs_bucket="test-bucket"
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await source._fetch_with_client(client)
        assert source._gcs_prefix == "pr-logs/pull/org_repo/42/my-job/123"

    @pytest.mark.parametrize(
        "bad_pointer",
        [
            pytest.param(
                "gs://wrong-bucket/pr-logs/pull/org/1/my-job/123", id="wrong_bucket"
            ),
            pytest.param(
                f"gs://{_TEST_GCS_BUCKET}/pr-logs/pull/org/1/my-job/123\nextra-line",
                id="multiline",
            ),
            pytest.param(
                f"gs://{_TEST_GCS_BUCKET}/pr-logs/pull/org/1/other-job/123",
                id="wrong_job_name",
            ),
            pytest.param(
                f"gs://{_TEST_GCS_BUCKET}/../other-bucket/my-job/123",
                id="path_traversal",
            ),
        ],
    )
    async def test_pointer_security_and_malformed_rejected(
        self, bad_pointer: str
    ) -> None:
        """Malformed, wrong-job, wrong-bucket, and traversal pointers fall back safely."""
        handler = _make_pointer_handler(
            pointer_response=httpx.Response(200, text=bad_pointer)
        )
        source = _make_source(job_name="my-job", build_id="123")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await source._fetch_with_client(client)
        assert source._gcs_prefix == "logs/my-job/123"

    async def test_success_skips_analysis_and_preserves_pointer_500_warning(
        self,
    ) -> None:
        # prowjob.json SUCCESS skips analysis
        src_ok = _make_source(job_name="periodic-ci-e2e", build_id="456")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                _make_pointer_handler(
                    prowjob_response=httpx.Response(200, text=PROWJOB_JSON_SUCCESS)
                )
            )
        ) as client:
            res_ok = await src_ok._fetch_with_client(client)
        assert res_ok.skip_analysis is True and res_ok.failures == []
        assert res_ok.source_metadata.get("job_type") == "periodic"

        # Pointer 500 + finished.json SUCCESS still skips analysis and retains 500 warning
        src_warn = _make_source(job_name="periodic-ci-e2e", build_id="456")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                _make_pointer_handler(
                    prowjob_response=httpx.Response(404),
                    pointer_response=httpx.Response(500),
                    finished_json=FINISHED_JSON_SUCCESS,
                )
            )
        ) as client:
            res_warn = await src_warn._fetch_with_client(client)
        assert res_warn.skip_analysis is True
        assert any("500" in w for w in res_warn.warnings)


# ---------------------------------------------------------------------------
# ProwSource.fetch(), properties, stored params, and display build ID
# ---------------------------------------------------------------------------


class TestProwSourceFetch:
    """Tests for ProwSource.fetch(), JUnit budgets, properties, and from_stored_params."""

    @pytest.mark.parametrize(
        ("handler_kwargs", "expected_failures", "expected_skip", "empty_console"),
        [
            pytest.param({}, 2, False, False, id="default_failures"),
            pytest.param(
                {
                    "finished_json": FINISHED_JSON_SUCCESS,
                    "junit_xml": JUNIT_XML_NO_FAILURES,
                },
                0,
                True,
                False,
                id="passed_build",
            ),
            pytest.param(
                {"finished_json": FINISHED_JSON_SUCCESS},
                2,
                False,
                False,
                id="success_with_junit_failures",
            ),
            pytest.param(
                {"finished_json": None}, 2, False, False, id="missing_finished"
            ),
            pytest.param({"build_log": None}, 2, False, True, id="missing_build_log"),
            pytest.param({"junit_files": []}, 0, False, False, id="no_junit_files"),
            pytest.param(
                {
                    "junit_files": [
                        "logs/my-job/42/artifacts/junit/junit_01.xml",
                        "logs/my-job/42/artifacts/junit/junit_02.xml",
                    ]
                },
                4,
                False,
                False,
                id="multiple_junit_files",
            ),
            pytest.param(
                {"finished_json": FINISHED_JSON_ABORTED},
                2,
                False,
                False,
                id="aborted_build",
            ),
        ],
    )
    async def test_fetch_scenarios(
        self,
        handler_kwargs: dict,
        expected_failures: int,
        expected_skip: bool,
        empty_console: bool,
    ) -> None:
        source = _make_source()
        transport = httpx.MockTransport(_make_gcs_handler(**handler_kwargs))
        async with httpx.AsyncClient(transport=transport) as client:
            result = await source._fetch_with_client(client)
        assert len(result.failures) == expected_failures
        assert result.skip_analysis is expected_skip
        assert result.build_url == _build_url(
            _TEST_PROW_URL, _TEST_GCS_BUCKET, "logs/my-job/42"
        )
        if empty_console:
            assert result.console_context == ""

    @pytest.mark.parametrize(
        (
            "max_files",
            "max_attempts",
            "num_files",
            "xml_mode",
            "expected_fetches",
            "warn_substr",
            "expect_failures",
        ),
        [
            pytest.param(
                2, 200, 5, "all_ok", 2, "stopped after 2 files", True, id="file_budget"
            ),
            pytest.param(
                1, 4, 4, "only_last_ok", 4, None, True, id="early_404s_dont_hide_later"
            ),
            pytest.param(
                200, 3, 10, "all_404", 3, "max 3 objects", False, id="attempt_budget"
            ),
        ],
    )
    async def test_fetch_junit_budgets(
        self,
        monkeypatch: pytest.MonkeyPatch,
        max_files: int,
        max_attempts: int,
        num_files: int,
        xml_mode: str,
        expected_fetches: int,
        warn_substr: str | None,
        expect_failures: bool,
    ) -> None:
        monkeypatch.setattr("rootcoz.sources.prow_source._MAX_JUNIT_FILES", max_files)
        monkeypatch.setattr(
            "rootcoz.sources.prow_source._MAX_JUNIT_FETCH_ATTEMPTS", max_attempts
        )
        junit_files = [
            f"logs/my-job/42/artifacts/junit/junit_{i}.xml" for i in range(num_files)
        ]
        fetches = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal fetches
            url = str(request.url)
            if "/storage/v1/b/" in url:
                return httpx.Response(
                    200, json={"items": [{"name": f} for f in junit_files]}
                )
            if url.endswith("finished.json"):
                return httpx.Response(200, text=FINISHED_JSON_FAILURE)
            if url.endswith("build-log.txt"):
                return httpx.Response(200, text=BUILD_LOG)
            if url.endswith(".xml"):
                fetches += 1
                if xml_mode == "all_ok" or (
                    xml_mode == "only_last_ok"
                    and url.endswith(f"junit_{num_files - 1}.xml")
                ):
                    return httpx.Response(200, text=JUNIT_XML_WITH_FAILURES)
                return httpx.Response(404)
            return httpx.Response(404)

        source = _make_source()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await source._fetch_with_client(client)

        assert fetches == expected_fetches
        assert bool(result.failures) is expect_failures
        if warn_substr:
            assert any(warn_substr in w for w in result.warnings)

    async def test_fetch_gcs_errors_produce_warnings(self) -> None:
        def error_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/storage/v1/b/" in url:
                return httpx.Response(200, json={"items": []})
            if "finished.json" in url:
                return httpx.Response(403)
            if "build-log.txt" in url:
                return httpx.Response(500)
            return httpx.Response(404)

        source = _make_source()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(error_handler)
        ) as client:
            result = await source._fetch_with_client(client)

        assert len(result.warnings) == 4
        assert any("403" in w for w in result.warnings)
        assert any("500" in w for w in result.warnings)
        assert any("default GCS prefix" in w for w in result.warnings)
        assert any("No Prow build artifacts" in w for w in result.warnings)
        assert result.failures == []

    async def test_properties_and_custom_bucket_url(self) -> None:
        default_src = _make_source(job_name="test-job", build_id="999", gcs_prefix="")
        assert default_src._gcs_prefix == "logs/test-job/999"
        assert (
            default_src.build_url
            == f"{_TEST_PROW_URL}/view/gs/{_TEST_GCS_BUCKET}/logs/test-job/999"
        )
        assert default_src.create_child_source("child", 1) is None
        assert default_src.get_job_artifacts is True
        default_src.cleanup()  # no-op when no artifacts

        prefix = "pr-logs/pull/kubevirt_kubevirt/17598/pull-kubevirt-fuzz/2072319655766134784"  # pragma: allowlist secret
        custom = _make_source(
            job_name="pull-kubevirt-fuzz",
            build_id="2072319655766134784",
            gcs_bucket="custom-bucket",
            prow_url="https://prow.custom.org/",
            gcs_prefix=prefix,
            get_job_artifacts=False,
        )
        assert custom._gcs_prefix == prefix
        assert (
            custom.build_url
            == f"https://prow.custom.org/view/gs/custom-bucket/{prefix}"
        )
        assert custom.get_job_artifacts is False

        seen: list[str] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_make_pointer_handler(capture=seen))
        ) as client:
            await custom._fetch_with_client(client)
        assert any("custom-bucket" in u for u in seen)

    @pytest.mark.parametrize(
        (
            "params_extra",
            "settings",
            "expected_artifacts",
            "expected_bucket",
            "expect_none",
        ),
        [
            pytest.param(
                {"get_job_artifacts": False},
                None,
                False,
                _TEST_GCS_BUCKET,
                False,
                id="stored_false",
            ),
            pytest.param(
                {},
                SimpleNamespace(get_job_artifacts=False),
                False,
                _TEST_GCS_BUCKET,
                False,
                id="settings_fallback",
            ),
            pytest.param(
                {"get_job_artifacts": True},
                SimpleNamespace(get_job_artifacts=False),
                True,
                _TEST_GCS_BUCKET,
                False,
                id="stored_overrides_settings",
            ),
            pytest.param(
                {"gcs_bucket": None},
                SimpleNamespace(
                    gcs_bucket=_TEST_GCS_BUCKET,
                    prow_url=_TEST_PROW_URL,
                    get_job_artifacts=True,
                ),
                True,
                _TEST_GCS_BUCKET,
                False,
                id="bucket_settings_fallback",
            ),
            pytest.param(
                {"gcs_prefix": "logs/wrong-job/999"},
                None,
                None,
                None,
                True,
                id="invalid_stored_prefix_rejected",
            ),
        ],
    )
    def test_from_stored_params(
        self,
        params_extra: dict,
        settings: SimpleNamespace | None,
        expected_artifacts: bool | None,
        expected_bucket: str | None,
        expect_none: bool,
    ) -> None:
        params: dict = {
            "gcs_bucket": _TEST_GCS_BUCKET,
            "prow_job_name": "test-job",
            "build_id": "123",
            "prow_url": _TEST_PROW_URL,
            **params_extra,
        }
        if params.get("gcs_bucket") is None:
            params.pop("gcs_bucket")
        source = ProwSource.from_stored_params(params, settings)
        if expect_none:
            assert source is None
        else:
            assert source is not None
            assert source.get_job_artifacts is expected_artifacts
            assert source.gcs_bucket == expected_bucket

    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            ({"build_number": 42, "build_id": "999"}, 42),
            ({"build_id": "9007199254740999"}, "9007199254740999"),
            ({}, 0),
            ({"build_number": 0, "build_id": ""}, 0),
            ({"build_number": 0, "build_id": "12345"}, "12345"),
        ],
    )
    def test_resolve_display_build_id(self, params: dict, expected: int | str) -> None:
        assert resolve_display_build_id(params) == expected


# ---------------------------------------------------------------------------
# UnifiedAnalyzeRequest prow validation (DO NOT CUT security invariants)
# ---------------------------------------------------------------------------


class TestUnifiedAnalyzeRequestProw:
    """Validation and traversal/credential refusal for Prow analyze requests."""

    @pytest.mark.parametrize(
        ("kwargs", "expected_attrs"),
        [
            pytest.param(
                {"prow_job_name": "periodic-ci-e2e-aws", "build_id": "1234567890"},
                {"prow_url": "", "gcs_bucket": ""},
                id="defaults",
            ),
            pytest.param(
                {
                    "prow_job_name": "my-job",
                    "build_id": "42",
                    "prow_url": "https://prow.custom.org",
                    "gcs_bucket": "custom-bucket",
                },
                {"prow_url": "https://prow.custom.org", "gcs_bucket": "custom-bucket"},
                id="custom_url_and_bucket",
            ),
            pytest.param(
                {
                    "prow_job_name": "periodic-ci-openshift_release-4.17-e2e.aws",
                    "build_id": "123",
                },
                {"prow_job_name": "periodic-ci-openshift_release-4.17-e2e.aws"},
                id="hyphens_dots_underscores",
            ),
            pytest.param(
                {
                    "prow_job_name": "pull-kubevirt-fuzz",
                    "build_id": "123",
                    "gcs_prefix": "pr-logs/pull/kubevirt_kubevirt/17598/pull-kubevirt-fuzz/123",
                },
                {
                    "gcs_prefix": "pr-logs/pull/kubevirt_kubevirt/17598/pull-kubevirt-fuzz/123"
                },
                id="valid_pr_logs_prefix",
            ),
            pytest.param(
                {
                    "prow_job_name": "my-job",
                    "build_id": "1",
                    "gcs_prefix": "logs/periodic-ci-e2e/my-job/1",
                },
                {"gcs_prefix": "logs/periodic-ci-e2e/my-job/1"},
                id="valid_logs_prefix",
            ),
        ],
    )
    def test_valid_prow_requests(self, kwargs: dict, expected_attrs: dict) -> None:
        req = UnifiedAnalyzeRequest(type="prow", **kwargs)
        assert req.type == "prow"
        for attr, val in expected_attrs.items():
            assert getattr(req, attr) == val

    @pytest.mark.parametrize(
        ("kwargs", "err_match"),
        [
            ({"build_id": "123"}, "prow_job_name is required"),
            ({"prow_job_name": "my-job"}, "build_id is required"),
            ({"prow_job_name": "../etc/passwd", "build_id": "1"}, "alphanumeric"),
            ({"prow_job_name": "job/name", "build_id": "1"}, "alphanumeric"),
            ({"prow_job_name": "my-job", "build_id": "abc"}, "numeric"),
            ({"prow_job_name": "my-job", "build_id": "../123"}, "numeric"),
            (
                {
                    "prow_job_name": "my-job",
                    "build_id": "1",
                    "gcs_bucket": "../evil-bucket",
                },
                "lowercase alphanumeric",
            ),
            (
                {"prow_job_name": "my-job", "build_id": "1", "gcs_bucket": "MyBucket"},
                "lowercase alphanumeric",
            ),
            (
                {
                    "prow_job_name": "my-job",
                    "build_id": "1",
                    "prow_url": "http://prow.example.com",
                },
                "https://",
            ),
            (
                {
                    "prow_job_name": "my-job",
                    "build_id": "1",
                    "prow_url": "https://user:pass@prow.example.com",  # pragma: allowlist secret
                },
                "must not contain credentials",
            ),
            (
                {"prow_job_name": "my-job", "build_id": "1", "prow_url": "not-a-url"},
                "https://",
            ),
            (
                {
                    "prow_job_name": "my-job",
                    "build_id": "1",
                    "gcs_prefix": "../../other-bucket/sensitive-data",
                },
                "must not contain",
            ),
            (
                {
                    "prow_job_name": "my-job",
                    "build_id": "1",
                    "gcs_prefix": "logs/my-job/../../../etc/passwd",
                },
                "must not contain",
            ),
            (
                {
                    "prow_job_name": "my-job",
                    "build_id": "1",
                    "gcs_prefix": "logs/my job/with spaces",
                },
                "invalid characters",
            ),
            (
                {
                    "prow_job_name": "my-job",
                    "build_id": "1",
                    "gcs_prefix": "pr-logs/pull/kubevirt_kubevirt/17598/pull-kubevirt-fuzz/123",
                },
                "must end with",
            ),
        ],
    )
    def test_invalid_prow_requests_rejected(self, kwargs: dict, err_match: str) -> None:
        with pytest.raises(ValueError, match=err_match):
            UnifiedAnalyzeRequest(type="prow", **kwargs)


# ---------------------------------------------------------------------------
# Context formatting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("metadata", "build_url", "expected_substrings", "absent_substrings"),
    [
        pytest.param(
            {
                "job_type": "presubmit",
                "org": "kubevirt",
                "repo": "kubevirt",
                "base_ref": "main",
                "pr_number": 17509,
                "pr_author": "dev-user",
                "state": "failure",
            },
            "https://prow.example.com/view/gs/bucket/path",
            [
                "presubmit (PR check)",
                "PR: kubevirt/kubevirt#17509",
                "PR Author: dev-user",
                "main",
                "FAILURE",
                "https://prow.example.com",
            ],
            ["PRs:"],
            id="presubmit",
        ),
        pytest.param(
            {
                "job_type": "periodic",
                "org": "kubevirt",
                "repo": "kubevirt",
                "base_ref": "main",
                "state": "failure",
            },
            None,
            ["periodic (scheduled)", "kubevirt/kubevirt"],
            ["#"],
            id="periodic",
        ),
        pytest.param(
            {
                "job_type": "batch",
                "org": "kubevirt",
                "repo": "kubevirt",
                "pr_number": 101,
                "pr_author": "alice",
                "additional_prs": [
                    {"number": 102, "author": "bob"},
                    {"number": 103, "author": "charlie"},
                ],
                "state": "failure",
            },
            None,
            [
                "batch (merge queue)",
                "PRs: kubevirt/kubevirt#101, kubevirt/kubevirt#102, kubevirt/kubevirt#103",
                "PR Authors: alice, bob, charlie",
            ],
            [],
            id="batch",
        ),
        pytest.param({}, None, [], [], id="empty_dict"),
        pytest.param(None, None, [], [], id="none"),
    ],
)
def test_format_prow_context(
    metadata: dict | None,
    build_url: str | None,
    expected_substrings: list[str],
    absent_substrings: list[str],
) -> None:
    result = (
        _format_prow_context(metadata, build_url)
        if build_url
        else _format_prow_context(metadata)
    )
    if not metadata:
        assert result == ""
    for sub in expected_substrings:
        assert sub in result
    for sub in absent_substrings:
        assert sub not in result


# ---------------------------------------------------------------------------
# Artifact prioritization, downloading, security, and lifecycle
# ---------------------------------------------------------------------------


class TestArtifactPrioritization:
    """Failing-step artifacts download before passing/gather artifacts."""

    _PREFIX = "logs/job/1/artifacts/"

    def test_orders_failing_then_passing_then_gather(self) -> None:
        objects = [
            {"name": f"{self._PREFIX}gather-extra/metrics.tar.gz"},
            {"name": f"{self._PREFIX}step-pass/pod.log"},
            {"name": f"{self._PREFIX}step-fail/events.json"},
            {"name": f"{self._PREFIX}gather-audit-logs/audit.log"},
            {"name": f"{self._PREFIX}step-fail/pod.log"},
        ]
        ordered = _prioritize_artifacts(objects, self._PREFIX, {"step-fail"})
        assert [o["name"].removeprefix(self._PREFIX) for o in ordered] == [
            "step-fail/events.json",
            "step-fail/pod.log",
            "step-pass/pod.log",
            "gather-extra/metrics.tar.gz",
            "gather-audit-logs/audit.log",
        ]
        assert objects[0]["name"].endswith("gather-extra/metrics.tar.gz")

    @pytest.mark.parametrize(
        ("prowjob_json", "items", "expected_order"),
        [
            pytest.param(
                PROWJOB_JSON_STEPS,
                [
                    {"name": "logs/job/1/artifacts/step-fail/junit.xml", "size": "100"},
                    {"name": "logs/job/1/artifacts/step-pass/junit.xml", "size": "100"},
                    {"name": "logs/job/1/artifacts/step-pass/pod.log", "size": "8"},
                    {
                        "name": "logs/job/1/artifacts/gather-extra/metrics.tar.gz",
                        "size": "8",
                    },
                    {"name": "logs/job/1/artifacts/step-fail/pod.log", "size": "8"},
                ],
                [
                    "step-fail/pod.log",
                    "step-pass/pod.log",
                    "gather-extra/metrics.tar.gz",
                ],
                id="failing_step_first",
            ),
            pytest.param(
                PROWJOB_JSON_SHARED_STEPS,
                [
                    {
                        "name": "logs/job/1/artifacts/junit/junit_results.xml",
                        "size": "500",
                    },
                    {"name": "logs/job/1/artifacts/e2e/events.json", "size": "8"},
                    {"name": "logs/job/1/artifacts/gather/pod.log", "size": "8"},
                    {"name": "logs/job/1/artifacts/junit/aggregate.log", "size": "8"},
                ],
                ["e2e/events.json", "gather/pod.log", "junit/aggregate.log"],
                id="shared_junit_dir_not_step",
            ),
            pytest.param(
                None,
                [
                    {"name": "logs/job/1/artifacts/a-other/pod.log", "size": "8"},
                    {
                        "name": "logs/job/1/artifacts/t-test/junit_results.xml",
                        "size": "500",
                    },
                    {"name": "logs/job/1/artifacts/t-test/pod.log", "size": "8"},
                ],
                ["t-test/pod.log", "a-other/pod.log"],
                id="missing_prowjob_still_prioritizes_step",
            ),
        ],
    )
    async def test_fetch_download_priority_order(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        prowjob_json: str | None,
        items: list[dict],
        expected_order: list[str],
    ) -> None:
        _patch_mkdtemp(tmp_path, monkeypatch, disable_cleanup=True)
        downloaded: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("prowjob.json"):
                return (
                    httpx.Response(200, text=prowjob_json)
                    if prowjob_json
                    else httpx.Response(404)
                )
            if "/storage/v1/" in url:
                return httpx.Response(200, json={"items": items})
            if url.endswith("step-pass/junit.xml"):
                return httpx.Response(200, text=JUNIT_XML_NO_FAILURES)
            if url.endswith(".xml"):
                return httpx.Response(200, text=JUNIT_XML_WITH_FAILURES)
            if url.endswith(("build-log.txt", "finished.json")):
                return httpx.Response(404)
            downloaded.append(url.split(f"/{self._PREFIX}", 1)[1])
            return httpx.Response(200, content=b"artifact")

        source = _make_source(
            job_name="job", build_id="1", gcs_bucket="bucket", gcs_prefix="logs/job/1"
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await source._fetch_with_client(client)

        assert result.failures
        assert downloaded == expected_order

    async def test_junit_survives_object_cap_and_honors_configurable_limits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_mkdtemp(tmp_path, monkeypatch, disable_cleanup=True)
        items = [
            {"name": f"{self._PREFIX}a/big.bin", "size": "2000000"},
            {"name": f"{self._PREFIX}a/one.bin", "size": "600000"},
            {"name": f"{self._PREFIX}a/two.bin", "size": "600000"},
            {"name": f"{self._PREFIX}a/three.bin", "size": "600000"},
            {"name": f"{self._PREFIX}step/JUNIT_results.xml", "size": "500"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/storage/v1/" in url:
                return httpx.Response(200, json={"items": items})
            if url.endswith("step/JUNIT_results.xml"):
                return httpx.Response(200, text=JUNIT_XML_WITH_FAILURES)
            if url.endswith(".bin"):
                return httpx.Response(200, content=b"x" * 600_000)
            return httpx.Response(404)

        source = _make_source(
            job_name="job",
            build_id="1",
            gcs_bucket="bucket",
            gcs_prefix="logs/job/1",
            artifacts_max_objects=3,
            artifact_max_file_size_mb=1,
            artifacts_max_size_mb=1,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await source._fetch_with_client(client)

        assert result.failures, "JUnit file must survive non-JUnit object cap"
        assert result.extract_path is not None
        assert sorted(p.name for p in (result.extract_path / "a").iterdir()) == [
            "one.bin"
        ]
        assert any("big.bin" in w for w in result.warnings)
        assert any("max 3 objects" in w for w in result.warnings)

    @pytest.mark.parametrize(
        ("items", "expect_failures"),
        [
            ([{"name": "logs/job/1/artifacts/step-fail/junit_results.xml"}], True),
            ([{"name": "logs/job/1/artifacts/t-test/pod.log"}], False),
        ],
    )
    async def test_artifacts_disabled_skips_listing_without_false_warning(
        self, items: list[dict], expect_failures: bool
    ) -> None:
        listing_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal listing_calls
            url = str(request.url)
            if "/storage/v1/" in url:
                listing_calls += 1
                return httpx.Response(200, json={"items": items})
            if url.endswith("junit_results.xml"):
                return httpx.Response(200, text=JUNIT_XML_WITH_FAILURES)
            return httpx.Response(404)

        source = _make_source(
            job_name="job",
            build_id="1",
            gcs_bucket="bucket",
            gcs_prefix="logs/job/1",
            get_job_artifacts=False,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await source._fetch_with_client(client)

        assert listing_calls == 1
        assert bool(result.failures) is expect_failures
        assert result.artifacts_context == "" and result.extract_path is None
        assert not any("No Prow build artifacts" in w for w in result.warnings)


class TestDownloadGcsArtifacts:
    """Tests for _download_gcs_artifacts budgets, resilience, and path-traversal refusal."""

    async def test_downloads_preserving_structure_and_budgets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_mkdtemp(tmp_path, monkeypatch)

        # 1. Preserves nested directory structure
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "pod.log" in url:
                return httpx.Response(200, content=b"pod log content")
            if "events.json" in url:
                return httpx.Response(200, content=b'{"events": []}')
            return httpx.Response(404)

        artifacts = [
            {"name": "logs/job/1/artifacts/gather/pod.log", "size": "15"},
            {"name": "logs/job/1/artifacts/e2e/events.json", "size": "14"},
        ]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await _download_gcs_artifacts(
                client, "bucket", artifacts, "logs/job/1/artifacts/"
            )
            assert (
                await _download_gcs_artifacts(client, "bucket", [], "prefix/") is None
            )
        assert res is not None
        assert (res / "gather" / "pod.log").read_bytes() == b"pod log content"
        assert (res / "e2e" / "events.json").read_bytes() == b'{"events": []}'

        # 2. Single-file size cap & total byte budget & all-404 -> None
        warnings: list[str] = []
        transport = httpx.MockTransport(
            lambda req: httpx.Response(200, content=b"x" * 60)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            res_cap = await _download_gcs_artifacts(
                client,
                "bucket",
                [
                    {"name": "prefix/big.bin", "size": "999999999"},
                    {"name": "prefix/a.txt", "size": "60"},
                    {"name": "prefix/b.txt", "size": "60"},
                ],
                "prefix/",
                max_single_bytes=100,
                max_total_bytes=100,
                warnings=warnings,
            )
        assert res_cap is not None
        assert not (res_cap / "big.bin").exists()
        assert (res_cap / "a.txt").exists() and not (res_cap / "b.txt").exists()
        assert any("big.bin" in w for w in warnings)
        assert any("budget" in w.lower() for w in warnings)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(404))
        ) as client:
            assert (
                await _download_gcs_artifacts(
                    client,
                    "bucket",
                    [{"name": "prefix/missing.txt", "size": "10"}],
                    "prefix/",
                )
                is None
            )

    @pytest.mark.parametrize("failure_mode", ["write_oserror", "http_500"])
    async def test_errors_warn_and_continue_remaining_artifacts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
    ) -> None:
        _patch_mkdtemp(tmp_path, monkeypatch)
        if failure_mode == "write_oserror":
            orig_write = Path.write_bytes

            def flaky_write(self: Path, data: bytes) -> int:
                if self.name == "bad.txt":
                    raise OSError(28, "No space left on device")
                return orig_write(self, data)

            monkeypatch.setattr(Path, "write_bytes", flaky_write)

        def handler(request: httpx.Request) -> httpx.Response:
            if failure_mode == "http_500" and "bad.txt" in str(request.url):
                return httpx.Response(500)
            return httpx.Response(200, content=b"ok-data")

        warnings: list[str] = []
        artifacts = [
            {"name": "prefix/bad.txt", "size": "7"},
            {"name": "prefix/good.txt", "size": "7"},
        ]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await _download_gcs_artifacts(
                client, "bucket", artifacts, "prefix/", warnings=warnings
            )
        assert result is not None
        assert not (result / "bad.txt").exists()
        assert (result / "good.txt").read_bytes() == b"ok-data"
        assert any("bad.txt" in w for w in warnings)

    @pytest.mark.parametrize(
        "unsafe_name",
        ["prefix/../../../etc/passwd", "/etc/passwd"],
    )
    async def test_rejects_path_traversal_and_absolute_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe_name: str
    ) -> None:
        _patch_mkdtemp(tmp_path, monkeypatch)
        transport = httpx.MockTransport(
            lambda req: httpx.Response(200, content=b"evil")
        )
        async with httpx.AsyncClient(transport=transport) as client:
            result = await _download_gcs_artifacts(
                client, "bucket", [{"name": unsafe_name, "size": "4"}], "prefix/"
            )
        assert result is None


class TestProwSourceArtifacts:
    """Integration tests for ProwSource artifact download, JUnit exclusion, and cleanup."""

    async def test_artifacts_downloaded_excluding_junit_and_cleaned_up_idempotently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_mkdtemp(tmp_path, monkeypatch)
        source = _make_source()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_make_artifact_handler())
        ) as client:
            result = await source._fetch_with_client(client)

        assert "build-artifacts" in result.artifacts_context
        assert len(result.failures) == 2
        assert result.extract_path is not None and result.extract_path.exists()
        assert not (result.extract_path / "junit" / "junit_results.xml").exists()
        assert (result.extract_path / "gather" / "pod.log").exists()

        extract_path = result.extract_path
        source.cleanup()
        assert not extract_path.exists() and source._extract_path is None
        source.cleanup()  # idempotent second call

    async def test_artifact_download_failure_warns_without_failing_fetch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_mkdtemp(tmp_path, monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/storage/v1/b/" in url:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {"name": "logs/my-job/42/artifacts/fail.log", "size": "10"}
                        ]
                    },
                )
            if url.endswith("finished.json"):
                return httpx.Response(200, text=FINISHED_JSON_FAILURE)
            if url.endswith("fail.log"):
                return httpx.Response(500)
            return httpx.Response(404)

        source = _make_source()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await source._fetch_with_client(client)

        assert result.artifacts_context == "" and result.extract_path is None
        assert any("fail.log" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# GitHub PR diff fetching & ProwSource.prepare_workspace()
# ---------------------------------------------------------------------------


class TestPrChangesAndWorkspace:
    """Tests for _fetch_pr_changes and ProwSource.prepare_workspace()."""

    @pytest.mark.parametrize(
        (
            "pr_resp",
            "diff_resp",
            "token",
            "expected_substrings",
            "absent_substrings",
            "expect_none",
        ),
        [
            pytest.param(
                httpx.Response(
                    200,
                    json=_pr_json(title="Fix migration bug", body="Fixes a timeout"),
                ),
                httpx.Response(200, text="diff --git a/foo.go b/foo.go\n+new line\n"),
                "ghp_secret",
                ["Fix migration bug", "Fixes a timeout", "diff --git", "+10 -2"],
                [],
                False,
                id="info_diff_and_token",
            ),
            pytest.param(
                httpx.Response(404), httpx.Response(404), "", [], [], True, id="404"
            ),
            pytest.param(
                httpx.Response(200, json=_pr_json(title="Big PR")),
                httpx.Response(200, text="x" * 600_000),
                "",
                ["x" * 600_000],
                ["TRUNCATED"],
                False,
                id="large_diff_untruncated",
            ),
            pytest.param(
                httpx.Response(200, json=_pr_json(title="Good PR")),
                httpx.Response(500),
                "",
                ["Good PR"],
                ["diff --git"],
                False,
                id="diff_500_keeps_metadata",
            ),
        ],
    )
    async def test_fetch_pr_changes(
        self,
        pr_resp: httpx.Response,
        diff_resp: httpx.Response,
        token: str,
        expected_substrings: list[str],
        absent_substrings: list[str],
        expect_none: bool,
    ) -> None:
        captured_headers: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_headers.update(dict(request.headers))
            return diff_resp if "diff" in request.headers.get("accept", "") else pr_resp

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await _fetch_pr_changes(
                "org", "repo", 42, github_token=token, _client=client
            )
        if expect_none:
            assert result is None
        else:
            assert result is not None
            for sub in expected_substrings:
                assert sub in result
            for sub in absent_substrings:
                assert sub not in result
            if token:
                assert captured_headers.get("authorization") == f"Bearer {token}"

    @pytest.mark.parametrize(
        ("org", "repo", "pr_number"),
        [
            ("../../evil", "repo", 1),
            ("org", "../evil", 1),
            ("org", "repo", -1),
            ("org", "repo", "../../evil"),
        ],
    )
    async def test_fetch_pr_changes_rejects_unsafe_inputs(
        self, org: str, repo: str, pr_number: object
    ) -> None:
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json=_pr_json()))
        async with httpx.AsyncClient(transport=transport) as client:
            assert await _fetch_pr_changes(org, repo, pr_number, _client=client) is None

    async def test_prepare_workspace_metadata_modes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No metadata -> empty
        src_empty = _make_source()
        assert await src_empty.prepare_workspace() == []

        # Periodic -> prow-context.txt only
        src_periodic = _make_source()
        src_periodic._prowjob_metadata = ProwJobMetadata(
            job_type="periodic",
            org="kubevirt",
            repo="kubevirt",
            base_ref="main",
            state="success",
        )
        periodic_files = await src_periodic.prepare_workspace()
        assert [f.filename for f in periodic_files] == ["prow-context.txt"]
        assert (
            "periodic" in periodic_files[0].content
            and "kubevirt" in periodic_files[0].content
        )

        # Presubmit -> prow-context.txt + pr-changes.diff
        src_pre = _make_source()
        src_pre._prowjob_metadata = ProwJobMetadata(
            job_type="presubmit",
            org="kubevirt",
            repo="kubevirt",
            base_ref="main",
            pr_number=42,
            pr_author="dev",
        )
        transport = httpx.MockTransport(
            lambda req: (
                httpx.Response(200, text="diff --git a/f b/f\n+added")
                if "diff" in req.headers.get("accept", "")
                else httpx.Response(
                    200, json=_pr_json(title="Fix bug", body="Fixes #1")
                )
            )
        )
        orig = prow_mod._fetch_pr_changes
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(
                prow_mod,
                "_fetch_pr_changes",
                lambda org, repo, pr_num, token="", **kw: orig(
                    org, repo, pr_num, token, _client=client
                ),
            )
            files = await src_pre.prepare_workspace()
        by_name = {f.filename: f.content for f in files}
        assert set(by_name) == {"prow-context.txt", "pr-changes.diff"}
        assert "Fix bug" in by_name["pr-changes.diff"]

    async def test_prepare_workspace_batch_collects_all_prs_without_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        num_extras = 15
        extras = [
            {"number": i, "author": f"dev{i}"} for i in range(100, 100 + num_extras)
        ]
        source = _make_source()
        source._prowjob_metadata = ProwJobMetadata(
            job_type="batch",
            org="kubevirt",
            repo="kubevirt",
            base_ref="main",
            pr_number=1,
            pr_author="lead",
            additional_prs=extras,
        )
        call_log: list[int] = []

        async def mock_fetch(org, repo, pr_num, token="", **kw):
            call_log.append(pr_num)
            return f"=== PR #{pr_num}: title ===\ndiff\n"

        monkeypatch.setattr(prow_mod, "_fetch_pr_changes", mock_fetch)
        files = await source.prepare_workspace()

        assert len(call_log) == 1 + num_extras and 1 in call_log
        diff_content = next(f.content for f in files if f.filename == "pr-changes.diff")
        assert "PR #1" in diff_content and "PR #114" in diff_content
        assert "skipped" not in diff_content.lower() and "cap=" not in diff_content

    @pytest.mark.parametrize("mode", ["gather_exception", "returns_none"])
    async def test_prepare_workspace_pr_fetch_failures_surface_warning(
        self, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        source = _make_source()
        if mode == "gather_exception":
            source._prowjob_metadata = ProwJobMetadata(
                job_type="batch",
                org="kubevirt",
                repo="kubevirt",
                base_ref="main",
                pr_number=1,
                pr_author="dev1",
                additional_prs=[
                    {"number": 2, "author": "dev2"},
                    {"number": 3, "author": "dev3"},
                ],
            )

            async def flaky_fetch(org, repo, pr_num, token="", **kw):
                if pr_num == 2:
                    raise httpx.ConnectError("connection refused")
                return f"=== PR #{pr_num}: title ===\ndiff\n"

            monkeypatch.setattr(prow_mod, "_fetch_pr_changes", flaky_fetch)
            files = await source.prepare_workspace()
            diff_content = next(
                f.content for f in files if f.filename == "pr-changes.diff"
            )
            assert "PR #1" in diff_content and "PR #3" in diff_content
            assert "PR #2" not in diff_content
            assert "Failed to fetch PR diff for #2" in diff_content
            assert "incomplete PR context" in diff_content
        else:
            source._prowjob_metadata = ProwJobMetadata(
                job_type="presubmit", org="kubevirt", repo="kubevirt", pr_number=99
            )

            async def none_fetch(*args, **kw):
                return None

            monkeypatch.setattr(prow_mod, "_fetch_pr_changes", none_fetch)
            files = await source.prepare_workspace()
            diff_content = next(
                f.content for f in files if f.filename == "pr-changes.diff"
            )
            assert "Failed to fetch PR diff for #99" in diff_content
            assert "incomplete PR context" in diff_content
