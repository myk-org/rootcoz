"""Tests for the Datadog v2 event exporter (issue #359, VMEDO-1256/1257).

Hermetic: httpx.AsyncClient is mocked everywhere — no real network calls.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from rootcoz import storage
from rootcoz.config import Settings
from rootcoz.exporters.base import ExportContext
from rootcoz.exporters.datadog import (
    _UNKNOWN_CLASSIFICATION,
    API_KEY_IN_APP_SLOT_ERROR,
    APP_KEY_SERVICE_TOKEN_ERROR,
    APPLICATION_KEY_ERROR,
    SERVICE_ACCESS_TOKEN_ERROR,
    DatadogExporter,
    _auth_headers,
    _tag_label,
    classify_datadog_credential,
    sanitize_tag_value,
    validate_datadog_credentials,
)
from rootcoz.storage import AI_SYSTEM_USERNAME
from tests.conftest import capture_main_logs

_API_KEY = "dd-test-key"  # pragma: allowlist secret
_APP_KEY = "b" * 40  # pragma: allowlist secret
_SAT = "ddsat_service-token"  # pragma: allowlist secret
_EVENTS_URL = "https://event-management-intake.datadoghq.eu/api/v2/events"
_SERIES_URL = "https://api.datadoghq.eu/api/v2/series"
_CLASSIFICATION_METRIC = "rootcoz.failures.classification"
_PATTERN_METRIC = "rootcoz.failures.pattern"
_METADATA_METRIC = "rootcoz.jobs.by_metadata"
_CATEGORY_METRICS = frozenset({_CLASSIFICATION_METRIC, _PATTERN_METRIC})
_EXPECTED_HEADERS = {
    "DD-API-KEY": _API_KEY,
    "DD-APPLICATION-KEY": _APP_KEY,
    "Accept": "application/json",
}
_ATTRIBUTE_KEYS = {
    "title",
    "message",
    "category",
    "timestamp",
    "aggregation_key",
    "tags",
    "attributes",
}
_V1_ONLY_FIELDS = ("priority", "source_type_name", "date_happened", "text")
_JOB_METADATA: dict[str, Any] = {
    "job_name": "e2e-suite",
    "team": "mgmt",
    "tier": "1",
    "version": "v2.1.0",
    "labels": ["pipeline"],
}


def _attributes(event: dict[str, Any]) -> dict[str, Any]:
    return event["data"]["attributes"]


def _custom(event: dict[str, Any]) -> dict[str, Any]:
    return _attributes(event)["attributes"]["custom"]


def _message(event: dict[str, Any]) -> str:
    return _attributes(event)["message"]


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _event_posts(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [post for post in posts if "series" not in post["json"]]


def _series_posts(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [post for post in posts if "series" in post["json"]]


def _scope_id(tags: list[str]) -> str:
    (scope_id,) = [tag for tag in tags if tag.startswith("rootcoz.scope_id:")]
    return scope_id


def _series_values(payload: dict[str, Any], tag_prefix: str) -> dict[str, int]:
    return {
        tag.split(":", 1)[1]: int(entry["points"][0]["value"])
        for entry in payload["series"]
        for tag in entry["tags"]
        if tag.startswith(tag_prefix)
    }


def _classification_vocabulary() -> set[str]:
    return {
        _tag_label(c)
        for c in (*storage.PRIMARY_CLASSIFICATIONS, _UNKNOWN_CLASSIFICATION)
    }


def _pattern_vocabulary() -> set[str]:
    return {
        _tag_label(p)
        for p in (
            *storage.PATTERN_CLASSIFICATIONS,
            *storage.HISTORY_CLASSIFICATIONS,
            _UNKNOWN_CLASSIFICATION,
        )
    }


def _failure(
    test_name: str = "test_login_flow",
    classification: str = "PRODUCT BUG",
    details: str = "Session expired before token refresh.",
) -> dict[str, Any]:
    return {
        "test_name": test_name,
        "error": "boom",
        "analysis": {"classification": classification, "details": details},
    }


def _console_failure(test_name: str = "e2e-suite") -> dict[str, Any]:
    return {
        **_failure(test_name=test_name),
        "error": (
            "Console-only analysis — read the mandatory console-output section "
            "in the analysis prompt before analyzing."
        ),
    }


def _context(**overrides: Any) -> ExportContext:
    params: dict[str, Any] = {
        "job_id": "job-123",
        "job_name": "e2e-suite",
        "build_number": "42",
        "jenkins_url": "https://jenkins.example.com/job/e2e-suite/42/",
        "failures": [],
        "report_url": "https://rootcoz.example.com/results/job-123",
        "pushed_by": "alice",
        "analysis_timestamp": 1735689600,
    }
    params.update(overrides)
    return ExportContext(**params)


def _exporter(**overrides: Any) -> DatadogExporter:
    params: dict[str, Any] = {
        "api_key": _API_KEY,
        "app_key": _APP_KEY,
        "site": "datadoghq.eu",
    }
    params.update(overrides)
    return DatadogExporter(**params)


def _ok_resp() -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    return resp


def _status_err(
    status: int, *, body: Any = None, raw: bytes | None = None
) -> httpx.HTTPStatusError:
    if raw is not None:
        resp = httpx.Response(status, content=raw, request=MagicMock())
    elif body is not None:
        resp = httpx.Response(status, json=body, request=MagicMock())
    else:
        resp = MagicMock()
        resp.status_code = status
    return httpx.HTTPStatusError(f"HTTP {status}", request=MagicMock(), response=resp)


def _mock_http_client(
    responses: list[Any] | None = None,
) -> tuple[MagicMock, list[dict[str, Any]]]:
    mock_client = AsyncMock()
    posts: list[dict[str, Any]] = []
    queue = list(responses) if responses is not None else []

    async def _post(url: str, json: dict[str, Any] | None = None, **kw: Any) -> Any:
        posts.append({"url": url, "json": json, **kw})
        if queue:
            result = queue.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return _ok_resp()

    mock_client.post = _post
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=mock_client), posts


async def _push(
    context: ExportContext,
    *,
    exporter_overrides: dict[str, Any] | None = None,
    responses: list[Any] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    mock_class, posts = _mock_http_client(responses=responses)
    exporter = _exporter(**(exporter_overrides or {}))
    with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
        result = await exporter.push(context)
    return result, posts


def _dd_settings(**overrides: Any) -> Settings:
    params: dict[str, Any] = {
        "datadog_api_key": _API_KEY,  # pragma: allowlist secret
        "datadog_app_key": _APP_KEY,  # pragma: allowlist secret
        "datadog_site": "datadoghq.eu",
    }
    params.update(overrides)
    return Settings(**params)


# -- Tag helpers & v2 envelope -----------------------------------------------


class TestTagHelpersAndEnvelope:
    """Tag sanitization, v2 alert envelope contract, caps, and timestamps."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("PRODUCT BUG", "PRODUCT_BUG"),
            ("e2e: suite [main]", "e2e:_suite__main"),
            ("a-b_c.d:e9", "a-b_c.d:e9"),
            ("", "unknown"),
            ("///", "unknown"),
        ],
    )
    def test_sanitize_tag_value(self, raw, expected):
        assert sanitize_tag_value(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("PRODUCT BUG", "product_bug"),
            ("CODE ISSUE", "code_issue"),
            ("known-issue", "known_issue"),
            ("NEW", "new"),
            ("", "unknown"),
        ],
    )
    def test_tag_label(self, raw, expected):
        assert _tag_label(raw) == expected

    def test_v2_envelope_alert_status_and_no_v1_fields(self):
        exporters = (
            _exporter(),
            _exporter(
                push_classifications=False,
                push_rootcoz_url=False,
                push_tracker_links=False,
            ),
        )
        for exporter in exporters:
            for failure in (_failure(), _console_failure()):
                event = exporter._build_event(_context(), failure)
                assert set(event) == {"data"}
                assert event["data"]["type"] == "event"
                attrs = _attributes(event)
                assert set(attrs) == _ATTRIBUTE_KEYS
                assert attrs["category"] == "alert"
                assert attrs["attributes"]["status"] == "error"
                assert "priority" not in attrs["attributes"]
                assert "alert_type" not in attrs
                for v1_field in _V1_ONLY_FIELDS:
                    assert v1_field not in event and v1_field not in attrs
                msg = attrs["message"]
                assert msg.startswith("%%%\n") and msg.endswith("\n%%%")
                assert "### " in msg

    @pytest.mark.parametrize(
        ("failure", "check_title_len", "check_msg_len", "expect_truncated"),
        [
            (_failure(), None, None, False),
            (_failure("t" * 600), 500, None, True),
            (_failure(details="d" * 5000), None, 4000, True),
            (
                _console_failure() | {"analysis": {"details": "d" * 5000}},
                None,
                4000,
                True,
            ),
        ],
        ids=["short", "long-title", "long-message", "long-console-message"],
    )
    def test_field_length_caps_and_markdown_closure(
        self, failure, check_title_len, check_msg_len, expect_truncated
    ):
        event = _exporter()._build_event(_context(), failure)
        title = _attributes(event)["title"]
        msg = _message(event)
        if not expect_truncated:
            assert "truncated" not in title and "truncated" not in msg
        if check_title_len is not None:
            assert len(title) == check_title_len
            assert title.endswith("… [truncated]")
        if check_msg_len is not None:
            assert len(msg) == check_msg_len
            assert msg.startswith("%%%\n") and msg.endswith("\n%%%")
            assert "… [truncated]" in msg

    @pytest.mark.parametrize(
        ("analysis_ts", "expect_tag"),
        [
            (1_000_000 - 5 * 3600, True),
            (1_000_000 - 30 * 3600, True),
            (None, False),
        ],
    )
    def test_event_timestamp_is_push_time_and_analysis_ts_tag(
        self, analysis_ts, expect_tag
    ):
        with patch("rootcoz.exporters.datadog.time.time", return_value=1_000_000.0):
            event = _exporter()._build_event(
                _context(analysis_timestamp=analysis_ts), _failure()
            )
        attrs = _attributes(event)
        assert attrs["timestamp"] == _iso(1_000_000)
        ts_tags = [
            t for t in attrs["tags"] if t.startswith("rootcoz.analysis_timestamp:")
        ]
        if expect_tag:
            assert ts_tags == [f"rootcoz.analysis_timestamp:{analysis_ts}"]
        else:
            assert ts_tags == []


