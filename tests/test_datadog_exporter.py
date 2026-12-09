"""Tests for the Datadog v2 event exporter (issue #359, VMEDO-1256/1257).

Hermetic: httpx.AsyncClient is mocked everywhere — no real network calls.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, ClassVar, Self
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

#: Metric names of the per-category scoreboard (never the metadata point).
_CATEGORY_METRICS = frozenset({_CLASSIFICATION_METRIC, _PATTERN_METRIC})
_EXPECTED_HEADERS = {
    "DD-API-KEY": _API_KEY,
    "DD-APPLICATION-KEY": _APP_KEY,
    "Accept": "application/json",
}

#: v2 ``data.attributes`` keys — the whole documented event payload.
_ATTRIBUTE_KEYS = {
    "title",
    "message",
    "category",
    "timestamp",
    "aggregation_key",
    "tags",
    "attributes",
}

#: Fields that only the deprecated v1 events endpoint accepted.
_V1_ONLY_FIELDS = ("priority", "source_type_name", "date_happened", "text")


def _attributes(event: dict[str, Any]) -> dict[str, Any]:
    """The ``data.attributes`` object of a built v2 event."""
    return event["data"]["attributes"]


def _custom(event: dict[str, Any]) -> dict[str, Any]:
    """The ``data.attributes.attributes.custom`` free-form object."""
    return _attributes(event)["attributes"]["custom"]


def _message(event: dict[str, Any]) -> str:
    """The ``message`` field of a built v2 event."""
    return _attributes(event)["message"]


def _iso(epoch: int) -> str:
    """ISO 8601 UTC rendering the v2 intake expects."""
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _event_posts(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The event POSTs of a captured push — the metrics POST carries series."""
    return [post for post in posts if "series" not in post["json"]]