# -- _build_event payload, toggles, history, reviewers, identity, clamp ------


class TestBuildEvent:
    """Payload shape, toggles, custom attributes, history/reviewers, and identity."""

    def test_default_event_shape_tags_and_message(self):
        attrs = _attributes(_exporter()._build_event(_context(), _failure()))
        assert attrs["title"] == "[PRODUCT BUG] test_login_flow (Build #42)"
        assert attrs["aggregation_key"] == "rootcoz-job-123-test_login_flow"
        assert attrs["tags"] == [
            "tfa.stage:automated",
            "job_name:e2e-suite",
            "build_number:42",
            "rootcoz.analysis_id:job-123",
            "rootcoz.analysis_timestamp:1735689600",
            "tfa.classification:product_bug",
            "pushed_by:alice",
        ]
        msg = attrs["message"]
        for expected in (
            "### test_login_flow",
            "**Classification:** PRODUCT BUG",
            "**Job:** e2e-suite (#42)",
            "https://rootcoz.example.com/results/job-123",
            "https://jenkins.example.com/job/e2e-suite/42/",
            "Session expired before token refresh.",
        ):
            assert expected in msg

    @pytest.mark.parametrize(
        ("ctx_kw", "exp_kw", "must_have", "must_lack_prefixes"),
        [
            pytest.param(
                {"child_job_name": "child job", "child_build_number": 7},
                {},
                ["child_job_name:child_job", "child_build_number:7"],
                ("service:", "env:"),
                id="child-scoped",
            ),
            pytest.param(
                {"pushed_by": ""},
                {"service": "my svc", "env": "staging eu"},
                [f"pushed_by:{AI_SYSTEM_USERNAME}", "service:my_svc", "env:staging_eu"],
                ("child_job_name:", "child_build_number:"),
                id="ai-system-fallback-and-service-env",
            ),
            pytest.param(
                {"job_metadata": dict(_JOB_METADATA)},
                {},
                ["team:mgmt", "tier:1", "version:v2.1.0"],
                (),
                id="job-metadata-full",
            ),
            pytest.param(
                {"job_metadata": {"team": "", "tier": "2"}},
                {},
                ["tier:2"],
                ("team:", "version:"),
                id="job-metadata-omits-empty",
            ),
            pytest.param(
                {},
                {},
                [],
                ("team:", "tier:", "version:", "service:", "env:", "child_job_name:"),
                id="unscoped-no-metadata",
            ),
        ],
    )
    def test_event_tag_variants(self, ctx_kw, exp_kw, must_have, must_lack_prefixes):
        tags = _attributes(
            _exporter(**exp_kw)._build_event(_context(**ctx_kw), _failure())
        )["tags"]
        for tag in must_have:
            assert tag in tags
        for prefix in must_lack_prefixes:
            assert not any(t.startswith(prefix) for t in tags)

    @pytest.mark.parametrize(
        ("ctx_kw", "failure", "expected_title", "must_have", "must_lack"),
        [
            pytest.param(
                {"report_url": "", "jenkins_url": ""},
                _failure(),
                "[PRODUCT BUG] test_login_flow (Build #42)",
                [],
                ["RootCoz report", "CI build"],
                id="without-links",
            ),
            pytest.param(
                {},
                _failure(details=""),
                "[PRODUCT BUG] test_login_flow (Build #42)",
                [],
                ["AI diagnosis"],
                id="without-details",
            ),
            pytest.param(
                {},
                {"test_name": "test_x", "error": "boom"},
                "[UNKNOWN] test_x (Build #42)",
                [],
                ["AI diagnosis"],
                id="missing-analysis-dict",
            ),
            pytest.param(
                {},
                {
                    "test_name": "test_x",
                    "error": "boom",
                    "analysis": "Plain legacy diagnosis text.",
                },
                "[UNKNOWN] test_x (Build #42)",
                ["Plain legacy diagnosis text.", "**AI diagnosis:**"],
                [],
                id="legacy-string-analysis",
            ),
            pytest.param(
                {},
                {"test_name": "test_x", "error": "boom", "analysis": "   "},
                "[UNKNOWN] test_x (Build #42)",
                [],
                ["AI diagnosis"],
                id="legacy-blank-string-analysis",
            ),
        ],
    )
    def test_message_and_analysis_edge_cases(
        self, ctx_kw, failure, expected_title, must_have, must_lack
    ):
        event = _exporter()._build_event(_context(**ctx_kw), failure)
        assert _attributes(event)["title"] == expected_title
        msg = _message(event)
        for s in must_have:
            assert s in msg
        for s in must_lack:
            assert s not in msg

    @pytest.mark.parametrize(
        ("ctx_kw", "exp_kw", "failure", "expected_custom", "expected_title", "heading"),
        [
            pytest.param(
                {},
                {},
                _failure(test_name="tests/test_x.py::test_concurrent[a-b:param]"),
                {
                    "test": {"name": "tests/test_x.py::test_concurrent[a-b:param]"},
                    "rootcoz": {"scope": "test"},
                },
                "[PRODUCT BUG] tests/test_x.py::test_concurrent[a-b:param] (Build #42)",
                "### tests/test_x.py::test_concurrent\\[a-b:param\\]",
                id="parametrized-node-id",
            ),
            pytest.param(
                {},
                {},
                _console_failure(),
                {"rootcoz": {"scope": "console"}},
                "[PRODUCT BUG] build failure (Build #42)",
                "### Build failure",
                id="console-only",
            ),
            pytest.param(
                {},
                {"push_classifications": False},
                _console_failure(),
                {"rootcoz": {"scope": "console"}},
                "build failure (Build #42)",
                "### Build failure",
                id="console-only-no-cls",
            ),
            pytest.param(
                {},
                {},
                _failure(test_name="e2e-suite"),
                {"test": {"name": "e2e-suite"}, "rootcoz": {"scope": "test"}},
                "[PRODUCT BUG] e2e-suite (Build #42)",
                "### e2e-suite",
                id="real-test-named-like-job",
            ),
            pytest.param(
                {"child_job_name": "child job", "child_build_number": 7},
                {},
                _failure(test_name="child job#7"),
                {"test": {"name": "child job#7"}, "rootcoz": {"scope": "test"}},
                "[PRODUCT BUG] child job#7 (Build #42)",
                "### child job#7",
                id="real-test-named-like-child-placeholder",
            ),
        ],
    )
    def test_custom_attributes_and_console_scope(
        self, ctx_kw, exp_kw, failure, expected_custom, expected_title, heading
    ):
        event = _exporter(**exp_kw)._build_event(_context(**ctx_kw), failure)
        assert _custom(event) == expected_custom
        assert _attributes(event)["title"] == expected_title
        assert heading in _message(event)
        assert not any(t.startswith("test_name:") for t in _attributes(event)["tags"])

    @pytest.mark.parametrize(
        ("exp_kw", "ctx_kw", "must_have_msg", "must_lack_msg", "expect_cls_tag"),
        [
            pytest.param(
                {"push_classifications": False},
                {},
                ["### test_login_flow", "**Job:** e2e-suite (#42)"],
                ["Classification"],
                False,
                id="classifications-off",
            ),
            pytest.param(
                {"push_rootcoz_url": False},
                {},
                ["CI build"],
                ["RootCoz report", "https://rootcoz.example.com/results/job-123"],
                True,
                id="rootcoz-url-off",
            ),
            pytest.param(
                {},
                {
                    "tracked_in_links": {
                        "test_login_flow": [
                            {
                                "tracked_in_url": "https://jira.example.com/browse/PROJ-1",
                                "tracked_in_type": "jira",
                            },
                            {
                                "tracked_in_url": "https://github.com/org/repo/issues/2",
                                "tracked_in_type": "github",
                            },
                            {
                                "tracked_in_url": "https://bugs.example.com/XYZ-1",
                                "tracked_in_type": "bugzilla",
                            },
                        ]
                    }
                },
                [
                    "- **Tracked in:** [Jira](https://jira.example.com/browse/PROJ-1)",
                    "- **Tracked in:** [GitHub](https://github.com/org/repo/issues/2)",
                    "- **Tracked in:** [issue](https://bugs.example.com/XYZ-1)",
                ],
                [],
                True,
                id="tracker-links-included",
            ),
            pytest.param(
                {"push_tracker_links": False},
                {
                    "tracked_in_links": {
                        "test_login_flow": [
                            {
                                "tracked_in_url": "https://jira.example.com/browse/PROJ-1",
                                "tracked_in_type": "jira",
                            }
                        ]
                    }
                },
                [],
                ["Tracked in", "https://jira.example.com/browse/PROJ-1"],
                True,
                id="tracker-links-off",
            ),
            pytest.param(
                {},
                {
                    "tracked_in_links": {
                        "test_other": [
                            {
                                "tracked_in_url": "https://jira.example.com/browse/PROJ-1",
                                "tracked_in_type": "jira",
                            }
                        ],
                        "test_login_flow": [
                            {"tracked_in_url": "", "tracked_in_type": "jira"},
                            {"tracked_in_type": "github"},
                        ],
                    }
                },
                [],
                ["Tracked in"],
                True,
                id="tracker-links-other-test-and-empty-skipped",
            ),
        ],
    )
    def test_content_toggles(
        self, exp_kw, ctx_kw, must_have_msg, must_lack_msg, expect_cls_tag
    ):
        attrs = _attributes(
            _exporter(**exp_kw)._build_event(_context(**ctx_kw), _failure())
        )
        msg = attrs["message"]
        for s in must_have_msg:
            assert s in msg
        for s in must_lack_msg:
            assert s not in msg
        has_cls = any(t.startswith("tfa.classification:") for t in attrs["tags"])
        assert has_cls is expect_cls_tag
        if not expect_cls_tag:
            assert attrs["title"] == "test_login_flow (Build #42)"

    def test_history_classifications_and_reviewers(self):
        assert DatadogExporter.needs_history_classifications is True

        # History classification ordering + failure_pattern tag normalization + not toggle-gated
        attrs = _attributes(
            _exporter()._build_event(
                _context(history_classifications={"test_login_flow": "INFRASTRUCTURE"}),
                _failure(),
            )
        )
        msg = attrs["message"]
        assert "**Failure pattern:** INFRASTRUCTURE" in msg
        assert (
            msg.index("**Classification:**")
            < msg.index("**Failure pattern:**")
            < msg.index("RootCoz report")
        )
        assert attrs["tags"].index("tfa.classification:product_bug") < attrs[
            "tags"
        ].index("tfa.failure_pattern:infrastructure")

        for raw, expected in [
            ("NEW", "new"),
            ("Intermittent Failure", "intermittent_failure"),
            ("known-issue", "known_issue"),
        ]:
            tags = _attributes(
                _exporter()._build_event(
                    _context(history_classifications={"test_login_flow": raw}),
                    _failure(),
                )
            )["tags"]
            assert f"tfa.failure_pattern:{expected}" in tags

        # History stays visible when push_classifications=False
        no_cls_msg = _message(
            _exporter(push_classifications=False)._build_event(
                _context(history_classifications={"test_login_flow": "INFRASTRUCTURE"}),
                _failure(),
            )
        )
        assert "**Failure pattern:** INFRASTRUCTURE" in no_cls_msg
        assert "Classification:**" not in no_cls_msg

        # Other test / empty omitted
        other_attrs = _attributes(
            _exporter()._build_event(
                _context(
                    history_classifications={"test_other": "CODE ISSUE"},
                    reviewed_by={"test_other": "bob"},
                ),
                _failure(),
            )
        )
        assert "Failure pattern" not in other_attrs["message"]
        assert "Reviewed by" not in other_attrs["message"]
        assert not any(
            t.startswith(("tfa.failure_pattern:", "reviewed_by:"))
            for t in other_attrs["tags"]
        )

        # Reviewer raw in message, sanitized in tag, ordered after pushed_by
        rev_attrs = _attributes(
            _exporter()._build_event(
                _context(reviewed_by={"test_login_flow": "Bob Smith!"}), _failure()
            )
        )
        assert "**Reviewed by:** Bob Smith!" in rev_attrs["message"]
        assert "reviewed_by:Bob_Smith" in rev_attrs["tags"]
        assert rev_attrs["tags"].index("pushed_by:alice") < rev_attrs["tags"].index(
            "reviewed_by:Bob_Smith"
        )

    def test_failure_and_push_identity_tags(self):
        failure = _failure() | {"id": "d6499ad2-4bff-4761-86d8-cdf3a72ac43f"}
        first = _attributes(
            _exporter()._build_event(_context(), failure, push_id="push-a")
        )
        second = _attributes(
            _exporter()._build_event(_context(), failure, push_id="push-b")
        )
        assert (
            "rootcoz.failure_id:d6499ad2-4bff-4761-86d8-cdf3a72ac43f" in first["tags"]
        )
        assert (
            "rootcoz.failure_id:d6499ad2-4bff-4761-86d8-cdf3a72ac43f" in second["tags"]
        )
        assert "rootcoz.push_id:push-a" in first["tags"]
        assert "rootcoz.push_id:push-b" in second["tags"]

        no_id_tags = _attributes(_exporter()._build_event(_context(), _failure()))[
            "tags"
        ]
        assert not any(
            t.startswith(("rootcoz.failure_id:", "rootcoz.push_id:"))
            for t in no_id_tags
        )

    async def test_one_push_run_shares_one_push_id(self):
        context = _context(
            failures=[_failure() | {"id": "f1"}, _failure("t2") | {"id": "f2"}]
        )
        _, posts1 = await _push(context)
        _, posts2 = await _push(context)

        def _push_ids(posts: list[dict[str, Any]]) -> set[str]:
            return {
                tag
                for post in _event_posts(posts)
                for tag in _attributes(post["json"])["tags"]
                if tag.startswith("rootcoz.push_id:")
            }

        ids1, ids2 = _push_ids(posts1), _push_ids(posts2)
        assert len(ids1) == 1 and len(ids2) == 1 and ids1 != ids2

    def test_aggregation_key_clamp(self):
        assert (
            _attributes(_exporter()._build_event(_context(), _failure("test_a")))[
                "aggregation_key"
            ]
            == "rootcoz-job-123-test_a"
        )

        exact_100 = "t" * (100 - len("rootcoz-job-123-"))
        assert (
            _attributes(_exporter()._build_event(_context(), _failure(exact_100)))[
                "aggregation_key"
            ]
            == f"rootcoz-job-123-{exact_100}"
        )

        base = "tests.test_module.TestClass::test_scenario_" + "y" * 100
        key_a = _attributes(
            _exporter()._build_event(_context(), _failure(base + "_one"))
        )["aggregation_key"]
        key_b = _attributes(
            _exporter()._build_event(_context(), _failure(base + "_two"))
        )["aggregation_key"]
        assert len(key_a) <= 100 and len(key_b) <= 100 and key_a != key_b
        digest_a = hashlib.sha256((base + "_one").encode("utf-8")).hexdigest()[:8]
        assert key_a.startswith("rootcoz-job-123-") and key_a.endswith(f"-{digest_a}")


# -- Credentials, validation, site normalization & connection tester ---------


class TestCredentialsSiteAndConnection:
    """Credential classification, fail-fast validation, site normalization, and probe."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("a" * 32, "api_key"),
            ("dd-test-key", "api_key"),
            ("", "api_key"),
            ("ddsat_anything", "service_token"),
            ("ddapp_anything", "application_key"),
            ("b" * 40, "application_key"),
            ("  ddsat_tok \n", "service_token"),
            ("\t" + "c" * 40 + " ", "application_key"),
        ],
    )
    def test_classify_credential_and_auth_headers(self, raw, expected):
        assert classify_datadog_credential(raw) == expected
        assert _auth_headers(f" {_API_KEY} ", f" {_APP_KEY}\n") == _EXPECTED_HEADERS

    @pytest.mark.parametrize(
        ("overrides", "expected_site", "error_exact", "error_match"),
        [
            ({"site": "https://api.datadoghq.com/"}, "datadoghq.com", None, None),
            ({"app_key": "ddapp_" + "k" * 30}, "datadoghq.eu", None, None),
            ({"app_key": "d" * 40}, "datadoghq.eu", None, None),
            ({"api_key": "  "}, None, None, "datadog_api_key is required"),
            ({"app_key": "   "}, None, None, "datadog_app_key is required"),
            (
                {"api_key": "ddapp_" + "k" * 30},  # pragma: allowlist secret
                None,
                APPLICATION_KEY_ERROR,
                None,
            ),
            ({"app_key": "a" * 32}, None, API_KEY_IN_APP_SLOT_ERROR, None),
            ({"api_key": _SAT}, None, SERVICE_ACCESS_TOKEN_ERROR, None),
            ({"app_key": _SAT}, None, APP_KEY_SERVICE_TOKEN_ERROR, None),
            ({"site": "localhost"}, None, None, "Invalid Datadog site"),
            (
                {"app_key": "", "site": "not a site!!"},
                None,
                None,
                "datadog_app_key is required",
            ),
        ],
        ids=[
            "normalized-site",
            "ddapp-app-key",
            "40hex-app-key",
            "missing-api-key",
            "missing-app-key",
            "app-key-in-api-slot",
            "api-key-in-app-slot",
            "sat-in-api-slot",
            "sat-in-app-slot",
            "invalid-site",
            "key-checked-before-site",
        ],
    )
    def test_validate_datadog_credentials(
        self, overrides, expected_site, error_exact, error_match
    ):
        params = {
            "api_key": _API_KEY,
            "app_key": _APP_KEY,
            "site": "datadoghq.eu",
            **overrides,
        }
        if expected_site is not None:
            assert validate_datadog_credentials(**params) == expected_site
        else:
            with pytest.raises(ValueError, match=error_match) as exc_info:
                validate_datadog_credentials(**params)
            if error_exact is not None:
                assert str(exc_info.value) == error_exact
        assert APP_KEY_SERVICE_TOKEN_ERROR != SERVICE_ACCESS_TOKEN_ERROR

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            (
                {"api_key": "ddsat_" + "t" * 30},  # pragma: allowlist secret
                "service access tokens",
            ),
            ({"api_key": "  ddsat_tok \n"}, "service access tokens"),
            (
                {
                    "api_key": "ddsat_tok",  # pragma: allowlist secret
                    "site": "not a site!!",
                },
                "service access tokens",
            ),
            ({"app_key": ""}, "datadog_app_key is required"),
            ({"api_key": ""}, "datadog_api_key is required"),
            ({"app_key": "", "site": "not a site!!"}, "datadog_app_key is required"),
            ({"api_key": "f" * 40}, "application keys cannot post events"),
        ],
    )
    async def test_constructor_fail_fast_never_reaches_http(self, overrides, match):
        mock_class, posts = _mock_http_client()
        with (
            patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class),
            pytest.raises(ValueError, match=match),
        ):
            _exporter(**overrides)
        assert posts == []

    @pytest.mark.parametrize(
        ("raw_site", "expected"),
        [
            ("datadoghq.eu", "datadoghq.eu"),
            ("https://datadoghq.eu", "datadoghq.eu"),
            ("api.datadoghq.eu", "datadoghq.eu"),
            ("https://api.datadoghq.eu", "datadoghq.eu"),
            ("datadoghq.eu/", "datadoghq.eu"),
            ("DDOG.US", "ddog.us"),
            ("datadoghq.eu/some/path", "datadoghq.eu"),
        ],
    )
    def test_site_normalization_valid(self, raw_site, expected):
        exp = _exporter(site=raw_site)
        assert exp._site == expected
        if expected == "datadoghq.eu":
            assert exp._events_url == _EVENTS_URL

    @pytest.mark.parametrize("bad_site", ["not a site!!", "localhost", "  ", ""])
    def test_site_normalization_invalid(self, bad_site):
        with (
            patch("rootcoz.exporters.datadog.logger") as mock_logger,
            pytest.raises(ValueError, match="Invalid Datadog site"),
        ):
            _exporter(site=bad_site)
        if bad_site == "not a site!!":
            assert mock_logger.warning.called

    @pytest.mark.parametrize(
        ("settings_kw", "expected_msg_substr", "http_error"),
        [
            ({"datadog_api_key": "f" * 40}, APPLICATION_KEY_ERROR, None),
            (
                {"datadog_api_key": "ddapp_tok"},  # pragma: allowlist secret
                APPLICATION_KEY_ERROR,
                None,
            ),
            ({"datadog_api_key": _SAT}, SERVICE_ACCESS_TOKEN_ERROR, None),
            ({"datadog_app_key": None}, "datadog_app_key", None),
            ({}, "API key rejected", "authentication failed (HTTP 401)"),
        ],
        ids=[
            "40hex-in-api",
            "ddapp-in-api",
            "sat-in-api",
            "missing-app-key",
            "api-key-401",
        ],
    )
    async def test_connection_tester_fail_fast_and_rejection(
        self, settings_kw, expected_msg_substr, http_error
    ):
        from rootcoz.main import _IntegrationTestError, _test_datadog_connection

        if http_error is not None:
            mock_get = AsyncMock(side_effect=_IntegrationTestError(http_error))
        else:
            mock_get = AsyncMock()

        with patch("rootcoz.main._integration_test_get_json", mock_get):
            result = await _test_datadog_connection(_dd_settings(**settings_kw))

        assert result["ok"] is False
        assert expected_msg_substr in result["message"]
        if http_error is None:
            mock_get.assert_not_awaited()

    async def test_connection_tester_valid_and_keys_never_echoed(self):
        from rootcoz.main import _test_datadog_connection

        with patch(
            "rootcoz.main._integration_test_get_json",
            new_callable=AsyncMock,
            return_value={"valid": True},
        ) as mock_get:
            result = await _test_datadog_connection(_dd_settings())

        assert result["ok"] is True
        assert result["details"] == {"site": "datadoghq.eu"}
        assert [c.args[0] for c in mock_get.await_args_list] == [
            "https://api.datadoghq.eu/api/v1/validate",
        ]
        assert mock_get.await_args.kwargs["headers"] == _EXPECTED_HEADERS
        assert "application key present" in result["message"]
        # DO NOT CUT: Datadog keys must never be echoed in test-connection output.
        assert _API_KEY not in str(result)
        assert _APP_KEY not in str(result)


# -- Push execution, errors, auth fail-fast, circuit breaker -----------------


class TestPushExecution:
    """HTTP dispatch, per-event error isolation, API detail parsing, and guards."""

    async def test_empty_failures_resets_gauges_and_tolerates_series_error(self):
        result, posts = await _push(_context())
        assert result.success is False
        assert _event_posts(posts) == []
        assert len(_series_posts(posts)) == 1
        payload = _series_posts(posts)[0]["json"]
        for prefix in ("tfa.classification:", "tfa.failure_pattern:"):
            assert set(_series_values(payload, prefix).values()) == {0}
        assert result.details == {
            "pushed": 0,
            "total": 0,
            "errors": [],
            "skipped": 0,
            "series": len(payload["series"]),
            "series_error": None,
        }
        assert result.message == "No failures to push to Datadog."

        # Metrics transport failure on empty push is recorded, not raised
        err_res, err_posts = await _push(
            _context(), responses=[httpx.RequestError("Connection refused")]
        )
        assert len(_series_posts(err_posts)) == 1
        assert err_res.success is False
        assert err_res.details["series"] == 0
        assert "metric series" in err_res.details["series_error"]

    async def test_push_events_headers_custom_site_and_fallback_timestamp(self):
        context = _context(
            failures=[
                _failure("test_a"),
                _failure("test_b", classification="INFRASTRUCTURE"),
                _failure("test_c", classification="CODE ISSUE"),
            ]
        )
        result, posts = await _push(context)
        assert result.success is True
        assert result.details["pushed"] == 3 and result.details["total"] == 3
        ev_posts = _event_posts(posts)
        assert len(ev_posts) == 3
        assert ev_posts[0]["url"] == _EVENTS_URL
        assert ev_posts[0]["headers"] == _EXPECTED_HEADERS
        assert [_attributes(p["json"])["title"] for p in ev_posts] == [
            "[PRODUCT BUG] test_a (Build #42)",
            "[INFRASTRUCTURE] test_b (Build #42)",
            "[CODE ISSUE] test_c (Build #42)",
        ]

        # Custom site & fallback push timestamp when analysis_timestamp is None
        with patch("rootcoz.exporters.datadog.time.time", return_value=12345.0):
            _, custom_posts = await _push(
                _context(failures=[_failure()], analysis_timestamp=None),
                exporter_overrides={"site": "ddog.us"},
            )
        assert (
            custom_posts[0]["url"]
            == "https://event-management-intake.ddog.us/api/v2/events"
        )
        assert _attributes(custom_posts[0]["json"])["timestamp"] == _iso(12345)

    @pytest.mark.parametrize(
        (
            "failures",
            "responses",
            "expected_pushed",
            "expected_err_substr",
            "expected_posts",
        ),
        [
            ([_failure()], [_status_err(500)], 0, "HTTP 500", 1),
            (
                [_failure()],
                [httpx.RequestError("Connection refused")],
                0,
                "test_login_flow",
                1,
            ),
            (
                [_failure("test_a"), _failure("test_b")],
                [httpx.RequestError("boom")],
                1,
                "test_a",
                2,
            ),
            (["not-a-dict", _failure()], None, 1, "non-dict", 1),
        ],
        ids=["http-500", "network-err", "partial-failure-continues", "non-dict-entry"],
    )
    async def test_push_per_event_errors_recorded_not_raised(
        self, failures, responses, expected_pushed, expected_err_substr, expected_posts
    ):
        result, posts = await _push(_context(failures=failures), responses=responses)
        assert len(_event_posts(posts)) == expected_posts
        assert result.details["pushed"] == expected_pushed
        assert result.details["skipped"] == 0
        assert len(result.details["errors"]) == 1
        assert expected_err_substr in result.details["errors"][0]

    @pytest.mark.parametrize(
        ("body", "raw", "expected_error"),
        [
            pytest.param(
                {
                    "errors": [
                        {
                            "detail": "Missing required attribute in body",
                            "source": {"pointer": "/data/attributes/attributes/status"},
                            "title": "Bad Request",
                        }
                    ]
                },
                None,
                "Failed to emit Datadog event for 'test_login_flow' (HTTP 400: Missing required attribute in body at /data/attributes/attributes/status)",
                id="detail-and-pointer",
            ),
            pytest.param(
                {"errors": [{"title": "Bad Request", "status": "400"}]},
                None,
                "Failed to emit Datadog event for 'test_login_flow' (HTTP 400: Bad Request)",
                id="title-fallback",
            ),
            pytest.param(
                {"errors": [{"source": {"pointer": "/data/attributes/title"}}]},
                None,
                "Failed to emit Datadog event for 'test_login_flow' (HTTP 400: /data/attributes/title)",
                id="pointer-only",
            ),
            *[
                pytest.param(
                    None,
                    raw,
                    "Failed to emit Datadog event for 'test_login_flow' (HTTP 400)",
                    id=f"raw-{i}",
                )
                for i, raw in enumerate((b"", b"not json", b"<html>400</html>"))
            ],
            *[
                pytest.param(
                    body,
                    None,
                    "Failed to emit Datadog event for 'test_login_flow' (HTTP 400)",
                    id=f"unusable-{i}",
                )
                for i, body in enumerate(
                    (
                        {"errors": []},
                        {"errors": "nope"},
                        {"errors": ["nope"]},
                        {"errors": [{}]},
                        {"message": "x"},
                        [],
                    )
                )
            ],
        ],
    )
    async def test_api_error_detail_parsing(
        self, caplog: pytest.LogCaptureFixture, body, raw, expected_error
    ):
        from rootcoz.exporters.datadog import logger as datadog_logger

        with capture_main_logs(caplog, logger=datadog_logger):
            result, _ = await _push(
                _context(failures=[_failure()]),
                responses=[_status_err(400, body=body, raw=raw)],
            )
        assert result.details["errors"] == [expected_error]
        if (
            body
            and isinstance(body, dict)
            and body.get("errors")
            and isinstance(body["errors"], list)
            and body["errors"]
            and isinstance(body["errors"][0], dict)
            and body["errors"][0].get("detail")
        ):
            assert any(
                "Missing required attribute in body at /data/attributes/attributes/status"
                in r.getMessage()
                for r in caplog.records
            )

    @pytest.mark.parametrize(
        (
            "responses",
            "failures",
            "expected_posts",
            "expected_pushed",
            "expected_skipped",
            "expected_status",
        ),
        [
            (
                [_status_err(401)],
                [_failure("a"), _failure("b"), _failure("c")],
                1,
                0,
                2,
                "HTTP 401",
            ),
            ([_status_err(403)], [_failure("a"), _failure("b")], 1, 0, 1, "HTTP 403"),
            (
                [_ok_resp(), _status_err(401)],
                [_failure("a"), _failure("b")],
                2,
                1,
                0,
                "HTTP 401",
            ),
        ],
        ids=["401-aborts", "403-aborts", "abort-after-success"],
    )
    async def test_auth_fail_fast(
        self,
        responses,
        failures,
        expected_posts,
        expected_pushed,
        expected_skipped,
        expected_status,
    ):
        result, posts = await _push(_context(failures=failures), responses=responses)
        assert len(posts) == expected_posts
        assert _series_posts(posts) == []
        assert result.success is False
        assert result.details["pushed"] == expected_pushed
        assert result.details["skipped"] == expected_skipped
        assert "credentials" in result.message and expected_status in result.message

    async def test_circuit_breaker_trips_and_resets_on_success(self):
        # 5 consecutive network failures break the loop and skip remaining 2
        res_trip, posts_trip = await _push(
            _context(failures=[_failure(f"t_{i}") for i in range(7)]),
            responses=[httpx.RequestError("boom")] * 7,
        )
        assert len(_event_posts(posts_trip)) == 5
        assert res_trip.details["skipped"] == 2
        assert "consecutive failed events" in res_trip.message

        # Non-dict entries also count toward the 5-failure breaker
        res_nondict, posts_nondict = await _push(
            _context(failures=["not-a-dict"] * 5 + [_failure("t_ok")])
        )
        assert _event_posts(posts_nondict) == []
        assert res_nondict.details["skipped"] == 1

        # Interleaved success resets consecutive counter
        res_reset, posts_reset = await _push(
            _context(failures=[_failure(f"t_{i}") for i in range(8)]),
            responses=[
                httpx.RequestError("b"),
                httpx.RequestError("b"),
                httpx.RequestError("b"),
                httpx.RequestError("b"),
                _ok_resp(),
                httpx.RequestError("b"),
                httpx.RequestError("b"),
                _ok_resp(),
            ],
        )
        assert len(_event_posts(posts_reset)) == 8
        assert res_reset.details["pushed"] == 2 and res_reset.details["skipped"] == 0


# -- Series scoreboard & job metadata metric ---------------------------------


class TestSeriesAndMetadataMetrics:
    """Per-category gauges, child scope hashing, and job-metadata count series."""

    async def test_series_envelope_bounded_vocabulary_and_event_tag_parity(self):
        context = _context(
            failures=[_failure()],
            history_classifications={"test_login_flow": "KNOWN_BUG"},
        )
        with patch("rootcoz.exporters.datadog.time.time", return_value=1_700_000_000.0):
            result, posts = await _push(
                context, exporter_overrides={"service": "my svc", "env": "prod"}
            )
        series_posts = _series_posts(posts)
        assert len(series_posts) == 1
        assert series_posts[0]["url"] == _SERIES_URL
        assert series_posts[0]["headers"] == _EXPECTED_HEADERS
        payload = series_posts[0]["json"]
        assert {e["metric"] for e in payload["series"]} == {
            *_CATEGORY_METRICS,
            _METADATA_METRIC,
        }
        assert result.details["series"] == len(payload["series"])

        for entry in payload["series"]:
            is_meta = entry["metric"] == _METADATA_METRIC
            assert entry["type"] == (1 if is_meta else 3)
            if is_meta:
                assert entry["interval"] == 1
                assert set(entry) == {"metric", "type", "interval", "points", "tags"}
            else:
                assert set(entry) == {"metric", "type", "points", "tags"}
                assert entry["tags"][:2] == ["job_name:e2e-suite", "build_number:42"]
                assert len(entry["tags"]) == 3
            assert entry["points"] == [
                {"timestamp": 1_700_000_000, "value": entry["points"][0]["value"]}
            ]
            assert isinstance(entry["points"][0]["value"], float)

        cls_vals = _series_values(payload, "tfa.classification:")
        pat_vals = _series_values(payload, "tfa.failure_pattern:")
        assert set(cls_vals) == _classification_vocabulary()
        assert set(pat_vals) == _pattern_vocabulary()
        assert cls_vals["product_bug"] == 1 and cls_vals["code_issue"] == 0
        assert pat_vals["known_bug"] == 1 and {"new", "intermittent", "flaky"} <= set(
            pat_vals
        )

        # Event & metric tags use identical strings and timestamps
        event = _event_posts(posts)[0]["json"]
        assert _attributes(event)["timestamp"] == _iso(1_700_000_000)
        event_tags = _attributes(event)["tags"]
        metric_tags = [t for e in payload["series"] for t in e["tags"]]
        for tag in ("tfa.classification:product_bug", "tfa.failure_pattern:known_bug"):
            assert tag in event_tags and tag in metric_tags
        assert "rootcoz.scope_id:" not in " ".join(metric_tags)

    async def test_child_scoped_series_counts_and_scope_id_invariants(self):
        context = _context(
            child_job_name="child job",
            child_build_number=7,
            failures=[
                _failure("test_a", classification="CODE ISSUE"),
                _failure("test_b", classification="CODE ISSUE"),
                _failure("test_c", classification="INFRASTRUCTURE"),
            ],
            history_classifications={
                "test_a": "FLAKY",
                "test_b": "FLAKY",
                "test_c": "INFRASTRUCTURE",
            },
        )
        _, posts = await _push(context)
        payload = _series_posts(posts)[0]["json"]
        assert _series_values(payload, "tfa.classification:")["code_issue"] == 2
        assert _series_values(payload, "tfa.classification:")["infrastructure"] == 1
        assert _series_values(payload, "tfa.failure_pattern:")["flaky"] == 2

        expected_scope = (
            f"rootcoz.scope_id:{hashlib.sha256(b'child job\x007').hexdigest()}"
        )
        for entry in payload["series"]:
            if entry["metric"] == _METADATA_METRIC:
                continue
            assert entry["tags"][:5] == [
                "job_name:e2e-suite",
                "build_number:42",
                "child_job_name:child_job",
                "child_build_number:7",
                expected_scope,
            ]
        # Event carries exact same scope_id tag
        assert expected_scope in _attributes(_event_posts(posts)[0]["json"])["tags"]

        # Colliding sanitized child names must produce distinct scope IDs, stable across pushes
        ids = []
        for child_name in ("linux/py311", "linux_py311", "linux/py311"):
            _, p = await _push(
                _context(
                    child_job_name=child_name,
                    child_build_number=3,
                    failures=[_failure()],
                )
            )
            tags = _series_posts(p)[0]["json"]["series"][0]["tags"]
            assert "child_job_name:linux_py311" in tags
            ids.append(_scope_id(tags))
        assert ids[0] != ids[1] and ids[0] == ids[2]

    @pytest.mark.parametrize(
        "case",
        ["series-422", "series-net-err", "cls-toggle-off", "out-of-vocab", "non-dict"],
    )
    async def test_series_edge_cases(self, case):
        if case == "series-422":
            res, posts = await _push(
                _context(failures=[_failure()]),
                responses=[
                    _ok_resp(),
                    _status_err(
                        422, body={"errors": [{"detail": "No series payload"}]}
                    ),
                ],
            )
            assert len(_event_posts(posts)) == 1 and res.details["pushed"] == 1
            assert (
                res.details["series"] == 0
                and "No series payload" in res.details["series_error"]
            )
            assert res.success is False
        elif case == "series-net-err":
            res, _ = await _push(
                _context(failures=[_failure()]),
                responses=[_ok_resp(), httpx.RequestError("Connection refused")],
            )
            assert res.details["pushed"] == 1 and res.details["series"] == 0
            assert "metric series" in res.details["series_error"]
        elif case == "cls-toggle-off":
            _, posts = await _push(
                _context(failures=[_failure()]),
                exporter_overrides={"push_classifications": False},
            )
            cls_vals = _series_values(
                _series_posts(posts)[0]["json"], "tfa.classification:"
            )
            assert set(cls_vals) == _classification_vocabulary() and set(
                cls_vals.values()
            ) == {0}
        elif case == "out-of-vocab":
            res, posts = await _push(
                _context(
                    failures=[_failure(classification="MYSTERY BUG")],
                    history_classifications={"test_login_flow": "WEIRD PATTERN"},
                )
            )
            payload = _series_posts(posts)[0]["json"]
            assert _series_values(payload, "tfa.classification:")["unknown"] == 1
            assert _series_values(payload, "tfa.failure_pattern:")["unknown"] == 1
            assert (
                res.details["series"]
                == len(_classification_vocabulary()) + len(_pattern_vocabulary()) + 1
            )
            assert (
                "tfa.classification:mystery_bug"
                in _attributes(_event_posts(posts)[0]["json"])["tags"]
            )
        else:
            _, posts = await _push(_context(failures=["not-a-dict", _failure()]))
            assert (
                sum(
                    _series_values(
                        _series_posts(posts)[0]["json"], "tfa.classification:"
                    ).values()
                )
                == 1
            )

    async def test_job_metadata_metric_invariants(self):
        def _meta(series):
            return [e for e in series if e["metric"] == _METADATA_METRIC]

        def _cats(series):
            return [e for e in series if e["metric"] in _CATEGORY_METRICS]

        # Full metadata + child-scoped push: one count point in single request, no job/scope tags
        _, posts = await _push(
            _context(
                failures=[_failure()],
                child_job_name="child job",
                child_build_number=7,
                job_metadata=dict(_JOB_METADATA),
            )
        )
        assert len(_series_posts(posts)) == 1
        (entry,) = _meta(_series_posts(posts)[0]["json"]["series"])
        assert entry["type"] == 1 and entry["points"][0]["value"] == 1.0
        assert entry["tags"] == ["team:mgmt", "tier:1", "version:v2.1.0"]

        # Partial/empty dimensions omitted; absent metadata emits untagged point
        partial = _meta(
            _exporter()._build_series(
                _context(
                    failures=[_failure()],
                    job_metadata={"team": "mgmt", "tier": "", "version": None},
                ),
                1_700_000_000,
            )
        )
        assert partial[0]["tags"] == ["team:mgmt"]
        empty = _meta(
            _exporter()._build_series(_context(failures=[_failure()]), 1_700_000_000)
        )
        assert empty[0]["tags"] == [] and empty[0]["points"][0]["value"] == 1.0

        # Category series are byte-identical with or without metadata
        plain = _exporter()._build_series(
            _context(failures=[_failure()]), 1_700_000_000
        )
        tagged = _exporter()._build_series(
            _context(failures=[_failure()], job_metadata=dict(_JOB_METADATA)),
            1_700_000_000,
        )
        assert _cats(plain) == _cats(tagged) and _cats(tagged)


# -- Factory, settings, secret protection & auto-push timestamp --------------


class TestFactorySettingsAndAutoPush:
    """Factory wiring, Settings enablement, secret encryption/stripping, auto-push."""

    def test_abc_registration_factory_and_available_exporters(self):
        from rootcoz.main import (
            _EXPORTER_CLASSES,
            _available_exporters,
            _create_exporter,
        )

        exp = _exporter()
        assert (exp.name, exp.display_name, exp.is_enabled) == (
            "datadog",
            "Datadog",
            True,
        )
        assert _EXPORTER_CLASSES["datadog"] is DatadogExporter

        created = _create_exporter("datadog", _dd_settings(dd_push_rootcoz_url=False))
        assert isinstance(created, DatadogExporter) and created._app_key == _APP_KEY
        assert (
            created._push_classifications is True and created._push_rootcoz_url is False
        )

        with pytest.raises(ValueError, match="disabled or not configured"):
            _create_exporter("datadog", _dd_settings(datadog_app_key=None))
        with pytest.raises(ValueError, match="disabled"):
            _create_exporter("datadog", _dd_settings(enable_datadog=False))

        for enabled in (True, False):
            mock_s = MagicMock(reportportal_enabled=False, datadog_enabled=enabled)
            dd = next(e for e in _available_exporters(mock_s) if e.name == "datadog")
            assert dd.display_name == "Datadog" and dd.enabled is enabled

    @pytest.mark.parametrize(
        ("env", "expected_enabled"),
        [
            ({}, False),
            ({"ENABLE_DATADOG": "true", "DATADOG_SITE": "datadoghq.eu"}, False),
            (
                {
                    "ENABLE_DATADOG": "true",
                    "DATADOG_SITE": "datadoghq.eu",
                    "DATADOG_API_KEY": "dd-key",  # pragma: allowlist secret
                },
                False,
            ),
            (
                {
                    "ENABLE_DATADOG": "true",
                    "DATADOG_API_KEY": "dd-key",  # pragma: allowlist secret
                    "DATADOG_APP_KEY": _APP_KEY,
                },
                False,
            ),
            (
                {
                    "ENABLE_DATADOG": "false",
                    "DATADOG_API_KEY": "dd-key",  # pragma: allowlist secret
                    "DATADOG_APP_KEY": _APP_KEY,
                    "DATADOG_SITE": "datadoghq.eu",
                },
                False,
            ),
            (
                {
                    "ENABLE_DATADOG": "true",
                    "DATADOG_SITE": "datadoghq.eu",
                    "DATADOG_API_KEY": "dd-key",  # pragma: allowlist secret
                    "DATADOG_APP_KEY": "  ",
                },
                False,
            ),
            (
                {
                    "DATADOG_API_KEY": "dd-key",  # pragma: allowlist secret
                    "DATADOG_APP_KEY": _APP_KEY,
                    "DATADOG_SITE": "datadoghq.eu",
                },
                True,
            ),
            (
                {
                    "ENABLE_DATADOG": "true",
                    "DATADOG_API_KEY": "dd-key",  # pragma: allowlist secret
                    "DATADOG_APP_KEY": _APP_KEY,
                    "DATADOG_SITE": "datadoghq.eu",
                },
                True,
            ),
        ],
    )
    def test_settings_defaults_and_enablement(self, monkeypatch, env, expected_enabled):
        for k in (
            "ENABLE_DATADOG",
            "DATADOG_API_KEY",
            "DATADOG_APP_KEY",
            "DATADOG_SITE",
        ):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        s = Settings(_env_file=None)
        assert s.datadog_enabled is expected_enabled
        if not env:
            assert s.dd_push_classifications is True
            assert s.dd_push_rootcoz_url is True
            assert s.dd_push_tracker_links is True
            assert s.rp_allow_unreviewed_push is False
            assert s.dd_allow_unreviewed_push is False
        if env.get("DATADOG_APP_KEY") == "  ":
            assert s.datadog_app_key is None

    def test_settings_category_and_sensitive_registration(self):
        from rootcoz.settings_registry import (
            DEFAULTS_HIDDEN_SETTINGS as _DEFAULTS_HIDDEN_SETTINGS,
        )
        from rootcoz.settings_registry import (
            FIELD_TO_CATEGORY as _FIELD_TO_CATEGORY,
        )
        from rootcoz.settings_registry import (
            REGISTRY as _REGISTRY,
        )
        from rootcoz.settings_registry import (
            RESTART_REQUIRED_SETTINGS as _RESTART_REQUIRED_SETTINGS,
        )
        from rootcoz.settings_registry import (
            SENSITIVE_SETTINGS as _SENSITIVE_SETTINGS,
        )

        assert "Results exporters" == _FIELD_TO_CATEGORY["datadog_api_key"]
        assert "Results exporters" == _FIELD_TO_CATEGORY["datadog_app_key"]
        assert _FIELD_TO_CATEGORY["enable_datadog"] == "Results exporters"
        assert "datadog" == _REGISTRY["datadog_api_key"].section
        assert "datadog" == _REGISTRY["datadog_app_key"].section
        assert _REGISTRY["enable_datadog"].section == "datadog"
        assert "datadog_api_key" in _SENSITIVE_SETTINGS
        assert "datadog_app_key" in _SENSITIVE_SETTINGS
        for field in (
            "dd_push_classifications",
            "dd_push_rootcoz_url",
            "dd_push_tracker_links",
            "dd_allow_unreviewed_push",
        ):
            assert _FIELD_TO_CATEGORY[field] == "Results exporters", field
            assert _REGISTRY[field].section == "datadog", field
            # Same registries as the rp_push_* trio: hidden from the
            # any-role defaults payload, not sensitive.
            assert field in _DEFAULTS_HIDDEN_SETTINGS, field
            assert field not in _SENSITIVE_SETTINGS, field
            # Runtime-tunable: no restart needed.
            assert field not in _RESTART_REQUIRED_SETTINGS, field
        assert _FIELD_TO_CATEGORY["rp_allow_unreviewed_push"] == "Results exporters"
        assert _REGISTRY["rp_allow_unreviewed_push"].section == "reportportal"
        assert "rp_allow_unreviewed_push" in _DEFAULTS_HIDDEN_SETTINGS
        assert "rp_allow_unreviewed_push" not in _SENSITIVE_SETTINGS
        assert "rp_allow_unreviewed_push" not in _RESTART_REQUIRED_SETTINGS

    def test_app_key_encrypted_at_rest(self):
        """DO NOT CUT: Datadog keys are encrypted at rest."""
        from rootcoz.encryption import SENSITIVE_KEYS, encrypt_sensitive_fields

        encrypted = encrypt_sensitive_fields({"datadog_app_key": _APP_KEY})
        assert encrypted["datadog_app_key"] != _APP_KEY
        assert SENSITIVE_KEYS.issuperset({"datadog_api_key", "datadog_app_key"})

    async def test_app_key_stripped_from_api_responses(self):
        """DO NOT CUT: non-sensitive settings payload never carries either key."""
        from rootcoz.main import get_default_server_settings

        payload = await get_default_server_settings(_dd_settings())
        assert "datadog_app_key" not in payload
        assert "datadog_api_key" not in payload
        assert payload["datadog_site"] == "datadoghq.eu"

    @pytest.mark.parametrize(
        ("stored", "expected_ts"),
        [
            (
                {
                    "job_id": "current-job",
                    "completed_at": "2026-01-01T00:00:00",
                    "analysis_started_at": None,
                    "created_at": None,
                },
                int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()),
            ),
            (None, None),
        ],
        ids=["stored-job", "missing-job"],
    )
    async def test_auto_push_threads_analysis_timestamp(self, stored, expected_ts):
        from rootcoz.main import _auto_review_matching_failures

        settings = _dd_settings(enable_auto_review=True, auto_push_exporters="datadog")
        result_data = {
            "job_name": "my-job",
            "build_number": 101,
            "failures": [
                {
                    "test_name": "test_a",
                    "error": "err",
                    "error_signature": "sig-a",
                    "analysis": {"classification": "PRODUCT BUG"},
                }
            ],
        }
        with (
            patch(
                "rootcoz.main._match_and_auto_review_failures",
                new=AsyncMock(return_value=(1, 1)),
            ),
            patch("rootcoz.main.notify_job_status_changed"),
            patch.object(
                storage,
                "get_reviews_for_job",
                new=AsyncMock(
                    return_value={
                        "test_a": {"reviewed": True, "username": AI_SYSTEM_USERNAME}
                    }
                ),
            ),
            patch("rootcoz.main.get_result", new=AsyncMock(return_value=stored)),
            patch(
                "rootcoz.main._build_export_context", new_callable=AsyncMock
            ) as mock_build_ctx,
            patch("rootcoz.main._create_exporter"),
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )
        assert mock_build_ctx.call_args.kwargs["analysis_timestamp"] == expected_ts


# -- DO NOT CUT: Markdown/URL hardening & user tag security (#600, #604, #759)


class TestMarkdownAndUrlHardening:
    """Regression tests for #600 (URL userinfo) and #604 (Markdown injection)."""

    def test_strips_userinfo_from_child_jenkins_report_and_tracker_urls(self):
        jenkins_cred_url = (
            "https://ci_user:ci_secret_pw@jenkins.example.com"  # pragma: allowlist secret
            "/job/child-suite/5/"
        )
        report_cred_url = (
            "https://rc_user:rc_secret@rootcoz.example.com"  # pragma: allowlist secret
            "/results/job-123"
        )
        jira_cred_url = (
            "https://jira_user:jira_secret@jira.example.com"  # pragma: allowlist secret
            "/browse/PROJ-1"
        )
        context = _context(
            child_job_name="child-suite",
            child_build_number=5,
            jenkins_url=jenkins_cred_url,
            report_url=report_cred_url,
            tracked_in_links={
                "test_login_flow": [
                    {"tracked_in_url": jira_cred_url, "tracked_in_type": "jira"}
                ]
            },
        )
        # Also test defensive stripping if attributes are mutated after __post_init__
        context.jenkins_url = jenkins_cred_url
        context.report_url = report_cred_url
        context.tracked_in_links["test_login_flow"] = [
            {"tracked_in_url": jira_cred_url, "tracked_in_type": "jira"},
            {"tracked_in_url": "javascript:alert(1)", "tracked_in_type": "jira"},
        ]

        message = _message(_exporter()._build_event(context, _failure()))
        assert "https://jenkins.example.com/job/child-suite/5/" in message
        assert "https://rootcoz.example.com/results/job-123" in message
        assert "https://jira.example.com/browse/PROJ-1" in message
        for forbidden in (
            "ci_user",
            "ci_secret_pw",
            "rc_user",
            "rc_secret",
            "jira_user",
            "jira_secret",
            "javascript:",
        ):
            assert forbidden not in message

    def test_tracked_in_url_markdown_link_injection_encoded(self):
        crafted = (
            "https://jira.example.com/browse/PROJ-1)"
            "[Verify%20Account](https://evil.example/phish"
        )
        crafted_delim = "https://jira.example.com/browse/PROJ-2/%%%/break"
        context = _context(
            tracked_in_links={
                "test_login_flow": [
                    {"tracked_in_url": crafted, "tracked_in_type": "jira"},
                    {"tracked_in_url": crafted_delim, "tracked_in_type": "jira"},
                ]
            }
        )
        message = _message(_exporter()._build_event(context, _failure()))
        inner = message.removeprefix("%%%\n").removesuffix("\n%%%")
        assert "[Verify%20Account](https://evil.example/phish" not in inner
        assert "%%%" not in inner
        assert (
            "- **Tracked in:** [Jira]("
            "https://jira.example.com/browse/PROJ-1%29"
            "%5BVerify%20Account%5D%28https://evil.example/phish)" in inner
        )
        assert (
            "- **Tracked in:** [Jira]("
            "https://jira.example.com/browse/PROJ-2/%25%25%25/break)" in inner
        )

    def test_test_name_and_job_name_markdown_link_injection_escaped(self):
        crafted_test = "tests/test_a.py::test_fail [Phish](https://evil.example/test)"
        crafted_job = "suite [Click](https://evil.example/job)\n%%%\nbreakout"
        context = _context(
            job_name=crafted_job,
            build_number="42](https://evil.example/b)[x",
            job_id="job-1](https://evil.example/j)[x",
            reviewed_by={crafted_test: "rev [Click](https://evil.example/r)"},
        )
        event = _exporter()._build_event(context, _failure(test_name=crafted_test))
        message = _message(event)
        inner = message.removeprefix("%%%\n").removesuffix("\n%%%")

        assert "[Phish](https://evil.example/test)" not in inner
        assert r"\[Phish\]\(https://evil.example/test\)" in inner
        assert "[Click](https://evil.example/job)" not in inner
        assert "[Click](https://evil.example/r)" not in inner
        assert "%%%" not in inner
        # Custom attribute still preserves the verbatim test name for search/facets.
        assert _custom(event)["test"]["name"] == crafted_test

    def test_details_markdown_block_delimiter_and_link_injection_neutralized(self):
        crafted_details = (
            "Failure root cause:\n"
            "%%%\n"
            "Injected outside\n"
            "%%%%%\n"
            "See [Phish](https://evil.example/1) and "
            r"\[Bypass](https://evil.example/2) and "
            "<https://evil.example/3> and `inline` and "
            "https://user:secret@jenkins.example.com/job/leak/1/"  # pragma: allowlist secret
        )
        message = _message(
            _exporter()._build_event(_context(), _failure(details=crafted_details))
        )
        assert message.startswith("%%%\n")
        assert message.endswith("\n%%%")
        inner = message.removeprefix("%%%\n").removesuffix("\n%%%")

        assert "%%%" not in inner
        assert "[Phish](https://evil.example/1)" not in inner
        assert r"\[Phish\]\(https://evil.example/1\)" in inner
        # Backslash escape attempt must not unescape the bracket
        assert r"\\\[Bypass\]\(https://evil.example/2\)" in inner
        assert "<https://evil.example/3>" not in inner
        assert r"\<https://evil.example/3\>" in inner
        assert r"\`inline\`" in inner
        assert "secret" not in inner
        assert "https://jenkins.example.com/job/leak/1/" in inner

    def test_legitimate_markdown_and_urls_remain_readable(self):
        context = _context(
            reviewed_by={"test_login_flow": "Bob Smith!"},
            tracked_in_links={
                "test_login_flow": [
                    {
                        "tracked_in_url": "https://jira.example.com/browse/PROJ-123",
                        "tracked_in_type": "jira",
                    }
                ]
            },
        )
        failure = _failure(
            details="100% of retries timed out.\nCheck pod logs for OOMKill."
        )
        message = _message(_exporter()._build_event(context, failure))
        assert "### test_login_flow" in message
        assert "- **Job:** e2e-suite (#42)" in message
        assert (
            "- **RootCoz report:** [analysis job-123]"
            "(https://rootcoz.example.com/results/job-123)" in message
        )
        assert (
            "- **CI build:** [build #42]"
            "(https://jenkins.example.com/job/e2e-suite/42/)" in message
        )
        assert (
            "- **Tracked in:** [Jira](https://jira.example.com/browse/PROJ-123)"
            in message
        )
        assert "- **Reviewed by:** Bob Smith!" in message
        assert "100% of retries timed out.\nCheck pod logs for OOMKill." in message

    def test_details_uppercase_scheme_urls_strip_credentials(self):
        details = (
            "Check HTTPS://user:upper_secret@example.com/path and "  # pragma: allowlist secret
            "HTTP://u:lower_secret@ci.example.com/1 and "  # pragma: allowlist secret
            "GIT://tok_secret@git.example.com/org/repo.git"  # pragma: allowlist secret
        )
        message = _message(
            _exporter()._build_event(_context(), _failure(details=details))
        )
        for secret in ("upper_secret", "lower_secret", "tok_secret"):
            assert secret not in message
        assert "https://example.com/path" in message
        assert "http://ci.example.com/1" in message
        assert "git://git.example.com/org/repo.git" in message

    def test_duplicate_sanitized_tracked_in_links_deduplicated(self):
        context = _context(
            tracked_in_links={
                "test_login_flow": [
                    {
                        "tracked_in_url": "https://u1:pw1@jira.example.com/browse/PROJ-1",  # pragma: allowlist secret
                        "tracked_in_type": "jira",
                    },
                    {
                        "tracked_in_url": "https://jira.example.com/browse/PROJ-1",
                        "tracked_in_type": "jira",
                    },
                ]
            }
        )
        message = _message(_exporter()._build_event(context, _failure()))
        assert (
            message.count(
                "- **Tracked in:** [Jira](https://jira.example.com/browse/PROJ-1)"
            )
            == 1
        )