def _series_posts(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The metrics POSTs of a captured push — one per push by design."""
    return [post for post in posts if "series" in post["json"]]


def _scope_id(tags: list[str]) -> str:
    """The ``rootcoz.scope_id`` tag of one series (exactly one, by design)."""
    (scope_id,) = [tag for tag in tags if tag.startswith("rootcoz.scope_id:")]
    return scope_id


def _series_values(payload: dict[str, Any], tag_prefix: str) -> dict[str, int]:
    """Map ``category -> gauge value`` for one metric family of a push."""
    return {
        tag.split(":", 1)[1]: int(entry["points"][0]["value"])
        for entry in payload["series"]
        for tag in entry["tags"]
        if tag.startswith(tag_prefix)
    }


def _classification_vocabulary() -> set[str]:
    """The bounded tag values the classification metric may carry."""
    return {
        _tag_label(classification)
        for classification in (
            *storage.PRIMARY_CLASSIFICATIONS,
            _UNKNOWN_CLASSIFICATION,
        )
    }


def _pattern_vocabulary() -> set[str]:
    """The bounded tag values the failure-pattern metric may carry."""
    return {
        _tag_label(pattern)
        for pattern in (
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
    """Stored console-only failure: placeholder name + synthetic message.

    Identical to what ``CISource.run_console_only_analysis`` stores.
    """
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


def _mock_http_client(
    responses: list[Any] | None = None,
) -> tuple[MagicMock, list[dict[str, Any]]]:
    """Build a mocked httpx.AsyncClient capturing POSTs.

    Args:
        responses: Per-call return values for ``post`` (or side effects).
            Defaults to a queue of successful responses.

    Returns:
        ``(MockClient, posts)`` — the patched class mock and the list the
        captured ``post`` calls are recorded into.
    """
    mock_client = AsyncMock()
    posts: list[dict[str, Any]] = []

    async def _post(url: str, json: dict[str, Any] | None = None, **kw: Any) -> Any:
        posts.append({"url": url, "json": json, **kw})
        if responses:
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        response = MagicMock()
        response.raise_for_status = MagicMock()
        return response

    mock_client.post = _post
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_class = MagicMock(return_value=mock_client)
    return mock_class, posts


class TestSanitizeTagValue:
    def test_spaces_and_punctuation_replaced(self):
        assert sanitize_tag_value("PRODUCT BUG") == "PRODUCT_BUG"
        assert sanitize_tag_value("e2e: suite [main]") == "e2e:_suite__main"

    def test_allowed_characters_preserved(self):
        assert sanitize_tag_value("a-b_c.d:e9") == "a-b_c.d:e9"

    def test_empty_collapses_to_unknown(self):
        assert sanitize_tag_value("") == "unknown"
        assert sanitize_tag_value("///") == "unknown"


class TestTagLabel:
    """One helper renders classification values, so events and metrics match."""

    def test_lowercased_with_spaces_and_hyphens_folded(self):
        assert _tag_label("PRODUCT BUG") == "product_bug"
        assert _tag_label("CODE ISSUE") == "code_issue"
        assert _tag_label("known-issue") == "known_issue"
        assert _tag_label("NEW") == "new"

    def test_empty_value_still_tag_safe(self):
        assert _tag_label("") == "unknown"


class TestV2Envelope:
    """The payload is the documented v2 event envelope, not a v1 event."""

    def test_envelope_shape(self):
        event = _exporter()._build_event(_context(), _failure())
        assert set(event) == {"data"}
        assert event["data"]["type"] == "event"
        assert set(_attributes(event)) == _ATTRIBUTE_KEYS

    def test_category_is_alert(self):
        """v2 has no generic "event" category — a failure is an alert."""
        for failure in (_failure(), _console_failure()):
            event = _exporter()._build_event(_context(), failure)
            assert _attributes(event)["category"] == "alert"

    def test_alert_status_always_error(self):
        """The ``alert`` branch requires ``status``; no severity mapping."""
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
                assert _attributes(event)["attributes"]["status"] == "error"
                # Optional and without a documented default — never sent.
                assert "priority" not in _attributes(event)["attributes"]

    def test_no_v1_only_fields(self):
        event = _exporter()._build_event(_context(), _failure())
        attributes = _attributes(event)
        for field in _V1_ONLY_FIELDS:
            assert field not in event, field
            assert field not in attributes, field
        # No severity either — classification and severity are unrelated.
        assert "alert_type" not in attributes

    def test_markdown_is_wrapped_for_rendering(self):
        """v2 renders Markdown only inside ``%%%`` — links were plain text without it.

        The newlines are part of the contract: ``%%%`` glued to the body does
        not open a Markdown block, which is exactly the regression a reviewer
        saw in a live event (literal ``[label](url)`` instead of a link).
        """
        for failure in (_failure(), _console_failure()):
            message = _message(_exporter()._build_event(_context(), failure))
            assert message.startswith("%%%\n"), message[:40]
            assert message.endswith("\n%%%"), message[-40:]
            # The body keeps its own markdown inside the wrapper.
            assert "### " in message
            assert "[analysis job-123]" in message or "### " in message

    def test_truncation_never_eats_the_closing_marker(self):
        """A body at Datadog's cap must still close the Markdown block."""
        long_details = "x" * 5000
        context = _context()
        exporter = _exporter()
        failure = _failure()
        failure["analysis"] = {**failure.get("analysis", {}), "details": long_details}
        message = _message(exporter._build_event(context, failure))
        assert len(message) <= 4000
        assert message.startswith("%%%\n")
        assert message.endswith("\n%%%"), "closing marker was truncated away"
        assert "… [truncated]" in message

    def test_timestamp_is_iso_8601(self):
        with patch("rootcoz.exporters.datadog.time.time", return_value=2_000_000.0):
            event = _exporter()._build_event(
                _context(analysis_timestamp=1_999_000), _failure()
            )
        assert _attributes(event)["timestamp"] == _iso(2_000_000)


class TestBuildEvent:
    """Payload shape for a single event."""

    def _event(self, **ctx_overrides: Any) -> dict[str, Any]:
        exporter = _exporter()
        return _attributes(exporter._build_event(_context(**ctx_overrides), _failure()))

    def test_title_format(self):
        assert self._event()["title"] == "[PRODUCT BUG] test_login_flow (Build #42)"

    def test_aggregation_key(self):
        assert self._event()["aggregation_key"] == "rootcoz-job-123-test_login_flow"

    def test_tags_shape(self):
        event = self._event()
        assert event["tags"] == [
            "tfa.stage:automated",
            "job_name:e2e-suite",
            "build_number:42",
            "rootcoz.analysis_id:job-123",
            "rootcoz.analysis_timestamp:1735689600",
            "tfa.classification:product_bug",
            "pushed_by:alice",
        ]

    def test_service_and_env_tags_omitted_when_unset(self):
        event = self._event()
        assert not any(t.startswith("service:") for t in event["tags"])
        assert not any(t.startswith("env:") for t in event["tags"])

    def test_child_scope_tags_when_scoped(self):
        event = self._event(child_job_name="child job", child_build_number=7)
        tags = event["tags"]
        assert "child_job_name:child_job" in tags
        assert "child_build_number:7" in tags

    def test_no_child_scope_tags_when_unscoped(self):
        tags = self._event()["tags"]
        assert not any(t.startswith("child_job_name:") for t in tags)
        assert not any(t.startswith("child_build_number:") for t in tags)

    def test_pushed_by_falls_back_to_ai_system(self):
        event = self._event(pushed_by="")
        assert f"pushed_by:{AI_SYSTEM_USERNAME}" in event["tags"]

    def test_custom_service_and_env(self):
        exporter = _exporter(service="my svc", env="staging eu")
        event = _attributes(exporter._build_event(_context(), _failure()))
        assert "service:my_svc" in event["tags"]
        assert "env:staging_eu" in event["tags"]

    def test_classification_verbatim_in_title_and_message(self):
        exporter = _exporter()
        event = exporter._build_event(_context(), _failure())
        assert "[PRODUCT BUG]" in _attributes(event)["title"]
        assert "**Classification:** PRODUCT BUG" in _message(event)

    def test_message_body_contents(self):
        message = self._event()["message"]
        assert "### test_login_flow" in message
        assert "**Job:** e2e-suite (#42)" in message
        assert "https://rootcoz.example.com/results/job-123" in message
        assert "https://jenkins.example.com/job/e2e-suite/42/" in message
        assert "Session expired before token refresh." in message

    def test_message_body_without_links(self):
        context = _context()
        context.report_url = ""
        context.jenkins_url = ""
        exporter = _exporter()
        message = _message(exporter._build_event(context, _failure()))
        assert "RootCoz report" not in message
        assert "CI build" not in message

    def test_message_body_without_details(self):
        exporter = _exporter()
        failure = _failure(details="")
        assert "AI diagnosis" not in _message(
            exporter._build_event(_context(), failure)
        )

    def test_missing_analysis_dict_tolerated(self):
        exporter = _exporter()
        event = exporter._build_event(
            _context(), {"test_name": "test_x", "error": "boom"}
        )
        assert _attributes(event)["title"] == "[UNKNOWN] test_x (Build #42)"

    def test_legacy_string_analysis_used_as_details(self):
        """Legacy plain-string analyses carry the diagnosis text (models.py)."""
        exporter = _exporter()
        failure = {
            "test_name": "test_x",
            "error": "boom",
            "analysis": "Plain legacy diagnosis text.",
        }
        event = exporter._build_event(_context(), failure)
        assert _attributes(event)["title"] == "[UNKNOWN] test_x (Build #42)"
        assert "Plain legacy diagnosis text." in _message(event)
        assert "**AI diagnosis:**" in _message(event)

    def test_legacy_empty_string_analysis_tolerated(self):
        exporter = _exporter()
        failure = {
            "test_name": "test_x",
            "error": "boom",
            "analysis": "   ",
        }
        event = exporter._build_event(_context(), failure)
        assert _attributes(event)["title"] == "[UNKNOWN] test_x (Build #42)"
        assert "AI diagnosis" not in _message(event)


class TestCustomAttributes:
    """``attributes.custom`` carries the test identity, never a tag."""

    def test_parametrized_node_id_verbatim(self):
        node_id = "tests/test_x.py::test_concurrent_uploads[a-b:param]"
        event = _exporter()._build_event(_context(), _failure(test_name=node_id))
        assert _custom(event)["test"]["name"] == node_id
        assert _custom(event)["rootcoz"]["scope"] == "test"

    def test_no_test_name_tag(self):
        for failure in (_failure(), _console_failure()):
            event = _exporter()._build_event(_context(), failure)
            tags = _attributes(event)["tags"]
            assert not any(t.startswith("test_name:") for t in tags)

    def test_test_attribute_carries_only_name(self):
        event = _exporter()._build_event(_context(), _failure())
        assert _custom(event)["test"] == {"name": "test_login_flow"}

    def test_console_only_message_has_no_test_attribute(self):
        event = _exporter()._build_event(_context(), _console_failure())
        assert "test" not in _custom(event)
        assert _custom(event) == {"rootcoz": {"scope": "console"}}

    def test_console_only_title_and_heading(self):
        event = _exporter()._build_event(_context(), _console_failure())
        assert _attributes(event)["title"] == "[PRODUCT BUG] build failure (Build #42)"
        message = _message(event)
        assert "### Build failure" in message
        # The job name must never be presented as the failing test.
        assert "### e2e-suite" not in message
        assert "e2e-suite (Build #42)" not in _attributes(event)["title"]

    def test_console_only_title_without_classification(self):
        exporter = _exporter(push_classifications=False)
        event = exporter._build_event(_context(), _console_failure())
        assert _attributes(event)["title"] == "build failure (Build #42)"

    def test_real_test_named_like_job_is_not_console_only(self):
        # A structured test may legitimately share the job's name — the name
        # alone (no synthetic marker) must not demote it to a build failure.
        failure = _failure(test_name="e2e-suite")
        event = _exporter()._build_event(_context(), failure)
        assert _custom(event)["test"] == {"name": "e2e-suite"}
        assert _custom(event)["rootcoz"] == {"scope": "test"}
        assert _attributes(event)["title"] == "[PRODUCT BUG] e2e-suite (Build #42)"
        assert "### e2e-suite" in _message(event)

    def test_real_test_named_like_child_placeholder_is_not_console_only(self):
        context = _context(child_job_name="child job", child_build_number=7)
        failure = _failure(test_name="child job#7")
        event = _exporter()._build_event(context, failure)
        assert _custom(event)["test"] == {"name": "child job#7"}
        assert _custom(event)["rootcoz"] == {"scope": "test"}


class TestContentToggles:
    """dd_push_* content toggles — parity with the rp_push_* trio."""

    def test_classifications_toggle_off(self):
        exporter = _exporter(push_classifications=False)
        event = exporter._build_event(_context(), _failure())
        attributes = _attributes(event)
        assert attributes["title"] == "test_login_flow (Build #42)"
        assert "Classification" not in attributes["message"]
        assert not any(t.startswith("tfa.classification:") for t in attributes["tags"])
        # Unrelated content survives.
        assert "### test_login_flow" in attributes["message"]
        assert "**Job:** e2e-suite (#42)" in attributes["message"]

    def test_classifications_toggle_on_keeps_defaults(self):
        event = _exporter()._build_event(_context(), _failure())
        assert _attributes(event)["title"].startswith("[PRODUCT BUG]")
        assert "**Classification:** PRODUCT BUG" in _message(event)
        assert "tfa.classification:product_bug" in _attributes(event)["tags"]

    def test_rootcoz_url_toggle_off(self):
        exporter = _exporter(push_rootcoz_url=False)
        message = _message(exporter._build_event(_context(), _failure()))
        assert "RootCoz report" not in message
        assert "https://rootcoz.example.com/results/job-123" not in message
        # The CI build link is not part of this toggle.
        assert "CI build" in message

    def test_rootcoz_url_omitted_without_report_url(self):
        """No PUBLIC_BASE_URL → no report URL in the context → no line."""
        context = _context()
        context.report_url = ""
        message = _message(_exporter()._build_event(context, _failure()))
        assert "RootCoz report" not in message

    def test_tracker_links_included_when_present(self):
        context = _context(
            tracked_in_links={
                "test_login_flow": [
                    {
                        "tracked_in_url": "https://jira.example.com/browse/PROJ-1",
                        "tracked_in_type": "jira",
                    },
                    {
                        "tracked_in_url": "https://github.com/org/repo/issues/2",
                        "tracked_in_type": "github",
                    },
                ]
            }
        )
        message = _message(_exporter()._build_event(context, _failure()))
        assert (
            "- **Tracked in:** [Jira](https://jira.example.com/browse/PROJ-1)"
            in message
        )
        assert (
            "- **Tracked in:** [GitHub](https://github.com/org/repo/issues/2)"
            in message
        )

    def test_tracker_links_toggle_off(self):
        context = _context(
            tracked_in_links={
                "test_login_flow": [
                    {
                        "tracked_in_url": "https://jira.example.com/browse/PROJ-1",
                        "tracked_in_type": "jira",
                    }
                ]
            }
        )
        exporter = _exporter(push_tracker_links=False)
        message = _message(exporter._build_event(context, _failure()))
        assert "Tracked in" not in message
        assert "https://jira.example.com/browse/PROJ-1" not in message

    def test_tracker_links_for_other_tests_ignored(self):
        context = _context(
            tracked_in_links={
                "test_other": [
                    {
                        "tracked_in_url": "https://jira.example.com/browse/PROJ-1",
                        "tracked_in_type": "jira",
                    }
                ]
            }
        )
        message = _message(_exporter()._build_event(context, _failure()))
        assert "Tracked in" not in message

    def test_tracker_link_without_url_skipped(self):
        context = _context(
            tracked_in_links={
                "test_login_flow": [
                    {"tracked_in_url": "", "tracked_in_type": "jira"},
                    {"tracked_in_type": "github"},
                ]
            }
        )
        message = _message(_exporter()._build_event(context, _failure()))
        assert "Tracked in" not in message

    def test_unknown_tracker_type_gets_generic_label(self):
        context = _context(
            tracked_in_links={
                "test_login_flow": [
                    {
                        "tracked_in_url": "https://bugs.example.com/XYZ-1",
                        "tracked_in_type": "bugzilla",
                    }
                ]
            }
        )
        message = _message(_exporter()._build_event(context, _failure()))
        assert "- **Tracked in:** [issue](https://bugs.example.com/XYZ-1)" in message


class TestFieldLimits:
    """Datadog's documented v2 caps, enforced with a visible marker."""

    def test_short_title_and_message_untouched(self):
        event = _exporter()._build_event(_context(), _failure())
        assert "truncated" not in _attributes(event)["title"]
        assert "truncated" not in _message(event)

    def test_long_title_capped_at_500(self):
        event = _exporter()._build_event(_context(), _failure("t" * 600))
        title = _attributes(event)["title"]
        assert len(title) == 500
        assert title.endswith("… [truncated]")

    def test_long_message_capped_at_4000(self):
        event = _exporter()._build_event(_context(), _failure(details="d" * 5000))
        message = _message(event)
        # The cap covers the whole field, Markdown markers included.
        assert len(message) == 4000
        assert message.startswith("%%%\n")
        assert message.endswith("\n%%%")
        assert "… [truncated]" in message
        # The head of the diagnosis survives.
        assert "### test_login_flow" in message

    def test_long_console_message_capped_too(self):
        event = _exporter()._build_event(
            _context(), _console_failure() | {"analysis": {"details": "d" * 5000}}
        )
        message = _message(event)
        assert len(message) == 4000
        assert message.endswith("\n%%%")


class TestHistoryClassificationsAndReviewers:
    """Report Portal parity: ExportContext history + reviewer fields.

    Neither is toggle-gated — Report Portal is not either.
    """

    def test_needs_history_classifications_flag(self):
        assert DatadogExporter.needs_history_classifications is True

    def test_history_classification_in_message_when_present(self):
        event = self._event(
            history_classifications={"test_login_flow": "INFRASTRUCTURE"}
        )
        assert "**Failure pattern:** INFRASTRUCTURE" in event["message"]
        # After the Classification line, before the links.
        message = event["message"]
        assert message.index("**Classification:**") < message.index(
            "**Failure pattern:**"
        )
        assert message.index("**Failure pattern:**") < message.index("RootCoz report")

    def test_history_classification_uses_the_test_own_entry(self):
        event = self._event(history_classifications={"test_other": "CODE ISSUE"})
        assert "Failure pattern" not in event["message"]

    def test_failure_pattern_tag_mirrors_the_message_line(self):
        """The pattern is filterable in Datadog, in the style reviewers asked for.

        The message line alone cannot be searched, so the same value travels as
        a tag: lowercase, spaces folded to underscores.
        """
        event = self._event(history_classifications={"test_login_flow": "CODE ISSUE"})
        assert "**Failure pattern:** CODE ISSUE" in event["message"]  # unchanged
        assert "tfa.failure_pattern:code_issue" in event["tags"]
        # Sits right after the classification tag, matching the message order.
        tags = event["tags"]
        assert tags.index("tfa.classification:product_bug") < tags.index(
            "tfa.failure_pattern:code_issue"
        )

    def test_failure_pattern_tag_is_lowercased_with_underscores(self):
        for raw, expected in [
            ("NEW", "new"),
            ("Intermittent Failure", "intermittent_failure"),
            ("known-issue", "known_issue"),
        ]:
            event = self._event(history_classifications={"test_login_flow": raw})
            assert f"tfa.failure_pattern:{expected}" in event["tags"], raw

    def test_no_failure_pattern_tag_without_history(self):
        event = self._event(history_classifications={"test_other": "CODE ISSUE"})
        assert not [
            tag for tag in event["tags"] if tag.startswith("tfa.failure_pattern:")
        ]

    def test_history_classification_absent_when_dict_empty(self):
        event = self._event()
        assert "Failure pattern" not in event["message"]

    def test_history_classification_not_toggle_gated(self):
        """The dd_push_classifications toggle covers the current classification
        only — history parity with Report Portal is unconditional."""
        exporter = _exporter(push_classifications=False)
        context = _context(
            history_classifications={"test_login_flow": "INFRASTRUCTURE"}
        )
        message = _message(exporter._build_event(context, _failure()))
        assert "**Failure pattern:** INFRASTRUCTURE" in message
        assert "Classification:**" not in message  # current one still toggled off

    def test_reviewer_line_and_tag_when_present(self):
        event = self._event(reviewed_by={"test_login_flow": "bob"})
        assert "**Reviewed by:** bob" in event["message"]
        assert "reviewed_by:bob" in event["tags"]
        # Tag comes right after the pushed_by attribution tag.
        tags = event["tags"]
        assert tags.index("pushed_by:alice") < tags.index("reviewed_by:bob")

    def test_reviewer_absent_when_no_entry(self):
        event = self._event(reviewed_by={"test_other": "bob"})
        assert "Reviewed by" not in event["message"]
        assert not any(t.startswith("reviewed_by:") for t in event["tags"])

    def test_reviewer_username_sanitized_in_tag_only(self):
        """Tag values must be tag-safe; the message line keeps the raw username."""
        event = self._event(reviewed_by={"test_login_flow": "Bob Smith!"})
        assert "reviewed_by:Bob_Smith" in event["tags"]
        assert "**Reviewed by:** Bob Smith!" in event["message"]

    def _event(self, **ctx_overrides: Any) -> dict[str, Any]:
        exporter = _exporter()
        return _attributes(exporter._build_event(_context(**ctx_overrides), _failure()))


class TestCredentialClassification:
    """Multi-type Datadog credentials: API key, SAT, application key."""

    def test_api_key_32_hex(self):
        assert classify_datadog_credential("a" * 32) == "api_key"

    def test_unrecognized_value_falls_back_to_api_key(self):
        # Only shapes Datadog documents are special-cased.
        assert classify_datadog_credential("dd-test-key") == "api_key"
        assert classify_datadog_credential("") == "api_key"

    def test_service_access_token_prefix(self):
        assert classify_datadog_credential("ddsat_anything") == "service_token"

    def test_application_key_ddapp_prefix(self):
        assert classify_datadog_credential("ddapp_anything") == "application_key"

    def test_application_key_legacy_40_hex(self):
        assert classify_datadog_credential("b" * 40) == "application_key"

    def test_whitespace_stripped_before_classifying(self):
        assert classify_datadog_credential("  ddsat_tok \n") == "service_token"
        assert classify_datadog_credential("\t" + "c" * 40 + " ") == "application_key"

    def test_auth_headers_carry_both_keys(self):
        """The v2 intake needs both keys on every request."""
        headers = _auth_headers(f" {_API_KEY} ", f" {_APP_KEY}\n")
        assert headers == _EXPECTED_HEADERS


class TestCredentialValidation:
    """Both keys are required and each slot rejects the other's shape."""

    @staticmethod
    def _validate(**overrides: Any) -> str:
        params: dict[str, Any] = {
            "api_key": _API_KEY,
            "app_key": _APP_KEY,
            "site": "datadoghq.eu",
        }
        params.update(overrides)
        return validate_datadog_credentials(**params)

    def test_valid_pair_returns_normalized_site(self):
        assert self._validate(site="https://api.datadoghq.com/") == "datadoghq.com"

    @pytest.mark.parametrize("app_key", ["ddapp_" + "k" * 30, "d" * 40])
    def test_application_key_shapes_accepted_in_app_slot(self, app_key):
        assert self._validate(app_key=app_key) == "datadoghq.eu"

    def test_missing_api_key(self):
        with pytest.raises(ValueError, match="datadog_api_key is required"):
            self._validate(api_key="  ")

    def test_missing_app_key(self):
        with pytest.raises(ValueError, match="datadog_app_key is required"):
            self._validate(app_key="   ")

    def test_application_key_in_api_slot_points_at_the_right_setting(self):
        with pytest.raises(ValueError) as exc_info:
            self._validate(api_key="ddapp_" + "k" * 30)  # pragma: allowlist secret
        assert str(exc_info.value) == APPLICATION_KEY_ERROR
        assert "put it in the application key setting" in APPLICATION_KEY_ERROR
        assert "Datadog application keys cannot post events" in APPLICATION_KEY_ERROR

    def test_api_key_in_app_slot_points_at_the_right_setting(self):
        with pytest.raises(ValueError) as exc_info:
            self._validate(app_key="a" * 32)
        assert str(exc_info.value) == API_KEY_IN_APP_SLOT_ERROR
        assert "put it in the API key setting" in API_KEY_IN_APP_SLOT_ERROR

    def test_service_token_rejected_in_api_slot(self):
        with pytest.raises(ValueError) as exc_info:
            self._validate(api_key=_SAT)
        assert str(exc_info.value) == SERVICE_ACCESS_TOKEN_ERROR

    def test_service_token_rejected_in_app_slot(self):
        with pytest.raises(ValueError) as exc_info:
            self._validate(app_key=_SAT)
        assert str(exc_info.value) == APP_KEY_SERVICE_TOKEN_ERROR
        assert APP_KEY_SERVICE_TOKEN_ERROR != SERVICE_ACCESS_TOKEN_ERROR

    def test_invalid_site_after_keys(self):
        with pytest.raises(ValueError, match="Invalid Datadog site"):
            self._validate(site="localhost")

    def test_message_names_one_problem_at_a_time(self):
        """A missing key is reported before the site is even looked at."""
        with pytest.raises(ValueError, match="datadog_app_key is required"):
            self._validate(app_key="", site="not a site!!")


class TestServiceTokenFailFast:
    """Service Access Tokens cannot post events, so both the constructor and
    the connection test fail fast with a message distinct from the
    application-key one."""

    @pytest.mark.parametrize(
        "credential",
        [
            "ddsat_" + "t" * 30,
            "  ddsat_tok \n",  # whitespace-stripped before classifying
        ],
        ids=["ddsat-prefix", "whitespace-stripped"],
    )
    def test_constructor_rejects_service_tokens(self, credential):
        with pytest.raises(ValueError) as exc_info:
            _exporter(api_key=credential)
        assert str(exc_info.value) == SERVICE_ACCESS_TOKEN_ERROR

    def test_site_check_not_reached_for_service_token(self):
        """The credential check fires before the site validation."""
        with pytest.raises(ValueError, match="service access tokens"):
            _exporter(
                api_key="ddsat_tok",  # pragma: allowlist secret
                site="not a site!!",
            )

    async def test_service_token_never_reaches_the_events_api(self):
        """No POST can be attempted with a rejected credential."""
        mock_class, posts = _mock_http_client()
        with (
            patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class),
            # The constructor itself raises — no push, no HTTP client.
            pytest.raises(ValueError, match="service access tokens"),
        ):
            _exporter(api_key=_SAT)
        assert posts == []


class TestConstructorFailFast:
    """The exporter cannot be built without a usable credential trio."""

    def test_missing_app_key(self):
        with pytest.raises(ValueError, match="datadog_app_key is required"):
            _exporter(app_key="")

    def test_missing_api_key(self):
        with pytest.raises(ValueError, match="datadog_api_key is required"):
            _exporter(api_key="")

    def test_site_check_not_reached_for_missing_app_key(self):
        with pytest.raises(ValueError, match="datadog_app_key is required"):
            _exporter(app_key="", site="not a site!!")

    def test_application_key_in_api_slot(self):
        with pytest.raises(ValueError, match="application keys cannot post events"):
            _exporter(api_key="f" * 40)


class TestConnectionTester:
    """_test_datadog_connection validates the API key only."""

    @staticmethod
    def _settings(**overrides: Any) -> Settings:
        params: dict[str, Any] = {
            "datadog_api_key": _API_KEY,  # pragma: allowlist secret
            "datadog_app_key": _APP_KEY,  # pragma: allowlist secret
            "datadog_site": "datadoghq.eu",
        }
        params.update(overrides)
        return Settings(**params)

    async def test_application_key_fails_fast_with_explanatory_message(self):
        from rootcoz.main import _test_datadog_connection

        with patch(
            "rootcoz.main._integration_test_get_json", new_callable=AsyncMock
        ) as mock_get:
            result = await _test_datadog_connection(
                self._settings(datadog_api_key="f" * 40)
            )

        assert result["ok"] is False
        assert result["message"] == APPLICATION_KEY_ERROR
        mock_get.assert_not_awaited()  # no request with a misplaced key

    async def test_ddapp_prefix_in_api_slot_fails_fast_too(self):
        from rootcoz.main import _test_datadog_connection

        result = await _test_datadog_connection(
            self._settings(datadog_api_key="ddapp_tok")  # pragma: allowlist secret
        )
        assert result["ok"] is False
        assert result["message"] == APPLICATION_KEY_ERROR

    async def test_service_token_fails_fast_with_explanatory_message(self):
        from rootcoz.main import _test_datadog_connection

        with patch(
            "rootcoz.main._integration_test_get_json", new_callable=AsyncMock
        ) as mock_get:
            result = await _test_datadog_connection(
                self._settings(datadog_api_key=_SAT)
            )

        assert result["ok"] is False
        assert result["message"] == SERVICE_ACCESS_TOKEN_ERROR
        mock_get.assert_not_awaited()

    async def test_missing_app_key_is_not_configured(self):
        from rootcoz.main import _test_datadog_connection

        with patch(
            "rootcoz.main._integration_test_get_json", new_callable=AsyncMock
        ) as mock_get:
            result = await _test_datadog_connection(
                self._settings(datadog_app_key=None)
            )

        assert result["ok"] is False
        assert "not configured" in result["message"]
        assert "datadog_app_key" in result["message"]
        mock_get.assert_not_awaited()

    async def test_api_key_validated_and_app_key_reported_present(self):
        from rootcoz.main import _test_datadog_connection

        with patch(
            "rootcoz.main._integration_test_get_json", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = {"valid": True}
            result = await _test_datadog_connection(self._settings())

        assert result["ok"] is True
        assert result["details"] == {"site": "datadoghq.eu"}
        # Only the documented API-key probe: there is no side-effect-free
        # probe for the application key's event-write permission.
        assert [call.args[0] for call in mock_get.await_args_list] == [
            "https://api.datadoghq.eu/api/v1/validate",
        ]
        assert mock_get.await_args.kwargs["headers"] == _EXPECTED_HEADERS
        assert result["message"] == (
            "Datadog API key is valid (site datadoghq.eu); application key"
            " present — Datadog validates its event-write permission when the"
            " first event is published"
        )

    async def test_api_key_rejected(self):
        from rootcoz.main import _IntegrationTestError, _test_datadog_connection

        async def _get(url: str, **_kwargs: Any) -> dict[str, Any]:
            raise _IntegrationTestError("authentication failed (HTTP 401)")

        with patch("rootcoz.main._integration_test_get_json", new=_get):
            result = await _test_datadog_connection(self._settings())

        assert result["ok"] is False
        assert "API key rejected" in result["message"]

    async def test_keys_never_echoed_in_result(self):
        from rootcoz.main import _test_datadog_connection

        with patch(
            "rootcoz.main._integration_test_get_json", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = {"valid": True}
            result = await _test_datadog_connection(self._settings())

        assert _API_KEY not in str(result)
        assert _APP_KEY not in str(result)


class TestPush:
    async def test_empty_failures(self):
        mock_class, posts = _mock_http_client()
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(_context())
        assert result.success is False
        # A clean re-run still resets the previous push's non-zero gauges.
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
        assert result.details["series"] > 0
        assert result.message == "No failures to push to Datadog."

    async def test_one_event_per_failure(self):
        context = _context(
            failures=[
                _failure("test_a"),
                _failure("test_b", classification="INFRASTRUCTURE"),
                _failure("test_c", classification="CODE ISSUE"),
            ]
        )
        mock_class, posts = _mock_http_client()
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(context)

        assert result.success is True
        assert result.details["pushed"] == 3
        assert result.details["total"] == 3
        assert result.details["errors"] == []
        event_posts = _event_posts(posts)
        assert len(event_posts) == 3
        assert [_attributes(p["json"])["title"] for p in event_posts] == [
            "[PRODUCT BUG] test_a (Build #42)",
            "[INFRASTRUCTURE] test_b (Build #42)",
            "[CODE ISSUE] test_c (Build #42)",
        ]
        assert [_attributes(p["json"])["aggregation_key"] for p in event_posts] == [
            "rootcoz-job-123-test_a",
            "rootcoz-job-123-test_b",
            "rootcoz-job-123-test_c",
        ]

    async def test_posts_v2_intake_url_with_both_key_headers(self):
        mock_class, posts = _mock_http_client()
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            await _exporter().push(_context(failures=[_failure()]))

        assert posts[0]["url"] == _EVENTS_URL
        assert posts[0]["headers"] == _EXPECTED_HEADERS
        assert posts[0]["json"]["data"]["type"] == "event"

    async def test_custom_site(self):
        exporter = _exporter(site="ddog.us")
        mock_class, posts = _mock_http_client()
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            await exporter.push(_context(failures=[_failure()]))
        assert posts[0]["url"] == (
            "https://event-management-intake.ddog.us/api/v2/events"
        )

    async def test_http_error_recorded_not_raised(self):
        response = MagicMock()
        response.status_code = 500
        error = httpx.HTTPStatusError(
            "Server Error", request=MagicMock(), response=response
        )
        mock_class, _posts = _mock_http_client(responses=[error])
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(_context(failures=[_failure()]))

        assert result.success is False
        assert result.details["pushed"] == 0
        assert result.details["skipped"] == 0
        assert "test_login_flow" in result.details["errors"][0]
        assert "HTTP 500" in result.details["errors"][0]

    async def test_network_error_recorded_not_raised(self):
        mock_class, _ = _mock_http_client(
            responses=[httpx.RequestError("Connection refused")]
        )
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(_context(failures=[_failure()]))

        assert result.success is False
        assert result.details["pushed"] == 0
        assert len(result.details["errors"]) == 1

    async def test_one_failed_event_does_not_abort_the_rest(self):
        error = httpx.RequestError("boom")
        mock_class, posts = _mock_http_client(responses=[error])
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(
                _context(failures=[_failure("test_a"), _failure("test_b")])
            )

        assert len(_event_posts(posts)) == 2  # second event still attempted
        assert result.details["pushed"] == 1
        assert result.details["errors"] == ["Failed to emit Datadog event for 'test_a'"]

    async def test_non_dict_failure_entry_recorded(self):
        mock_class, _posts = _mock_http_client()
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(
                _context(failures=["not-a-dict", _failure()])
            )
        assert result.details["pushed"] == 1
        assert "non-dict" in result.details["errors"][0]

    async def test_falls_back_to_push_time_when_no_analysis_timestamp(self):
        context = _context(failures=[_failure()])
        context.analysis_timestamp = None
        mock_class, posts = _mock_http_client()
        with (
            patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class),
            patch("rootcoz.exporters.datadog.time.time", return_value=12345.0),
        ):
            await _exporter().push(context)
        assert _attributes(posts[0]["json"])["timestamp"] == _iso(12345)


class TestSeriesScoreboard:
    """One gauge per failure category per push — the dashboard scoreboard.

    A series that stops arriving keeps its last value in Datadog, so every
    category is sent on every push, zeros included.
    """

    @staticmethod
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

    async def test_one_series_request_per_push(self):
        result, posts = await self._push(_context(failures=[_failure()]))
        series_posts = _series_posts(posts)
        assert len(series_posts) == 1
        assert series_posts[0]["url"] == _SERIES_URL
        assert series_posts[0]["headers"] == _EXPECTED_HEADERS
        payload = series_posts[0]["json"]
        assert set(payload) == {"series"}
        for entry in payload["series"]:
            # The category scoreboard is a gauge; the job count is a count, so
            # Datadog sums it per team instead of averaging it down to 1.
            expected_type = 1 if entry["metric"] == _METADATA_METRIC else 3
            assert entry["type"] == expected_type
            if entry["metric"] == _METADATA_METRIC:
                # A count must carry its interval, or Datadog rejects the entry
                # and takes the whole request (gauges included) with it.
                assert entry["interval"] == 1
                assert set(entry) == {"metric", "type", "interval", "points", "tags"}
            else:
                assert set(entry) == {"metric", "type", "points", "tags"}
            assert len(entry["points"]) == 1
            assert set(entry["points"][0]) == {"timestamp", "value"}
            assert isinstance(entry["points"][0]["value"], float)
        assert result.details["series"] == len(payload["series"])

    async def test_metric_names_are_the_bounded_set(self):
        _result, posts = await self._push(_context(failures=[_failure()]))
        metrics = {
            entry["metric"] for entry in _series_posts(posts)[0]["json"]["series"]
        }
        assert metrics == {*_CATEGORY_METRICS, _METADATA_METRIC}

    async def test_classification_vocabulary_zero_filled(self):
        """A classification at zero must still be reported, or it goes stale."""
        _result, posts = await self._push(_context(failures=[_failure()]))
        values = _series_values(_series_posts(posts)[0]["json"], "tfa.classification:")
        assert set(values) == _classification_vocabulary()
        assert values["product_bug"] == 1
        assert values["code_issue"] == 0
        assert values["infrastructure"] == 0
        assert values["unknown"] == 0

    async def test_pattern_vocabulary_zero_filled(self):
        """The union storage can return for history — nothing emitted is missing."""
        _result, posts = await self._push(_context(failures=[_failure()]))
        values = _series_values(_series_posts(posts)[0]["json"], "tfa.failure_pattern:")
        assert set(values) == _pattern_vocabulary()
        assert set(values.values()) == {0}
        # The values the consumer asked to see are in the vocabulary.
        assert {"new", "intermittent", "flaky"} <= set(values)

    async def test_counts_within_a_child_scoped_context(self):
        """Values are the current build's counts, not a delta — scope already applied."""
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
        result, posts = await self._push(context)
        payload = _series_posts(posts)[0]["json"]
        classifications = _series_values(payload, "tfa.classification:")
        patterns = _series_values(payload, "tfa.failure_pattern:")
        assert classifications["code_issue"] == 2
        assert classifications["infrastructure"] == 1
        assert classifications["product_bug"] == 0
        assert patterns["flaky"] == 2
        assert patterns["infrastructure"] == 1
        assert patterns["new"] == 0
        assert sum(classifications.values()) == 3
        assert result.details["series"] == len(payload["series"])

    async def test_tags_are_job_build_and_one_category(self):
        """No per-push id, no service/env: each extra tag bills as a new metric."""
        context = _context(
            failures=[_failure()],
            history_classifications={"test_login_flow": "FLAKY"},
        )
        _result, posts = await self._push(
            context, exporter_overrides={"service": "my svc", "env": "prod"}
        )
        payload = _series_posts(posts)[0]["json"]
        for entry in payload["series"]:
            if entry["metric"] == _METADATA_METRIC:
                continue
            prefix = (
                "tfa.classification:"
                if entry["metric"] == _CLASSIFICATION_METRIC
                else "tfa.failure_pattern:"
            )
            category = [tag for tag in entry["tags"] if tag.startswith(prefix)]
            assert len(category) == 1, entry
            assert entry["tags"] == [
                "job_name:e2e-suite",
                "build_number:42",
                category[0],
            ]
            joined = " ".join(entry["tags"])
            for forbidden in (
                "rootcoz.push_id:",
                "rootcoz.analysis_id:",
                "rootcoz.failure_id:",
                "service:",
                "env:",
                "tfa.stage:",
                "child_job",
                "pushed_by:",
                "reviewed_by:",
            ):
                assert forbidden not in joined, (forbidden, entry["tags"])

    async def test_child_scoped_series_carry_the_scope(self):
        """A child push is its own series: it never overwrites the parent build."""
        context = _context(
            child_job_name="child job",
            child_build_number=7,
            failures=[_failure()],
            history_classifications={"test_login_flow": "FLAKY"},
        )
        _result, posts = await self._push(context)
        for entry in _series_posts(posts)[0]["json"]["series"]:
            if entry["metric"] == _METADATA_METRIC:
                continue
            category = [
                tag
                for tag in entry["tags"]
                if tag.startswith(("tfa.classification:", "tfa.failure_pattern:"))
            ]
            assert len(category) == 1, entry
            assert entry["tags"][:4] == [
                "job_name:e2e-suite",
                "build_number:42",
                "child_job_name:child_job",
                "child_build_number:7",
            ]
            assert _scope_id(entry["tags"]).startswith("rootcoz.scope_id:")
            assert entry["tags"][5] == category[0]

    async def test_scope_id_is_the_full_sha256_of_the_scope_pair(self):
        """The identity is the whole digest, not a truncation that can collide.

        Computed from the documented input shape here rather than asserted as a
        literal, so the test also pins the pair separator and ordering.
        """
        context = _context(
            child_job_name="child job",
            child_build_number=7,
            failures=[_failure()],
        )
        _result, posts = await self._push(context)
        expected = hashlib.sha256(b"child job\x007").hexdigest()
        assert _scope_id(_series_posts(posts)[0]["json"]["series"][0]["tags"]) == (
            f"rootcoz.scope_id:{expected}"
        )

    async def test_unscoped_series_carry_no_scope_tags(self):
        _result, posts = await self._push(_context(failures=[_failure()]))
        joined = " ".join(
            tag
            for entry in _series_posts(posts)[0]["json"]["series"]
            for tag in entry["tags"]
        )
        assert "child_job_name:" not in joined
        assert "child_build_number:" not in joined
        assert "rootcoz.scope_id:" not in joined

    async def test_colliding_child_names_get_different_scope_ids(self):
        """A lossy readable tag must not merge two distinct scopes into one series.

        ``linux/py311`` and ``linux_py311`` both sanitize to ``linux_py311``;
        same parent build and same child build number would otherwise be one
        gauge series written by two different server-side scopes.
        """
        scope_ids = []
        for child_job_name in ("linux/py311", "linux_py311"):
            _result, posts = await self._push(
                _context(
                    child_job_name=child_job_name,
                    child_build_number=3,
                    failures=[_failure()],
                )
            )
            tags = _series_posts(posts)[0]["json"]["series"][0]["tags"]
            assert "child_job_name:linux_py311" in tags
            scope_ids.append(_scope_id(tags))
        assert scope_ids[0] != scope_ids[1]

    async def test_scope_id_is_stable_across_pushes(self):
        """The scope identity is derived from the scope, never from the push."""
        scope_ids = []
        for _ in range(2):
            _result, posts = await self._push(
                _context(
                    child_job_name="child job",
                    child_build_number=7,
                    failures=[_failure()],
                )
            )
            scope_ids.append(
                _scope_id(_series_posts(posts)[0]["json"]["series"][0]["tags"])
            )
        assert scope_ids[0] == scope_ids[1]

    async def test_scoped_event_and_metric_scope_tags_are_the_same_string(self):
        """One helper renders the identity, so both sides carry the same scope."""
        context = _context(
            child_job_name="child job",
            child_build_number=7,
            failures=[_failure()],
        )
        _result, posts = await self._push(context)
        event_tags = _attributes(_event_posts(posts)[0]["json"])["tags"]
        metric_tags = [
            tag
            for entry in _series_posts(posts)[0]["json"]["series"]
            for tag in entry["tags"]
        ]
        for tag in (
            "job_name:e2e-suite",
            "build_number:42",
            "child_job_name:child_job",
            "child_build_number:7",
        ):
            assert tag in event_tags
            assert tag in metric_tags
        event_scope_ids = [
            tag for tag in event_tags if tag.startswith("rootcoz.scope_id:")
        ]
        assert len(event_scope_ids) == 1
        assert {
            tag for tag in metric_tags if tag.startswith("rootcoz.scope_id:")
        } == set(event_scope_ids)

    async def test_timestamp_matches_the_event_timestamp(self):
        context = _context(failures=[_failure()])
        with patch("rootcoz.exporters.datadog.time.time", return_value=1_700_000_000.0):
            _result, posts = await self._push(context)
        event = _event_posts(posts)[0]["json"]
        for entry in _series_posts(posts)[0]["json"]["series"]:
            assert entry["points"][0]["timestamp"] == 1_700_000_000
        assert _attributes(event)["timestamp"] == _iso(1_700_000_000)

    async def test_series_failure_recorded_but_events_still_push(self):
        ok = MagicMock()
        ok.raise_for_status = MagicMock()
        rejected = httpx.HTTPStatusError(
            "Unprocessable",
            request=MagicMock(),
            response=httpx.Response(
                422,
                json={"errors": [{"detail": "No series payload"}]},
                request=MagicMock(),
            ),
        )
        result, posts = await self._push(
            _context(failures=[_failure()]), responses=[ok, rejected]
        )

        assert len(_event_posts(posts)) == 1  # events were not rolled back
        assert result.details["pushed"] == 1
        assert result.details["errors"] == []  # event error semantics unchanged
        assert result.details["series"] == 0
        assert "No series payload" in result.details["series_error"]
        assert result.success is False
        assert "No series payload" in result.message

    async def test_series_network_error_not_raised(self):
        ok = MagicMock()
        ok.raise_for_status = MagicMock()
        result, _posts = await self._push(
            _context(failures=[_failure()]),
            responses=[ok, httpx.RequestError("Connection refused")],
        )
        assert result.details["pushed"] == 1
        assert result.details["series"] == 0
        assert "metric series" in result.details["series_error"]

    async def test_classification_series_zero_filled_when_toggle_off(self):
        """Toggle off must overwrite last push's gauges, not leave them stale."""
        _result, posts = await self._push(
            _context(failures=[_failure()]),
            exporter_overrides={"push_classifications": False},
        )
        payload = _series_posts(posts)[0]["json"]
        classifications = _series_values(payload, "tfa.classification:")
        assert {entry["metric"] for entry in payload["series"]} == {
            *_CATEGORY_METRICS,
            _METADATA_METRIC,
        }
        assert set(classifications) == _classification_vocabulary()
        # No classification data leaks into the values while the toggle is off.
        assert set(classifications.values()) == {0}

    async def test_out_of_vocabulary_values_fold_into_unknown(self):
        """A stray stored value must not open a series a zero-fill can't reset."""
        context = _context(
            failures=[_failure(classification="MYSTERY BUG")],
            history_classifications={"test_login_flow": "WEIRD PATTERN"},
        )
        result, posts = await self._push(context)
        payload = _series_posts(posts)[0]["json"]
        classifications = _series_values(payload, "tfa.classification:")
        patterns = _series_values(payload, "tfa.failure_pattern:")
        assert classifications["unknown"] == 1
        assert patterns["unknown"] == 1
        assert set(classifications) == _classification_vocabulary()
        assert set(patterns) == _pattern_vocabulary()
        assert len(payload["series"]) == (
            len(_classification_vocabulary())
            + len(_pattern_vocabulary())
            + 1  # the job-metadata point rides along in the same payload
        )
        assert result.details["series"] == len(payload["series"])
        # The events keep the raw value in their tag — only the series are bounded.
        event_tags = _attributes(_event_posts(posts)[0]["json"])["tags"]
        assert "tfa.classification:mystery_bug" in event_tags

    async def test_empty_failures_metrics_failure_not_raised(self):
        result, posts = await self._push(
            _context(failures=[]), responses=[httpx.RequestError("Connection refused")]
        )
        assert len(_series_posts(posts)) == 1
        assert result.success is False
        assert result.message == "No failures to push to Datadog."
        assert result.details["series"] == 0
        assert "metric series" in result.details["series_error"]

    async def test_no_series_after_an_auth_rejection(self):
        response = MagicMock()
        response.status_code = 401
        rejected = httpx.HTTPStatusError(
            "Unauthorized", request=MagicMock(), response=response
        )
        result, posts = await self._push(
            _context(failures=[_failure()]), responses=[rejected]
        )
        assert len(posts) == 1  # no metrics attempt with rejected keys
        assert _series_posts(posts) == []
        assert result.details["series"] == 0

    async def test_non_dict_entries_never_counted(self):
        _result, posts = await self._push(_context(failures=["not-a-dict", _failure()]))
        values = _series_values(_series_posts(posts)[0]["json"], "tfa.classification:")
        assert sum(values.values()) == 1

    async def test_metric_and_event_tags_are_the_same_string(self):
        """Lowercase on both sides, so one dashboard filter matches both."""
        context = _context(
            failures=[_failure()],
            history_classifications={"test_login_flow": "KNOWN_BUG"},
        )
        _result, posts = await self._push(context)
        event_tags = _attributes(_event_posts(posts)[0]["json"])["tags"]
        metric_tags = [
            tag
            for entry in _series_posts(posts)[0]["json"]["series"]
            for tag in entry["tags"]
        ]
        for tag in ("tfa.classification:product_bug", "tfa.failure_pattern:known_bug"):
            assert tag in event_tags
            assert tag in metric_tags


#: Declared job metadata used by the ``rootcoz.jobs.by_metadata`` tests.
_JOB_METADATA: dict[str, Any] = {
    "job_name": "e2e-suite",
    "team": "mgmt",
    "tier": "1",
    "version": "v2.1.0",
    "labels": ["pipeline"],
}


def _metadata_entries(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``rootcoz.jobs.by_metadata`` entries of one series list."""
    return [entry for entry in series if entry["metric"] == _METADATA_METRIC]


def _category_entries(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The per-category scoreboard entries of one series list."""
    return [entry for entry in series if entry["metric"] in _CATEGORY_METRICS]


def _export_series(
    context: ExportContext, timestamp: int = 1_700_000_000
) -> list[dict[str, Any]]:
    """The series entries one push would send, built without any HTTP call."""
    return _exporter()._build_series(context, timestamp)


class TestJobMetadataMetric:
    """``rootcoz.jobs.by_metadata``: one point per push, metadata tags only.

    The per-category series are keyed on the job/build identity, which makes
    them a per-build scoreboard and useless for aggregating per team. This
    metric drops the identity entirely: value ``1`` per push, tagged with the
    declared ``team``/``tier``/``version``, aggregated in Datadog.
    """

    @staticmethod
    async def _push(
        context: ExportContext,
    ) -> tuple[Any, list[dict[str, Any]]]:
        mock_class, posts = _mock_http_client()
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(context)
        return result, posts

    async def test_series_exists_once_with_only_metadata_tags(self):
        context = _context(failures=[_failure()], job_metadata=dict(_JOB_METADATA))
        _result, posts = await self._push(context)
        entries = _metadata_entries(_series_posts(posts)[0]["json"]["series"])
        assert len(entries) == 1
        entry = entries[0]
        # Count, not gauge: Datadog sums counts over the interval, so summing
        # by team reports the number of pushes. A gauge would aggregate to 1.
        assert entry["type"] == 1
        assert len(entry["points"]) == 1
        assert entry["points"][0]["value"] == 1.0
        assert entry["tags"] == ["team:mgmt", "tier:1", "version:v2.1.0"]
        # No job/build identity: a series keyed on the job is one series per
        # job again, and the aggregation per team would be gone.
        for forbidden in (
            "job_name:",
            "build_number:",
            "rootcoz.analysis_id:",
            "rootcoz.push_id:",
            "tfa.classification:",
            "labels:",
            "service:",
            "env:",
        ):
            assert forbidden not in " ".join(entry["tags"]), forbidden

    async def test_empty_dimension_is_absent_not_emitted_empty(self):
        """``team:`` / ``team:None`` would mint a junk series nobody can delete."""
        context = _context(
            failures=[_failure()],
            job_metadata={"team": "mgmt", "tier": "", "version": None},
        )
        _result, posts = await self._push(context)
        (entry,) = _metadata_entries(_series_posts(posts)[0]["json"]["series"])
        assert entry["tags"] == ["team:mgmt"]
        assert "tier:" not in " ".join(entry["tags"])
        assert "version:" not in " ".join(entry["tags"])

    async def test_no_metadata_still_emits_the_point_untagged(self):
        """The total must stay complete even when the job declares nothing."""
        _result, posts = await self._push(_context(failures=[_failure()]))
        (entry,) = _metadata_entries(_series_posts(posts)[0]["json"]["series"])
        assert entry["tags"] == []
        assert entry["points"][0]["value"] == 1.0

    async def test_category_series_are_byte_identical_with_metadata(self):
        """No existing series gains or loses a tag — that would break dashboards."""
        plain = _export_series(_context(failures=[_failure()]))
        tagged = _export_series(
            _context(failures=[_failure()], job_metadata=dict(_JOB_METADATA))
        )
        assert _category_entries(plain) == _category_entries(tagged)
        assert _category_entries(tagged), "the scoreboard must not be empty"

    async def test_child_scoped_push_still_counts_the_job_once(self):
        """The point carries no scope tags, so a scoped push cannot fork it."""
        context = _context(
            failures=[_failure()],
            child_job_name="child job",
            child_build_number=7,
            job_metadata=dict(_JOB_METADATA),
        )
        _result, posts = await self._push(context)
        (entry,) = _metadata_entries(_series_posts(posts)[0]["json"]["series"])
        assert entry["tags"] == ["team:mgmt", "tier:1", "version:v2.1.0"]

    async def test_metadata_point_rides_in_the_single_series_request(self):
        """One payload per push — the point must not cost a second API call."""
        context = _context(failures=[_failure()], job_metadata=dict(_JOB_METADATA))
        _result, posts = await self._push(context)
        series_posts = _series_posts(posts)
        assert len(series_posts) == 1
        assert series_posts[0]["url"] == _SERIES_URL
        assert len(_metadata_entries(series_posts[0]["json"]["series"])) == 1


class TestJobMetadataEventTags:
    """The event stream carries the same declared metadata tags."""

    def test_event_carries_the_metadata_tags(self):
        exporter = _exporter()
        event = exporter._build_event(
            _context(failures=[_failure()], job_metadata=dict(_JOB_METADATA)),
            _failure(),
        )
        tags = _attributes(event)["tags"]
        assert [
            tag for tag in tags if tag.split(":")[0] in {"team", "tier", "version"}
        ] == [
            "team:mgmt",
            "tier:1",
            "version:v2.1.0",
        ]

    def test_event_omits_empty_dimensions(self):
        exporter = _exporter()
        event = exporter._build_event(
            _context(failures=[_failure()], job_metadata={"team": "", "tier": "2"}),
            _failure(),
        )
        tags = _attributes(event)["tags"]
        assert "tier:2" in tags
        assert not any(tag.startswith(("team:", "version:")) for tag in tags)

    def test_event_without_metadata_carries_no_metadata_tags(self):
        event = _exporter()._build_event(_context(failures=[_failure()]), _failure())
        tags = _attributes(event)["tags"]
        assert not any(tag.startswith(("team:", "tier:", "version:")) for tag in tags)


class TestApiErrorDetail:
    """A rejected event surfaces Datadog's own error text, never just a code."""

    #: Documented v2 rejection body — ``source.pointer`` names the value that
    #: caused the error.
    _MISSING_STATUS_BODY: ClassVar[dict[str, Any]] = {
        "errors": [
            {
                "detail": "Missing required attribute in body",
                "meta": {},
                "source": {
                    "header": "Accept",
                    "parameter": "status",
                    "pointer": "/data/attributes/attributes/status",
                },
                "status": "400",
                "title": "Bad Request",
            }
        ]
    }

    @staticmethod
    def _bad_request(
        *, body: Any = None, raw: bytes | None = None
    ) -> httpx.HTTPStatusError:
        response = (
            httpx.Response(400, content=raw, request=MagicMock())
            if raw is not None
            else httpx.Response(400, json=body, request=MagicMock())
        )
        return httpx.HTTPStatusError(
            "Bad Request", request=MagicMock(), response=response
        )

    @staticmethod
    async def _push(error: httpx.HTTPError) -> Any:
        mock_class, _posts = _mock_http_client(responses=[error])
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            return await _exporter().push(_context(failures=[_failure()]))

    async def test_detail_and_pointer_in_the_error_string(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from rootcoz.exporters.datadog import logger as datadog_logger

        with capture_main_logs(caplog, logger=datadog_logger):
            result = await self._push(self._bad_request(body=self._MISSING_STATUS_BODY))

        expected = (
            "Failed to emit Datadog event for 'test_login_flow' (HTTP 400:"
            " Missing required attribute in body at"
            " /data/attributes/attributes/status)"
        )
        assert result.details["errors"] == [expected]
        # The same detail reaches the log line, from the same single parse.
        assert any(
            "Missing required attribute in body at"
            " /data/attributes/attributes/status" in record.getMessage()
            for record in caplog.records
        )

    async def test_title_used_when_detail_missing(self) -> None:
        body = {"errors": [{"title": "Bad Request", "status": "400"}]}
        result = await self._push(self._bad_request(body=body))
        assert "(HTTP 400: Bad Request)" in result.details["errors"][0]

    async def test_pointer_only_detail(self) -> None:
        body = {"errors": [{"source": {"pointer": "/data/attributes/title"}}]}
        result = await self._push(self._bad_request(body=body))
        assert "(HTTP 400: /data/attributes/title)" in result.details["errors"][0]

    @pytest.mark.parametrize(
        "raw",
        [b"", b"not json", b"<html>400</html>"],
        ids=["empty", "plain-text", "html"],
    )
    async def test_non_json_body_falls_back_to_plain_status(self, raw) -> None:
        result = await self._push(self._bad_request(raw=raw))
        assert result.details["errors"] == [
            "Failed to emit Datadog event for 'test_login_flow' (HTTP 400)"
        ]

    @pytest.mark.parametrize(
        "body",
        [
            {"errors": []},
            {"errors": "nope"},
            {"errors": ["nope"]},
            {"errors": [{}]},
            {"message": "no errors key"},
            [],
        ],
        ids=[
            "empty-list",
            "not-a-list",
            "non-dict-entry",
            "no-text",
            "no-errors-key",
            "top-level-list",
        ],
    )
    async def test_body_without_usable_detail_falls_back(self, body) -> None:
        result = await self._push(self._bad_request(body=body))
        assert result.details["errors"] == [
            "Failed to emit Datadog event for 'test_login_flow' (HTTP 400)"
        ]


class TestExporterAbc:
    def test_name_and_display_name(self):
        exporter = _exporter()
        assert exporter.name == "datadog"
        assert exporter.display_name == "Datadog"
        assert exporter.is_enabled is True

    def test_registered_in_exporter_classes(self):
        from rootcoz.main import _EXPORTER_CLASSES

        assert _EXPORTER_CLASSES["datadog"] is DatadogExporter


class TestFactory:
    """_create_exporter / _available_exporters / Settings wiring."""

    @staticmethod
    def _settings(**overrides: Any) -> Settings:
        params: dict[str, Any] = {
            "datadog_api_key": _API_KEY,  # pragma: allowlist secret
            "datadog_app_key": _APP_KEY,  # pragma: allowlist secret
            "datadog_site": "datadoghq.eu",
            "dd_push_rootcoz_url": False,
        }
        params.update(overrides)
        return Settings(**params)

    def test_create_datadog_exporter(self):
        from rootcoz.main import _create_exporter

        exporter = _create_exporter("datadog", self._settings())
        assert isinstance(exporter, DatadogExporter)
        assert exporter._push_classifications is True
        assert exporter._push_rootcoz_url is False
        assert exporter._push_tracker_links is True
        assert exporter._app_key == _APP_KEY

    def test_create_datadog_requires_both_keys(self):
        from rootcoz.main import _create_exporter

        settings = self._settings()
        settings.datadog_app_key = None
        with pytest.raises(ValueError, match="disabled or not configured"):
            _create_exporter("datadog", settings)

    def test_create_datadog_disabled_raises(self):
        from rootcoz.main import _create_exporter

        with pytest.raises(ValueError, match="disabled"):
            _create_exporter("datadog", self._settings(enable_datadog=False))

    def test_available_exporters_lists_datadog(self):
        from rootcoz.main import _available_exporters

        settings = MagicMock()
        settings.reportportal_enabled = False
        settings.datadog_enabled = True
        exporters = _available_exporters(settings)
        dd = next(e for e in exporters if e.name == "datadog")
        assert dd.display_name == "Datadog"
        assert dd.enabled is True

    def test_available_exporters_datadog_disabled(self):
        from rootcoz.main import _available_exporters

        settings = MagicMock()
        settings.reportportal_enabled = False
        settings.datadog_enabled = False
        exporters = _available_exporters(settings)
        dd = next(e for e in exporters if e.name == "datadog")
        assert dd.enabled is False


class TestSettings:
    def test_defaults(self):
        from rootcoz.config import Settings

        settings = Settings()
        assert settings.datadog_site is None
        assert settings.datadog_service is None
        assert settings.datadog_env is None
        assert settings.enable_datadog is None
        assert settings.datadog_enabled is False  # no keys
        # Content toggles default on.
        assert settings.dd_push_classifications is True
        assert settings.dd_push_rootcoz_url is True
        assert settings.dd_push_tracker_links is True
        # Manual pushes of unreviewed jobs are gated by default.
        assert settings.rp_allow_unreviewed_push is False
        assert settings.dd_allow_unreviewed_push is False

    def test_enabled_requires_both_keys_and_site(self, monkeypatch):
        from rootcoz.config import Settings

        monkeypatch.setenv("ENABLE_DATADOG", "true")
        monkeypatch.setenv("DATADOG_SITE", "datadoghq.eu")
        assert Settings().datadog_enabled is False  # no keys

        monkeypatch.setenv("DATADOG_API_KEY", "dd-key")  # pragma: allowlist secret
        assert Settings().datadog_enabled is False  # still no app key

        monkeypatch.setenv("DATADOG_APP_KEY", _APP_KEY)  # pragma: allowlist secret
        assert Settings().datadog_enabled is True

    def test_enabled_requires_site(self, monkeypatch):
        from rootcoz.config import Settings

        monkeypatch.setenv("ENABLE_DATADOG", "true")
        monkeypatch.setenv("DATADOG_API_KEY", "dd-key")  # pragma: allowlist secret
        monkeypatch.setenv("DATADOG_APP_KEY", _APP_KEY)  # pragma: allowlist secret
        assert Settings().datadog_enabled is False  # no site

        monkeypatch.setenv("DATADOG_SITE", "datadoghq.eu")
        assert Settings().datadog_enabled is True

    def test_disabled_ignores_credentials(self, monkeypatch):
        from rootcoz.config import Settings

        monkeypatch.setenv("ENABLE_DATADOG", "false")
        monkeypatch.setenv("DATADOG_API_KEY", "dd-key")  # pragma: allowlist secret
        monkeypatch.setenv("DATADOG_APP_KEY", _APP_KEY)  # pragma: allowlist secret
        monkeypatch.setenv("DATADOG_SITE", "datadoghq.eu")
        assert Settings().datadog_enabled is False

    def test_auto_enabled_by_credentials(self, monkeypatch):
        from rootcoz.config import Settings

        # None (unset) + keys + site -> auto-enabled, same as Report Portal
        monkeypatch.setenv("DATADOG_API_KEY", "dd-key")  # pragma: allowlist secret
        monkeypatch.setenv("DATADOG_APP_KEY", _APP_KEY)  # pragma: allowlist secret
        monkeypatch.setenv("DATADOG_SITE", "datadoghq.eu")
        assert Settings().enable_datadog is None
        assert Settings().datadog_enabled is True

    def test_blank_app_key_is_none(self, monkeypatch):
        from rootcoz.config import Settings

        monkeypatch.setenv("ENABLE_DATADOG", "true")
        monkeypatch.setenv("DATADOG_SITE", "datadoghq.eu")
        monkeypatch.setenv("DATADOG_API_KEY", "dd-key")  # pragma: allowlist secret
        monkeypatch.setenv("DATADOG_APP_KEY", "  ")
        settings = Settings()
        assert settings.datadog_app_key is None
        assert settings.datadog_enabled is False

    def test_settings_category_and_sensitive_registration(self):
        from rootcoz.settings_registry import (
            DEFAULTS_HIDDEN_SETTINGS as _DEFAULTS_HIDDEN_SETTINGS,
        )
        from rootcoz.settings_registry import (
            FIELD_TO_CATEGORY as _FIELD_TO_CATEGORY,
        )
        from rootcoz.settings_registry import (
            RESTART_REQUIRED_SETTINGS as _RESTART_REQUIRED_SETTINGS,
        )
        from rootcoz.settings_registry import (
            SENSITIVE_SETTINGS as _SENSITIVE_SETTINGS,
        )

        assert "Datadog" == _FIELD_TO_CATEGORY["datadog_api_key"]
        assert "Datadog" == _FIELD_TO_CATEGORY["datadog_app_key"]
        assert _FIELD_TO_CATEGORY["enable_datadog"] == "Datadog"
        assert "datadog_api_key" in _SENSITIVE_SETTINGS
        assert "datadog_app_key" in _SENSITIVE_SETTINGS
        for field in (
            "dd_push_classifications",
            "dd_push_rootcoz_url",
            "dd_push_tracker_links",
            "dd_allow_unreviewed_push",
        ):
            assert _FIELD_TO_CATEGORY[field] == "Datadog", field
            # Same registries as the rp_push_* trio: hidden from the
            # any-role defaults payload, not sensitive.
            assert field in _DEFAULTS_HIDDEN_SETTINGS, field
            assert field not in _SENSITIVE_SETTINGS, field
            # Runtime-tunable: no restart needed.
            assert field not in _RESTART_REQUIRED_SETTINGS, field
        assert _FIELD_TO_CATEGORY["rp_allow_unreviewed_push"] == "Report Portal"
        assert "rp_allow_unreviewed_push" in _DEFAULTS_HIDDEN_SETTINGS
        assert "rp_allow_unreviewed_push" not in _SENSITIVE_SETTINGS
        assert "rp_allow_unreviewed_push" not in _RESTART_REQUIRED_SETTINGS

    def test_app_key_encrypted_at_rest(self):
        """The new setting is encrypted like every other credential."""
        from rootcoz.encryption import SENSITIVE_KEYS, encrypt_sensitive_fields

        encrypted = encrypt_sensitive_fields({"datadog_app_key": _APP_KEY})
        assert encrypted["datadog_app_key"] != _APP_KEY
        assert SENSITIVE_KEYS.issuperset({"datadog_api_key", "datadog_app_key"})

    async def test_app_key_stripped_from_api_responses(self):
        """The non-sensitive settings payload never carries either key."""
        from rootcoz.main import get_default_server_settings

        payload = await get_default_server_settings(
            Settings(
                datadog_api_key=_API_KEY,  # pragma: allowlist secret
                datadog_app_key=_APP_KEY,  # pragma: allowlist secret
                datadog_site="datadoghq.eu",
            )
        )
        assert "datadog_app_key" not in payload
        assert "datadog_api_key" not in payload
        # Non-secret settings survive untouched.
        assert payload["datadog_site"] == "datadoghq.eu"


class TestEventTimestampIsPushTime:
    """The event carries the push time; the analysis time travels as a tag.

    Datadog cannot update or delete an event, so a re-push always creates a new
    one. Stamping it with the original analysis time hid that new event outside
    the recent view a reviewer actually looks at, so the analysis time became
    searchable metadata instead of the event's own clock.
    """

    def test_timestamp_is_push_time_not_analysis_time(self):
        analysis = 1_000_000 - 5 * 3600
        with patch("rootcoz.exporters.datadog.time.time", return_value=1_000_000.0):
            event = _exporter()._build_event(
                _context(analysis_timestamp=analysis), _failure()
            )
        assert _attributes(event)["timestamp"] == _iso(1_000_000)

    def test_old_analysis_still_identifiable(self):
        """A day-old analysis must not lose its own time when it is pushed."""
        analysis = 1_000_000 - 30 * 3600
        with patch("rootcoz.exporters.datadog.time.time", return_value=1_000_000.0):
            event = _exporter()._build_event(
                _context(analysis_timestamp=analysis), _failure()
            )
        assert f"rootcoz.analysis_timestamp:{analysis}" in _attributes(event)["tags"]

    def test_no_analysis_timestamp_sends_no_tag(self):
        event = _exporter()._build_event(_context(analysis_timestamp=None), _failure())
        assert not [
            tag
            for tag in _attributes(event)["tags"]
            if tag.startswith("rootcoz.analysis_timestamp:")
        ]


class TestFailureAndPushIdentity:
    """A re-push duplicates events (Datadog cannot update), so identity must
    let a dashboard count unique failures and filter one push run."""

    def test_failure_id_tag_is_the_stored_failure_id(self):
        event = _exporter()._build_event(
            _context(), _failure() | {"id": "d6499ad2-4bff-4761-86d8-cdf3a72ac43f"}
        )
        tags = _attributes(event)["tags"]
        assert "rootcoz.failure_id:d6499ad2-4bff-4761-86d8-cdf3a72ac43f" in tags

    def test_failure_id_repeats_across_pushes(self):
        """Same failure, two pushes: the id must not change."""
        failure = _failure() | {"id": "stable-id-1"}
        first = _exporter()._build_event(_context(), failure, push_id="push-a")
        second = _exporter()._build_event(_context(), failure, push_id="push-b")
        for event in (first, second):
            assert "rootcoz.failure_id:stable-id-1" in _attributes(event)["tags"]

    def test_push_id_differs_between_pushes(self):
        failure = _failure() | {"id": "stable-id-1"}
        first = _exporter()._build_event(_context(), failure, push_id="push-a")
        second = _exporter()._build_event(_context(), failure, push_id="push-b")
        assert "rootcoz.push_id:push-a" in _attributes(first)["tags"]
        assert "rootcoz.push_id:push-b" in _attributes(second)["tags"]

    @pytest.mark.asyncio
    async def test_one_push_run_shares_one_push_id(self):
        """Every event of a run carries the same id, and a second run differs."""
        exporter = _exporter()
        seen: list[dict[str, object]] = []

        class _Response:
            status_code = 202

            def raise_for_status(self) -> None:
                return None

        class _Client:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *args: object) -> bool:
                return False

            async def post(self, url: str, json: dict, headers: dict) -> _Response:
                if "series" not in json:  # the metrics request is not an event
                    seen.append(json)
                return _Response()

        context = _context(
            failures=[_failure() | {"id": "f1"}, _failure("t2") | {"id": "f2"}]
        )
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", _Client):
            await exporter.push(context)
            first_run = list(seen)
            seen.clear()
            await exporter.push(context)
            second_run = list(seen)

        def push_ids(events: list[dict]) -> set[str]:
            ids = set()
            for event in events:
                for tag in event["data"]["attributes"]["tags"]:
                    if tag.startswith("rootcoz.push_id:"):
                        ids.add(tag)
            return ids

        assert len(push_ids(first_run)) == 1, push_ids(first_run)
        assert len(push_ids(second_run)) == 1, push_ids(second_run)
        assert push_ids(first_run) != push_ids(second_run)

    def test_no_ids_no_tags(self):
        """A failure stored without an id must not emit an empty tag."""
        event = _exporter()._build_event(_context(), _failure())
        tags = _attributes(event)["tags"]
        assert not [tag for tag in tags if tag.startswith("rootcoz.failure_id:")]
        assert not [tag for tag in tags if tag.startswith("rootcoz.push_id:")]


class TestAggregationKeyClamp:
    """Datadog caps aggregation_key at 100 characters."""

    def test_short_name_unchanged(self):
        event = _exporter()._build_event(_context(), _failure("test_a"))
        assert _attributes(event)["aggregation_key"] == "rootcoz-job-123-test_a"

    def test_long_name_truncated_with_hash_suffix(self):
        test_name = "tests.test_very_long_module.TestClass::test_" + "x" * 120
        event = _exporter()._build_event(_context(), _failure(test_name))
        key = _attributes(event)["aggregation_key"]
        assert len(key) <= 100
        assert key.startswith("rootcoz-job-123-")
        digest = hashlib.sha256(test_name.encode("utf-8")).hexdigest()[:8]
        assert key.endswith(f"-{digest}")
        # The truncated test name is still visible before the digest.
        assert key != f"rootcoz-job-123-{test_name}"

    def test_long_names_never_collide(self):
        """Distinct long names sharing a prefix must produce distinct keys."""
        base = "tests.test_module.TestClass::test_scenario_" + "y" * 100
        event_a = _exporter()._build_event(_context(), _failure(base + "_one"))
        event_b = _exporter()._build_event(_context(), _failure(base + "_two"))
        key_a = _attributes(event_a)["aggregation_key"]
        key_b = _attributes(event_b)["aggregation_key"]
        assert key_a != key_b
        assert len(key_a) <= 100
        assert len(key_b) <= 100

    def test_boundary_exactly_100_chars_unchanged(self):
        """A key of exactly 100 characters fits and is not hashed."""
        test_name = "t" * (100 - len("rootcoz-job-123-"))
        event = _exporter()._build_event(_context(), _failure(test_name))
        assert _attributes(event)["aggregation_key"] == f"rootcoz-job-123-{test_name}"


class TestAuthFailFast:
    """HTTP 401/403 means the keys are bad — abort the whole push."""

    @staticmethod
    def _status_error(status: int) -> httpx.HTTPStatusError:
        response = MagicMock()
        response.status_code = status
        return httpx.HTTPStatusError(
            f"HTTP {status}", request=MagicMock(), response=response
        )

    async def test_401_aborts_remaining_events(self):
        mock_class, posts = _mock_http_client(responses=[self._status_error(401)])
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(
                _context(
                    failures=[
                        _failure("test_a"),
                        _failure("test_b"),
                        _failure("test_c"),
                    ]
                )
            )

        assert len(posts) == 1  # remaining events never attempted
        assert result.success is False
        assert result.details["pushed"] == 0
        assert result.details["skipped"] == 2
        assert result.details["errors"] == [
            "Failed to emit Datadog event for 'test_a' (HTTP 401)"
        ]
        assert "credentials" in result.message
        assert "HTTP 401" in result.message
        assert "2 event(s) skipped" in result.message

    async def test_403_aborts_remaining_events(self):
        mock_class, posts = _mock_http_client(responses=[self._status_error(403)])
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(
                _context(failures=[_failure("test_a"), _failure("test_b")])
            )

        assert len(posts) == 1
        assert result.details["skipped"] == 1
        assert "HTTP 403" in result.message

    async def test_auth_abort_after_earlier_success(self):
        """The abort message wins over earlier per-event errors/results."""
        ok = MagicMock()
        ok.raise_for_status = MagicMock()
        mock_class, posts = _mock_http_client(responses=[ok, self._status_error(401)])
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(
                _context(failures=[_failure("test_a"), _failure("test_b")])
            )

        assert len(posts) == 2
        assert result.details["pushed"] == 1
        assert result.details["skipped"] == 0
        assert "credentials" in result.message


class TestCircuitBreaker:
    """After 5 consecutive failed events, skip the rest."""

    async def test_breaks_after_five_consecutive_failures(self):
        failures = [_failure(f"test_{i}") for i in range(7)]
        responses: list[Any] = [httpx.RequestError("boom")] * 7
        mock_class, posts = _mock_http_client(responses=responses)
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(_context(failures=failures))

        assert len(_event_posts(posts)) == 5  # circuit broke, last 2 never attempted
        assert result.success is False
        assert result.details["pushed"] == 0
        assert result.details["total"] == 7
        assert result.details["skipped"] == 2
        assert len(result.details["errors"]) == 5
        assert "consecutive failed events" in result.message
        assert "2 event(s) skipped" in result.message

    async def test_success_resets_consecutive_counter(self):
        """Interleaved successes keep the push running past 5 total errors."""
        ok = MagicMock()
        ok.raise_for_status = MagicMock()
        responses: list[Any] = [
            httpx.RequestError("boom"),
            httpx.RequestError("boom"),
            httpx.RequestError("boom"),
            httpx.RequestError("boom"),
            ok,
            httpx.RequestError("boom"),
            httpx.RequestError("boom"),
            ok,
        ]
        failures = [_failure(f"test_{i}") for i in range(8)]
        mock_class, posts = _mock_http_client(responses=responses)
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(_context(failures=failures))

        assert len(_event_posts(posts)) == 8  # never broke — no run of 5 in a row
        assert result.details["pushed"] == 2
        assert result.details["skipped"] == 0
        assert len(result.details["errors"]) == 6

    async def test_non_dict_entries_count_toward_breaker(self):
        failures: list[Any] = ["not-a-dict"] * 5 + [_failure("test_ok")]
        mock_class, posts = _mock_http_client()
        with patch("rootcoz.exporters.datadog.httpx.AsyncClient", mock_class):
            result = await _exporter().push(_context(failures=failures))

        assert _event_posts(posts) == []  # broke before any event attempt
        assert result.details["skipped"] == 1
        assert result.details["pushed"] == 0


class TestSiteNormalization:
    """Site values with schemes/paths/bad hosts must not leak the API key."""

    def test_plain_site_unchanged(self):
        assert _exporter(site="datadoghq.eu")._site == "datadoghq.eu"

    def test_scheme_stripped_to_hostname(self):
        exporter = _exporter(site="https://datadoghq.eu")
        assert exporter._site == "datadoghq.eu"
        assert exporter._events_url == _EVENTS_URL

    def test_api_prefix_stripped(self):
        assert _exporter(site="api.datadoghq.eu")._site == "datadoghq.eu"
        assert _exporter(site="https://api.datadoghq.eu")._site == "datadoghq.eu"

    def test_trailing_slash_stripped(self):
        assert _exporter(site="datadoghq.eu/")._site == "datadoghq.eu"

    def test_uppercase_lowered(self):
        assert _exporter(site="DDOG.US")._site == "ddog.us"

    def test_path_only_value_parsed_as_url(self):
        exporter = _exporter(site="datadoghq.eu/some/path")
        assert exporter._site == "datadoghq.eu"
        assert exporter._events_url == _EVENTS_URL

    def test_garbage_site_rejected(self):
        with (
            patch("rootcoz.exporters.datadog.logger") as mock_logger,
            pytest.raises(ValueError, match="Invalid Datadog site"),
        ):
            _exporter(site="not a site!!")
        assert mock_logger.warning.called

    def test_no_dot_rejected(self):
        with pytest.raises(ValueError, match="Invalid Datadog site"):
            _exporter(site="localhost")

    def test_empty_site_rejected(self):
        with pytest.raises(ValueError, match="Invalid Datadog site"):
            _exporter(site="  ")

    def test_unset_site_rejected(self):
        with pytest.raises(ValueError, match="Invalid Datadog site"):
            _exporter(site="")


class TestAutoPushAnalysisTimestamp:
    """The auto-push path must emit the stored analysis timestamp.

    Same ``timestamp`` as the manual push endpoint for the same analysis —
    verified end-to-end through ``_auto_review_matching_failures`` with the
    DB-touching collaborators mocked (hermetic).
    """

    @staticmethod
    def _settings() -> Settings:
        return Settings(
            enable_auto_review=True,
            auto_push_exporters="datadog",
            datadog_api_key=_API_KEY,
            datadog_app_key=_APP_KEY,
            datadog_site="datadoghq.eu",
        )

    @staticmethod
    def _result_data() -> dict[str, Any]:
        return {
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

    async def test_auto_push_threads_stored_analysis_timestamp(self):
        from rootcoz.main import _auto_review_matching_failures

        stored = {
            "job_id": "current-job",
            "completed_at": "2026-01-01T00:00:00",
            "analysis_started_at": None,
            "created_at": None,
        }
        expected = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())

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
                        "test_a": {
                            "reviewed": True,
                            "username": AI_SYSTEM_USERNAME,
                        }
                    }
                ),
            ),
            patch(
                "rootcoz.main.get_result", new=AsyncMock(return_value=stored)
            ) as mock_get_result,
            patch(
                "rootcoz.main._build_export_context", new_callable=AsyncMock
            ) as mock_build_context,
            patch("rootcoz.main._create_exporter"),
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, self._result_data(), self._settings()
            )

        mock_get_result.assert_awaited_once_with("current-job")
        assert mock_build_context.call_args.kwargs["analysis_timestamp"] == expected

    async def test_auto_push_timestamp_none_when_job_not_stored(self):
        from rootcoz.main import _auto_review_matching_failures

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
                        "test_a": {
                            "reviewed": True,
                            "username": AI_SYSTEM_USERNAME,
                        }
                    }
                ),
            ),
            patch("rootcoz.main.get_result", new=AsyncMock(return_value=None)),
            patch(
                "rootcoz.main._build_export_context", new_callable=AsyncMock
            ) as mock_build_context,
            patch("rootcoz.main._create_exporter"),
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, self._result_data(), self._settings()
            )

        assert mock_build_context.call_args.kwargs["analysis_timestamp"] is None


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