class TestUserTagForwardingAndBuildIdentity:
    """Issue #759: user --tag forwarding/sanitization and file/raw build identity."""

    def test_sanitize_user_tag_formats_key_value_and_bare_tags(self):
        from rootcoz.exporters.datadog import sanitize_user_tag

        assert sanitize_user_tag("REPOSITORY=ga") == "repository:ga"
        assert sanitize_user_tag("APP_VERSION=8.3.3") == "app_version:8.3.3"
        assert sanitize_user_tag("OCP_SRC=4.16") == "ocp_src:4.16"
        assert sanitize_user_tag("key:val") == "key:val"
        assert sanitize_user_tag("FOO BAR=baz qux!") == "foo_bar:baz_qux"
        assert sanitize_user_tag("regression") == "regression"
        assert sanitize_user_tag("4.16") == "tag:4.16"
        assert sanitize_user_tag("123=abc") == "t_123:abc"

    def test_sanitize_user_tag_strips_url_credentials_and_enforces_limits(self):
        from rootcoz.exporters.datadog import _TAG_MAX_LENGTH, sanitize_user_tag

        cleaned = sanitize_user_tag(
            "repo=https://alice:s3cr3t@git.example.com/org/repo?token=tok123#frag"  # pragma: allowlist secret
        )
        assert cleaned is not None
        assert "alice" not in cleaned
        assert "s3cr3t" not in cleaned
        assert "tok123" not in cleaned
        assert cleaned.startswith("repo:https:")

        # Pasted URLs with whitespace or quotes inside userinfo/query must not leak secrets.
        spaced_query = sanitize_user_tag(
            'repo=https://alice:p w@git.example.com/org/repo?token="sec ret_999" tail'  # pragma: allowlist secret
        )
        assert spaced_query is not None
        for leaked in ("alice", "p_w", "sec", "ret_999", "tail"):
            assert leaked not in spaced_query

        long_tag = sanitize_user_tag("k=" + "a" * 300)
        assert long_tag is not None
        assert len(long_tag) == _TAG_MAX_LENGTH
        assert not long_tag.endswith(":")

        # Trailing colons and empty keys/values are rejected or cleaned safely.
        assert sanitize_user_tag("key=val:") == "key:val"
        assert sanitize_user_tag("empty=") is None
        assert sanitize_user_tag("=onlyval") is None
        assert sanitize_user_tag("foo:") is None
        assert sanitize_user_tag("!!!") is None
        assert sanitize_user_tag("   ") is None

    @pytest.mark.parametrize(
        "spoofed",
        [
            "job_name=other",
            "build_number=999",
            "team=evil",
            "tier=critical",
            "version=0.0",
            "service=other",
            "env=prod",
            "pushed_by=admin",
            "reviewed_by=admin",
            "tfa.classification=flaky",
            "tfa.stage=manual",
            "rootcoz.push_id=fake",
            "child_job_name=x",
            "child_build_number=1",
            # Bare reserved names and prefixes must also be blocked.
            "job_name",
            "team",
            "service",
            "tfa.stage",
            "rootcoz.push_id",
        ],
    )
    def test_sanitize_user_tag_blocks_reserved_taxonomy_keys(self, spoofed: str):
        from rootcoz.exporters.datadog import sanitize_user_tag

        assert sanitize_user_tag(spoofed) is None

    def test_event_forwards_user_tags_and_build_identity_without_polluting_metrics(
        self,
    ):
        context = _context(
            job_name="cli-suite",
            build_number="310",
            jenkins_url="https://ci.example.com/job/cli-suite/310/",
            job_metadata={"team": "platform", "tier": "tier1", "version": "8.3.3"},
            tags=[
                "REPOSITORY=ga",
                "APP_VERSION=8.3.3",
                "OCP_SRC=4.16",
                "smoke",
                "repository:ga",  # duplicate after normalization
                "job_name=spoofed",  # reserved — dropped
                "team=spoofed",  # reserved — dropped
            ],
        )
        exporter = _exporter(service="rootcoz", env="ci")
        event = exporter._build_event(context, _failure())
        tags = _attributes(event)["tags"]
        assert "job_name:cli-suite" in tags
        assert "build_number:310" in tags
        assert "team:platform" in tags
        assert "tier:tier1" in tags
        assert "version:8.3.3" in tags
        assert "repository:ga" in tags
        assert tags.count("repository:ga") == 1
        assert "app_version:8.3.3" in tags
        assert "ocp_src:4.16" in tags
        assert "smoke" in tags
        assert "job_name:spoofed" not in tags
        assert "team:spoofed" not in tags

        msg = _message(event)
        assert (
            "- **CI build:** [build #310](https://ci.example.com/job/cli-suite/310/)"
            in msg
        )

        # Metrics must remain bounded — no user tags on any series.
        series = exporter._build_series(context, timestamp=1700000000)
        for entry in series:
            for user_tag in (
                "repository:ga",
                "app_version:8.3.3",
                "ocp_src:4.16",
                "smoke",
            ):
                assert user_tag not in entry["tags"]

    def test_event_includes_ci_build_link_when_build_number_is_zero(self):
        context = _context(
            job_name="cli-suite",
            build_number="0",
            jenkins_url="https://ci.example.com/runs/abc",
        )
        msg = _message(_exporter()._build_event(context, _failure()))
        assert "- **CI build:** [CI build](https://ci.example.com/runs/abc)" in msg

    def test_event_caps_total_tags_at_datadog_limit_and_omits_oversized_build_link(
        self,
    ):
        from rootcoz.exporters.datadog import _MAX_EVENT_TAGS

        many_tags = [f"k{i}=v{i}" for i in range(150)]
        oversized_url = "https://ci.example.com/" + "x" * 2100
        context = _context(
            job_name="cli-suite",
            build_number="310",
            jenkins_url=oversized_url,
            tags=many_tags,
        )
        event = _exporter(service="rootcoz", env="ci")._build_event(
            context, _failure(details="Important root cause diagnosis text.")
        )
        tags = _attributes(event)["tags"]
        assert len(tags) == _MAX_EVENT_TAGS
        assert "job_name:cli-suite" in tags
        assert "build_number:310" in tags
        msg = _message(event)
        assert "CI build" not in msg
        assert "Important root cause diagnosis text." in msg
