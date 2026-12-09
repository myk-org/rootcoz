"""Tests for the WaiverDB-only Greenwave exporter plugin (issue #183)."""

import asyncio
import base64
import json
import logging
import os
from collections.abc import Callable
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import ValidationError

from rootcoz.config import (
    Settings,
    greenwave_scheme_error,
    validate_greenwave_tag_pattern,
    validate_greenwave_url_structure,
)
from rootcoz.exporters.base import (
    ExportContext,
    ExporterPrerequisiteError,
    ExporterResult,
    ReviewersUnavailable,
)
from rootcoz.exporters.greenwave_auth import UserSSOGreenwaveTokens
from rootcoz.exporters.greenwave_exporter import (
    GREENWAVE_TEMPLATE_VARS,
    GreenwaveExporter,
    _compose_waiver_comment,
    _positive_integer_response_id,
    _resolve_scope_identity,
    _sanitize_error,
    extract_greenwave_tag_vars,
    find_literal_placeholders,
    normalize_waiverdb_api_base,
    render_greenwave_template,
    resolve_greenwave_defaults,
)
from rootcoz.storage import AI_SYSTEM_USERNAME
from tests.conftest import build_test_env as _build_env
from tests.conftest import capture_main_logs

WAIVERDB_BASE = "https://waiverdb.example.com"
WAIVERDB_URL = f"{WAIVERDB_BASE}/api/v1.0"
DEFAULT_SUBJECT = "hco-bundle-registry-container-v4.23.0.rhel9-146"
DEFAULT_PRODUCT_VERSION = "hco-bundle-registry-container-v4.23.0"
DEFAULT_TESTCASE = (
    "cnv-qe.product-build.fresh-install.tier-2.test-pytest-cnv-423-network-gating"
)
DEFAULT_COMMENT = "Known tier-2 flake tracked in CNV-99405"


def _greenwave_env(**overrides: str) -> dict[str, str]:
    """Baseline env with Greenwave WaiverDB configured (bearer mode)."""
    env = _build_env(
        GREENWAVE_URL=WAIVERDB_URL,
        GREENWAVE_API_TOKEN="wdb-token",  # pragma: allowlist secret
        GREENWAVE_SUBJECT_TYPE="product-build",
    )
    env.update(overrides)
    return env


def _make_settings(mode: str = "bearer", **env_overrides: str) -> Settings:
    """Build Settings under a patched environment.

    The auth mode is DB-only (the env var is ignored), so it is passed as
    an init kwarg — the same way ``get_settings()`` merges DB overrides.
    """
    with patch.dict(os.environ, _greenwave_env(**env_overrides), clear=True):
        return Settings(_env_file=None, greenwave_auth_mode=mode)


def _failure(
    test_name: str,
    classification: str = "",
    details: str = "",
) -> dict[str, Any]:
    """Build a FailureAnalysis-compatible dict for ExportContext.failures."""
    return {
        "test_name": test_name,
        "error": "boom",
        "analysis": {"classification": classification, "details": details},
    }


def _make_context(
    failures: list[Any],
    *,
    job_name: str = "my-job",
    build_number: str = "42",
    report_url: str = "https://rootcoz.example.com/results/job-123",
    subject_identifier: str | None = DEFAULT_SUBJECT,
    waiver_comment: str | None = DEFAULT_COMMENT,
    product_version: str | None = DEFAULT_PRODUCT_VERSION,
    testcase: str | None = DEFAULT_TESTCASE,
    testcases: list[str] | None = None,
    reviewed_by: dict[str, str] | None = None,
    reviews_unavailable: bool = False,
    pushed_by: str = "operator",
    effective_classifications: dict[tuple[str, str, int], str] | None = None,
    child_job_name: str | None = None,
    child_build_number: int | None = None,
    job_metadata: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    tracked_in_links: dict[str, list[dict[str, Any]]] | None = None,
) -> ExportContext:
    return ExportContext(
        job_id="job-123",
        job_name=job_name,
        build_number=build_number,
        jenkins_url="https://jenkins.example.com",
        failures=failures,
        report_url=report_url,
        subject_identifier=subject_identifier,
        waiver_comment=waiver_comment,
        product_version=product_version,
        testcase=testcase,
        testcases=testcases,
        reviewed_by=reviewed_by if reviewed_by is not None else {},
        reviews_unavailable=reviews_unavailable,
        pushed_by=pushed_by,
        effective_classifications=effective_classifications or {},
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        job_metadata=job_metadata or {},
        tags=list(tags or []),
        tracked_in_links=tracked_in_links or {},
    )


def _run_push(exporter: GreenwaveExporter, context: ExportContext) -> ExporterResult:
    """Run the async push() method from sync test code."""
    return asyncio.run(exporter.push(context))


@contextmanager
def _mock_waiver_http(
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    *,
    status_code: int = 201,
    response_json: dict[str, Any] | None = None,
    error: Exception | None = None,
    transport_cls: type[httpx.MockTransport] = httpx.MockTransport,
):
    """Route ``GreenwaveExporter``'s ``httpx.AsyncClient`` through MockTransport.

    Yields a list of ``(request, decoded_json_body)`` pairs captured on every
    outbound HTTP request.
    """
    recorded: list[tuple[httpx.Request, dict[str, Any]]] = []
    real_client = httpx.AsyncClient

    def _default_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        recorded.append((request, body))
        if error is not None:
            raise error
        return httpx.Response(
            status_code,
            json=response_json if response_json is not None else {"id": 201},
        )

    def _wrapped_handler(request: httpx.Request) -> httpx.Response:
        if handler is None:
            return _default_handler(request)
        body = json.loads(request.content.decode()) if request.content else {}
        recorded.append((request, body))
        return handler(request)

    def _factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport_cls(_wrapped_handler)
        return real_client(**kwargs)

    with patch(
        "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient",
        _factory,
    ):
        yield recorded


def _failing_close_transport(
    error: Exception,
) -> tuple[type[httpx.MockTransport], list[int]]:
    """Build a MockTransport subclass whose aclose() records calls and raises."""
    close_calls: list[int] = []

    class _FailingCloseTransport(httpx.MockTransport):
        async def aclose(self) -> None:
            close_calls.append(1)
            raise error

    return _FailingCloseTransport, close_calls


def _export_push_audit_calls(mock_audit: AsyncMock) -> list:
    """Return ``record_audit`` calls recorded for the ``export.push`` action."""
    return [
        c for c in mock_audit.call_args_list if c.kwargs.get("action") == "export.push"
    ]


class TestGreenwaveSettings:
    """Settings-level configuration for the WaiverDB Greenwave exporter."""

    def test_disabled_by_default(self):
        with patch.dict(os.environ, _build_env(), clear=True):
            settings = Settings(_env_file=None)
            assert not settings.greenwave_enabled

    def test_enabled_when_mode_fields_configured(self):
        settings = _make_settings()
        assert settings.greenwave_enabled

    def test_unset_mode_disables_even_with_url_and_token(self):
        """No mode selected -> disabled, regardless of stored credentials."""
        with patch.dict(os.environ, _greenwave_env(), clear=True):
            settings = Settings(_env_file=None)
        assert not settings.greenwave_enabled

    def test_env_var_auth_mode_is_ignored(self):
        """GREENWAVE_AUTH_MODE is DB-only — the env var never selects a mode."""
        env = _greenwave_env(GREENWAVE_AUTH_MODE="bearer")
        with patch.dict(os.environ, env, clear=True):
            settings = Settings(_env_file=None)
        assert settings.greenwave_auth_mode is None
        assert not settings.greenwave_enabled

    def test_disabled_when_url_missing(self):
        env = _build_env(GREENWAVE_API_TOKEN="wdb-token")  # pragma: allowlist secret
        with patch.dict(os.environ, env, clear=True):
            settings = Settings(_env_file=None, greenwave_auth_mode="bearer")
            assert not settings.greenwave_enabled

    def test_disabled_when_bearer_token_missing(self):
        env = _build_env(GREENWAVE_URL=WAIVERDB_URL)
        with patch.dict(os.environ, env, clear=True):
            settings = Settings(_env_file=None, greenwave_auth_mode="bearer")
            assert not settings.greenwave_enabled

    def test_none_mode_needs_only_url(self):
        for loopback in ("http://127.0.0.1:8899", "http://localhost:8080"):
            env = _build_env(GREENWAVE_URL=loopback)
            with patch.dict(os.environ, env, clear=True):
                settings = Settings(_env_file=None, greenwave_auth_mode="none")
            assert settings.greenwave_enabled

        remote_env = _build_env(GREENWAVE_URL="http://waiverdb.example.com")
        with patch.dict(os.environ, remote_env, clear=True):
            remote = Settings(_env_file=None, greenwave_auth_mode="none")
        assert not remote.greenwave_enabled

    def test_explicitly_disabled_overrides_config(self):
        settings = _make_settings(ENABLE_GREENWAVE="false")
        assert not settings.greenwave_enabled

    def test_explicitly_enabled_with_missing_url_warns(self):
        env = _build_env(ENABLE_GREENWAVE="true")
        with (
            patch.dict(os.environ, env, clear=True),
            patch("rootcoz.config.logger") as mock_logger,
        ):
            settings = Settings(_env_file=None, greenwave_auth_mode="bearer")
            assert not settings.greenwave_enabled
            assert mock_logger.warning.called

    def test_explicitly_enabled_without_mode_warns(self):
        env = _greenwave_env(ENABLE_GREENWAVE="true")
        with (
            patch.dict(os.environ, env, clear=True),
            patch("rootcoz.config.logger") as mock_logger,
        ):
            settings = Settings(_env_file=None)
            assert not settings.greenwave_enabled
            assert any(
                "no Greenwave auth method" in str(c.args[0])
                for c in mock_logger.warning.call_args_list
            )

    def test_blank_url_becomes_none(self):
        settings = _make_settings(GREENWAVE_URL="   ")
        assert settings.greenwave_url is None
        assert not settings.greenwave_enabled

    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://user:pass@waiverdb.example.com",  # pragma: allowlist secret
            "https://waiverdb.example.com?token=secret",
            "https://waiverdb.example.com#section",
            "not-a-url",
        ],
    )
    def test_invalid_greenwave_url_rejected(self, bad_url: str):
        env = _greenwave_env(GREENWAVE_URL=bad_url)
        with (
            patch.dict(os.environ, env, clear=True),
            pytest.raises(ValueError, match="GREENWAVE_URL"),
        ):
            Settings(_env_file=None)

    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://waiverdb.example.com/api\r\nX: 1",
            "https://waiverdb.example.com/a b",
            "https://waiverdb.example.com/api\x00",
        ],
    )
    def test_url_structure_rejects_whitespace_and_control_chars(self, bad_url: str):
        """Structure validation refuses whitespace/control chars."""
        with pytest.raises(ValueError, match="GREENWAVE_URL"):
            validate_greenwave_url_structure(bad_url, "GREENWAVE_URL")

    def test_url_structure_accepts_a_plain_host(self):
        validate_greenwave_url_structure(WAIVERDB_URL, "GREENWAVE_URL")

    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://[::1",
            "ftp://waiverdb.example.com",
            "file://localhost/etc/passwd",
            "//waiverdb.example.com",
        ],
    )
    def test_url_structure_rejects_malformed_ipv6_and_non_http_schemes(
        self, bad_url: str
    ):
        """Only a bare http(s) URL with a hostname is a Greenwave target."""
        with pytest.raises(ValueError, match="Invalid GREENWAVE_URL:"):
            validate_greenwave_url_structure(bad_url, "GREENWAVE_URL")

    def test_http_url_scheme_mismatch_is_not_a_construction_error(self):
        """Plain http + a credential mode must not crash Settings."""
        env = _greenwave_env(GREENWAVE_URL="http://waiverdb.example.com")
        with patch.dict(os.environ, env, clear=True):
            assert Settings(_env_file=None).greenwave_enabled is False
            assert Settings(_env_file=None, greenwave_auth_mode="none")
            assert Settings(_env_file=None, greenwave_auth_mode="bearer")

    def test_get_settings_keeps_db_overrides_on_scheme_mismatch(self):
        """An env http URL + DB mode must not wipe the DB overrides."""
        from rootcoz.config import (
            clear_db_settings_cache,
            get_settings,
            update_db_settings_cache,
        )

        env = _greenwave_env(GREENWAVE_URL="http://waiverdb.example.com")
        with patch.dict(os.environ, env, clear=True):
            update_db_settings_cache(
                {"greenwave_auth_mode": "bearer", "greenwave_basic_user": "svc"}
            )
            try:
                settings = get_settings()
            finally:
                clear_db_settings_cache()
        assert settings.greenwave_auth_mode == "bearer"
        assert settings.greenwave_basic_user == "svc"
        assert settings.greenwave_url == "http://waiverdb.example.com"

    def test_oidc_token_url_userinfo_is_a_construction_error(self):
        env = _greenwave_env(
            GREENWAVE_OIDC_TOKEN_URL="https://u:p@sso.example.com",  # pragma: allowlist secret
        )
        with (
            patch.dict(os.environ, env, clear=True),
            pytest.raises(ValueError, match="GREENWAVE_OIDC_TOKEN_URL"),
        ):
            Settings(_env_file=None, greenwave_auth_mode="oidc")

    def test_invalid_greenwave_port_rejected(self):
        env = _greenwave_env(GREENWAVE_URL="https://waiverdb.example.com:bad")
        with (
            patch.dict(os.environ, env, clear=True),
            pytest.raises(ValueError, match="invalid port"),
        ):
            Settings(_env_file=None)

    def test_auto_push_without_auto_review_warns(self):
        """AUTO_PUSH_EXPORTERS with auto-review disabled is inert, not fatal."""
        env = _greenwave_env(
            AUTO_PUSH_EXPORTERS="greenwave", ENABLE_AUTO_REVIEW="false"
        )
        with (
            patch.dict(os.environ, env, clear=True),
            patch("rootcoz.config.logger") as mock_logger,
        ):
            settings = Settings(_env_file=None)
        assert settings.auto_push_exporters == "greenwave"
        assert settings.enable_auto_review is False
        assert any(
            "auto-push will not run" in str(c.args[0])
            for c in mock_logger.warning.call_args_list
        )

    def test_auto_push_with_auto_review_accepted(self):
        env = _greenwave_env(AUTO_PUSH_EXPORTERS="greenwave")
        with patch.dict(os.environ, env, clear=True):
            settings = Settings(_env_file=None)
        assert settings.auto_push_exporters == "greenwave"

    def test_defaults_are_waiverdb_ready(self):
        with patch.dict(os.environ, {}, clear=True):
            bare_defaults = Settings(_env_file=None)
        assert bare_defaults.greenwave_subject_type == ""
        assert bare_defaults.greenwave_krb5_service == "HTTP"
        assert bare_defaults.greenwave_verify_ssl is True

        settings = _make_settings(GREENWAVE_SUBJECT_TYPE="")
        assert settings.greenwave_url == WAIVERDB_URL
        assert settings.greenwave_policy_url is None
        assert settings.greenwave_subject_type == ""
        assert "greenwave_waivable_classifications" not in Settings.model_fields
        assert not hasattr(settings, "greenwave_waivable_set")
        assert settings.greenwave_tag_pattern == ""
        assert settings.greenwave_default_subject_identifier == ""
        assert settings.greenwave_default_testcase == ""
        assert settings.greenwave_default_product_version == ""
        assert settings.greenwave_default_waiver_comment == ""

    def test_default_template_settings_strip_whitespace_and_document_placeholders(self):
        settings = _make_settings(
            GREENWAVE_TAG_PATTERN=r"  ^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$  ",
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="  pkg-{version}-{build_number}  ",
            GREENWAVE_DEFAULT_TESTCASE="  {team}.{tier}.{job_name}  ",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="  product-{version}  ",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="   ",
        )
        assert (
            settings.greenwave_tag_pattern
            == r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$"
        )
        assert (
            settings.greenwave_default_subject_identifier
            == "pkg-{version}-{build_number}"
        )
        assert settings.greenwave_default_testcase == "{team}.{tier}.{job_name}"
        assert settings.greenwave_default_product_version == "product-{version}"
        assert settings.greenwave_default_waiver_comment == ""
        subject_type_desc = (
            Settings.model_fields["greenwave_subject_type"].description or ""
        )
        assert "/api/v1.0/policies" in subject_type_desc
        assert "/api/v1.0/permissions" in subject_type_desc

        tag_pattern_desc = (
            Settings.model_fields["greenwave_tag_pattern"].description or ""
        )
        assert "{tag}" in tag_pattern_desc
        assert "{ver}" in tag_pattern_desc
        assert "built-in build-tag" in tag_pattern_desc

        for field_name in (
            "greenwave_default_subject_identifier",
            "greenwave_default_testcase",
            "greenwave_default_product_version",
            "greenwave_default_waiver_comment",
        ):
            desc = Settings.model_fields[field_name].description or ""
            for var in (*GREENWAVE_TEMPLATE_VARS, "ver"):
                assert f"{{{var}}}" in desc
            assert "built-in build-tag extraction" in desc
            if field_name == "greenwave_default_subject_identifier":
                assert "fail closed" in desc
                assert "Only when unset falls back" in desc
                assert "built-in or GREENWAVE_TAG_PATTERN" in desc
                assert "<job_name>-<build_number>" in desc
                assert "/api/v1.0/policies" in desc
                assert "/api/v1.0/permissions" in desc
            elif field_name == "greenwave_default_testcase":
                assert "fail closed" in desc
                assert "Only when unset falls back" in desc
                assert "job_name" in desc
                assert "/api/v1.0/policies" in desc
                assert "/api/v1.0/permissions" in desc
            elif field_name == "greenwave_default_product_version":
                assert "fail closed" in desc
                assert "Only when unset falls back" in desc
                assert "job_metadata.version" in desc
                assert "/api/v1.0/policies" in desc
                assert "/api/v1.0/permissions" in desc
            else:
                assert "new line below the 3-line base RootCoz WaiverDB comment" in desc
                assert "multi-line" in desc
                assert "\\n preserved" in desc
                assert "base RootCoz comment" in desc

    @pytest.mark.parametrize(
        "pattern",
        [
            "",
            "   ",
            r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$",
            r"^v(?P<release>\d+\.\d+\.\d+)(?:\.[a-z]+\d+)?-\d+$",
            r"^(?P<distro>[a-z]+)(?P<major>\d+)$",
            r"^v(?P<release>\d+\.\d+)[a-z]+\d+$",
            r"^v(?P<release>\d+\.\d+)\.[a-z]?\d+$",
            r"^v(?P<release>\d+\.\d+\.\d+)\.[a-z]?\d+$",
            r"^[A-Z]+[0-9]+$",
            r"^release-(?P<release>\d+\.\d+\.\d+)(?:-\d+)?$",
            r"^(?:release-)?[a-z]+$",
            r"^(?:v-|rel-)?[a-z]+$",
            r"^(?:release-)?(?P<release>\d+\.\d+\.\d+)$",
            r"^(?:foo|bar)?\d+$",
            r"^(?:rhel|el)?\d+$",
            r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?[a-z]+$",
            r"^v(?P<release>\d+\.\d+\.\d+)(?:\.(?:rhel|el)\d+)?-\d+$",
            r".*-v(?P<release>\d+\.\d+\.\d+)$",
            r".*-(?P<release>\d+)$",
            r".*-[a-z]+$",
            r"(?:foo|bar)",
            r"(?:foo|bar)?",
            r"(?:.*foo|.*bar)",
            r"(?P<ver>[0-9]{1,2}\.[0-9]{1,2})",
            r"a{999999999}",
            r"a" * 256,
        ],
    )
    def test_greenwave_tag_pattern_accepts_valid_patterns(self, pattern: str):
        assert validate_greenwave_tag_pattern(pattern) == pattern.strip()
        settings = _make_settings(GREENWAVE_TAG_PATTERN=pattern)
        assert settings.greenwave_tag_pattern == pattern.strip()

    def test_greenwave_template_vars_single_source_and_generic_description(self):
        from rootcoz.config import GREENWAVE_RESERVED_TAG_GROUPS
        from rootcoz.config import GREENWAVE_TEMPLATE_VARS as CONFIG_TEMPLATE_VARS

        assert GREENWAVE_TEMPLATE_VARS is CONFIG_TEMPLATE_VARS
        assert GREENWAVE_RESERVED_TAG_GROUPS == frozenset(CONFIG_TEMPLATE_VARS)
        desc = Settings.model_fields["greenwave_tag_pattern"].description or ""
        assert "release-" in desc
        assert "rhel" not in desc.lower()

    @pytest.mark.parametrize(
        ("pattern", "expected_error"),
        [
            ("a" * 257, "at most 256"),
            ("[unclosed", "not a valid regex"),
            ("(?P<bad", "not a valid regex"),
            ("(a+)+", "nested quantifiers"),
            ("(.+)*", "nested quantifiers"),
            ("(a*)+", "nested quantifiers"),
            (r"(\w+){2,}", "nested quantifiers"),
            ("((a+)b)*", "nested quantifiers"),
            ("([a-z]+)+", "nested quantifiers"),
            ("(a+?)+?", "nested quantifiers"),
            ("(a++)++", "nested quantifiers"),
            ("(a?){25}a{25}", "nested quantifiers"),
            ("(a|a)+$", "alternation inside a repeating quantifier"),
            ("(a|aa)+$", "alternation inside a repeating quantifier"),
            ("([a-z]|[a-z])+$", "alternation inside a repeating quantifier"),
            ("(?:foo|bar)+", "alternation inside a repeating quantifier"),
            (".*-.*-.*-.*-.*-.*-end$", "multiple unbounded wildcard/broad quantifiers"),
            (".*-.*$", "multiple unbounded wildcard/broad quantifiers"),
            (".*.*$", "multiple unbounded wildcard/broad quantifiers"),
            (r".{2,}-.{2,}$", "multiple unbounded wildcard/broad quantifiers"),
            (r"(?:.*foo|bar)-.*$", "multiple unbounded wildcard/broad quantifiers"),
            (r"[^\n]*-" * 10 + "end$", "multiple unbounded wildcard/broad quantifiers"),
            (
                r"[\s\S]*-" * 10 + "end$",
                "multiple unbounded wildcard/broad quantifiers",
            ),
            (
                r"[\w\W]*-" * 10 + "end$",
                "multiple unbounded wildcard/broad quantifiers",
            ),
            (r"[^!]+-" * 10 + "end$", "multiple unbounded wildcard/broad quantifiers"),
            (r"\S+-" * 10 + "end$", "multiple unbounded wildcard/broad quantifiers"),
            (r"\D+-" * 10 + "end$", "multiple unbounded wildcard/broad quantifiers"),
            (r"\w+a" * 10 + "b", "multiple unbounded wildcard/broad quantifiers"),
            (r"[\s\S]+a[\s\S]+b", "multiple unbounded wildcard/broad quantifiers"),
            (
                r"^0+..ab(?:ab)+..cd(?:cd)+",
                "multiple unbounded wildcard/broad quantifiers",
            ),
            (r".*..a+", "multiple unbounded wildcard/broad quantifiers"),
            (r".*\wa+", "multiple unbounded wildcard/broad quantifiers"),
            (r"^a+.{2}ba+", "multiple unbounded wildcard/broad quantifiers"),
            (r"^a+.{50}ba+", "multiple unbounded wildcard/broad quantifiers"),
            (r"^a+(?:.b){2}c+", "multiple unbounded wildcard/broad quantifiers"),
            ("a+a+a+a+a+a+a+b", "adjacent variable-length quantifiers"),
            (r".*-[a-]{64}a+", "adjacent variable-length quantifiers"),
            (r".*-[a-][a-]a+", "adjacent variable-length quantifiers"),
            (r"\S+-[a-]{64}a+", "adjacent variable-length quantifiers"),
            (r".*-[a-][ab]b+", "adjacent variable-length quantifiers"),
            (r".*-(?:[cd][bc][ab][a-]){10}d+", "adjacent variable-length quantifiers"),
            (r".*a(?:ba){0,2}", "adjacent variable-length quantifiers"),
            (r".*a(?:ba){1,3}", "adjacent variable-length quantifiers"),
            (r"^a+[ab]b+", "adjacent variable-length quantifiers"),
            (r"^a+[ab][bc]c+", "adjacent variable-length quantifiers"),
            (r"^a+[a-z]{4}b+", "adjacent variable-length quantifiers"),
            (r"^a+.b+", "adjacent variable-length quantifiers"),
            (r"^a+.bb+.cc+", "adjacent variable-length quantifiers"),
            (
                r".*aa+(?:a|aa)(?:a|aa)(?:a|aa)(?:a|aa)(?:a|aa)(?:a|aa)b",
                "adjacent variable-length quantifiers",
            ),
            (
                r".*0(?P<release>\d+)(?:0|00){6}x",
                "adjacent variable-length quantifiers",
            ),
            (
                r".*[a-z][a-z]+(?:a|aa){6}b",
                "adjacent variable-length quantifiers",
            ),
            (r"\S+aa+", "adjacent variable-length quantifiers"),
            (r"\w+aa+", "adjacent variable-length quantifiers"),
            (r"[^!]+aa+", "adjacent variable-length quantifiers"),
            (r".*a(?:ba)+", "adjacent variable-length quantifiers"),
            (r".*ab(?:ab)+", "adjacent variable-length quantifiers"),
            ("a+a" * 10 + "b", "adjacent variable-length quantifiers"),
            ("a+?a" * 10 + "b", "adjacent variable-length quantifiers"),
            ("a+a{2}" * 10 + "!", "adjacent variable-length quantifiers"),
            (r"\d+0" * 10 + "!", "adjacent variable-length quantifiers"),
            ("[a-z]+b" * 10 + "!", "adjacent variable-length quantifiers"),
            ("(?:ab)+ab" * 10 + "!", "adjacent variable-length quantifiers"),
            ("(?:abc)+abc" * 8 + "!", "adjacent variable-length quantifiers"),
            ("(a+)(a+)", "adjacent variable-length quantifiers"),
            (r"(?P<a>\w+)(?P<b>\w+)", "adjacent variable-length quantifiers"),
            (r"\d+\d+", "adjacent variable-length quantifiers"),
            (r"[a-z0-9]+\d+", "adjacent variable-length quantifiers"),
            (r"\w+\d+", "adjacent variable-length quantifiers"),
            (r"[^0-9]+\d+", "adjacent variable-length quantifiers"),
            (r"[\da-z]+\d+", "adjacent variable-length quantifiers"),
            (r"[\da-z]+[a-z]+", "adjacent variable-length quantifiers"),
            ("a+b*a+", "adjacent variable-length quantifiers"),
            ("[\u0660-\u0669]+\\d+", "adjacent variable-length quantifiers"),
            (r".*(?P<release>\d+\.\d+\.\d+)$", "adjacent variable-length quantifiers"),
            ("(?:a+)?a+", "adjacent variable-length quantifiers"),
            ("(a+){1}a+", "adjacent variable-length quantifiers"),
            ("(a+)?(a+)?", "adjacent variable-length quantifiers"),
            ("a+b?a+", "adjacent variable-length quantifiers"),
            ("a+b{0,3}a+", "adjacent variable-length quantifiers"),
            ("a{0,3}a+", "adjacent variable-length quantifiers"),
            ("a+(?:|b)a+", "adjacent variable-length quantifiers"),
            ("(?:a+|b)a+", "adjacent variable-length quantifiers"),
            ("(?P<x>ca+)(?P<y>a+d)", "adjacent variable-length quantifiers"),
            (r"a+\Ba+", "adjacent variable-length quantifiers"),
            ("a?a?b", "adjacent variable-length quantifiers"),
            ("a{0,3}a{0,3}b", "adjacent variable-length quantifiers"),
            ("[a-z]?[a-z]?[a-z]?x", "adjacent variable-length quantifiers"),
            ("(?:a?){1}a?b", "adjacent variable-length quantifiers"),
            ("a?" * 100 + "b", "adjacent variable-length quantifiers"),
            ("a?" * 30 + "b", "adjacent variable-length quantifiers"),
            (".?" * 24 + "b", "adjacent variable-length quantifiers"),
            (r"\w?" * 24 + "b", "adjacent variable-length quantifiers"),
            ("[^x]?" * 24 + "b", "adjacent variable-length quantifiers"),
            (".{0,3}" * 12 + "b", "adjacent variable-length quantifiers"),
            ("(?:aa)?" * 22 + "b", "adjacent variable-length quantifiers"),
            ("(?:ba+)?" * 22 + "c", "maximum backtracking choice complexity"),
            ("(?:a|aa)?" * 16 + "b", "adjacent variable-length quantifiers"),
            (r"(?:\.a)?" * 22 + "b", "maximum backtracking choice complexity"),
            (r"(?:\.rhel\d+)?" * 18, "maximum backtracking choice complexity"),
            (r"(?:\.rhel\d+)?" * 20, "at most 256"),
            ("(?:a|aa)" * 28 + "b", "maximum backtracking choice complexity"),
            ("(?:a|)" * 30 + "b", "maximum backtracking choice complexity"),
            (r"(?:\.a)?x" * 7, "maximum backtracking choice complexity"),
            ("a{0,64}", "maximum backtracking choice complexity"),
            (r"(?#[)(a+)+$", "only allows"),
            ("(?x)#[\n(a+)+$", "only allows"),
            (r"(?x)( a+ ) +$", "only allows"),
            (r"(?#comment)v1", "only allows"),
            (r"(?i)v1", "only allows"),
            (r"(?i:v1)", "only allows"),
            (r"(?=\d+)v1", "only allows"),
            (r"(?!foo)v1", "only allows"),
            (r"(?<=v)\d+", "only allows"),
            (r"(?<!v)\d+", "only allows"),
            (r"(?>a+)+", "only allows"),
            (r"(a)(?(1)b|c)", "only allows"),
            (r"(?P<x>a+)(?P=x)+", "only allows"),
            (r"(a+)\1+", "backreferences"),
            ("(?P<job_name>.*)", "reserved built-in"),
            ("(?P<build_number>\\d+)", "reserved built-in"),
            ("(?P<team>\\w+)", "reserved built-in"),
            ("(?P<tier>\\w+)", "reserved built-in"),
            ("(?P<version>\\w+)", "reserved built-in"),
            ("(?P<tag>\\w+)", "reserved built-in"),
            ("(?P<Release>\\d+)", r"\^\[a-z\]"),
            ("(?P<_priv>\\d+)", r"\^\[a-z\]"),
        ],
    )
    def test_greenwave_tag_pattern_rejects_invalid_patterns(
        self, pattern: str, expected_error: str
    ):
        with pytest.raises(ValueError, match=expected_error):
            validate_greenwave_tag_pattern(pattern)
        with pytest.raises(ValidationError, match=expected_error):
            _make_settings(GREENWAVE_TAG_PATTERN=pattern)

    def test_variable_length_chain_refused_before_any_tag_is_matched(self):
        """No compiled pattern survives to be searched with an a-only tag.

        ``a?``x100+b backtracks exponentially on a tag of 80 ``a``s, but the
        pattern is refused at validation time (by the standalone validator and
        by Settings construction), so ``compiled.search`` never sees that tag.
        """
        pattern = "a?" * 100 + "b"
        with pytest.raises(ValueError, match="variable-length"):
            validate_greenwave_tag_pattern(pattern)
        with pytest.raises(ValidationError, match="variable-length"):
            _make_settings(GREENWAVE_TAG_PATTERN=pattern)


class TestGreenwaveSchemeError:
    """Only the targets the selected mode actually uses are judged."""

    def test_inactive_http_oidc_token_url_is_ignored(self):
        settings = _make_settings(
            "bearer",
            GREENWAVE_OIDC_TOKEN_URL="http://sso.example.com/token",
        )
        assert greenwave_scheme_error(settings, "bearer") is None

    def test_unset_mode_is_inert(self):
        settings = _make_settings(
            "",
            GREENWAVE_URL="http://waiverdb.example.com",
        )
        assert greenwave_scheme_error(settings, "") is None

    def test_active_http_oidc_token_url_is_rejected(self):
        settings = _make_settings(
            "oidc",
            GREENWAVE_OIDC_TOKEN_URL="http://sso.example.com/token",
            GREENWAVE_OIDC_CLIENT_ID="client-id",
            GREENWAVE_OIDC_CLIENT_SECRET="client-secret",  # pragma: allowlist secret
        )
        message = greenwave_scheme_error(settings, "oidc")
        assert message is not None
        assert "GREENWAVE_OIDC_TOKEN_URL" in message

    def test_http_waiverdb_url_rejected_in_credential_mode_and_allowed_in_none(self):
        for mode in ("bearer", "sso", "none"):
            remote = _make_settings(mode, GREENWAVE_URL="http://waiverdb.example.com")
            message = greenwave_scheme_error(remote, mode)
            assert message is not None, mode
            assert "GREENWAVE_URL" in message

        for loopback in ("http://127.0.0.1:8899", "http://localhost:8080"):
            settings_none = _make_settings("none", GREENWAVE_URL=loopback)
            assert greenwave_scheme_error(settings_none, "none") is None
            for mode in ("bearer", "sso"):
                cred = _make_settings(mode, GREENWAVE_URL=loopback)
                message = greenwave_scheme_error(cred, mode)
                assert message is not None, (mode, loopback)
                assert "GREENWAVE_URL" in message


class TestGreenwaveHelpers:
    """Pure helper functions in greenwave_exporter and utils."""

    @pytest.mark.parametrize(
        ("raw_url", "expected"),
        [
            ("https://waiverdb.example.com", "https://waiverdb.example.com/api/v1.0"),
            ("https://waiverdb.example.com/", "https://waiverdb.example.com/api/v1.0"),
            (
                "https://waiverdb.example.com/api/v1.0",
                "https://waiverdb.example.com/api/v1.0",
            ),
            (
                "https://waiverdb.example.com/api/v1.0/",
                "https://waiverdb.example.com/api/v1.0",
            ),
            (
                "https://waiverdb.example.com/waiverdb",
                "https://waiverdb.example.com/waiverdb/api/v1.0",
            ),
        ],
    )
    def test_normalize_waiverdb_api_base(self, raw_url: str, expected: str):
        assert normalize_waiverdb_api_base(raw_url) == expected

    def test_normalize_identifier_strips_invisible_and_whitespace(self):
        from rootcoz.utils import normalize_identifier, strip_gating_text

        assert normalize_identifier("  pkg-1.0  ") == "pkg-1.0"
        assert normalize_identifier("\u200bpkg-1.0\u00ad") == "pkg-1.0"
        assert normalize_identifier("\u200b\u200b") is None
        assert normalize_identifier("   ") is None
        assert normalize_identifier("") is None
        assert normalize_identifier(None) is None

        # ANSI CSI and OSC sequences are stripped whole before bare Cc stripping
        assert strip_gating_text("\x1b[31mred\x1b[0m") == "red"
        assert strip_gating_text("\x1b]0;title\x07value") == "value"
        assert normalize_identifier(" \x1b[31mred\x1b[0m ") == "red"
        assert normalize_identifier("\x1b]0;title\x07pkg-1.0") == "pkg-1.0"
        assert normalize_identifier("\x1b[31m\x1b[0m\x1b]0;title\x07") is None

    def test_ansi_csi_osc_stripped_without_residue_in_scope_identity_and_comment(self):
        """ANSI CSI/OSC sequences leave no printable [31m or ]0;title residue in scope or comment."""
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="\x1b[31mred\x1b[0m-job",
            build_number="\x1b]0;title\x0742",
            report_url="",
            pushed_by="\x1b[31malice\x1b[0m\x1b]0;title\x07",
        )
        job_name, build_number = _resolve_scope_identity(ctx)
        assert job_name == "red-job"
        assert build_number == "42"

        child_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="parent-job",
            child_job_name="\x1b]0;title\x07\x1b[31mchild-red\x1b[0m",
            child_build_number=7,
            report_url="",
        )
        assert _resolve_scope_identity(child_ctx) == ("child-red", "7")

        comment = _compose_waiver_comment(
            ctx,
            reviewers=["\x1b[31mrev1\x1b[0m", "\x1b]0;title\x07rev2"],
            classifications=["\x1b[31mINFRASTRUCTURE\x1b[0m"],
            extra_comment="note \x1b[31mred\x1b[0m \x1b]0;title\x07ok",
        )
        assert comment == (
            "Pushed by: alice. Reviewed by: rev1, rev2.\n"
            "Reviewed in RootCoz (red-job #42).\n"
            "Classification: INFRASTRUCTURE.\n"
            "note red ok"
        )
        for residue in ("[31m", "[0m", "]0;title", "\x1b"):
            assert residue not in job_name
            assert residue not in build_number
            assert residue not in comment

    @pytest.mark.parametrize(
        ("report_url", "job_name", "build_number", "extra_comment", "expected"),
        [
            pytest.param(
                "https://rootcoz.example.com/results/job-123",
                "my-job",
                "42",
                "",
                (
                    "Pushed by: alice. Reviewed by: bob.\n"
                    "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
                    "Classification: PRODUCT BUG."
                ),
                id="base-3-line-with-report-url-no-trailing-newline",
            ),
            pytest.param(
                "",
                "nightly-job",
                "77",
                "   \n\u200b\t ",
                (
                    "Pushed by: alice. Reviewed by: bob.\n"
                    "Reviewed in RootCoz (nightly-job #77).\n"
                    "Classification: PRODUCT BUG."
                ),
                id="base-3-line-job-and-build-blank-extra",
            ),
            pytest.param(
                "",
                "nightly-job",
                "",
                "",
                (
                    "Pushed by: alice. Reviewed by: bob.\n"
                    "Reviewed in RootCoz (nightly-job).\n"
                    "Classification: PRODUCT BUG."
                ),
                id="base-3-line-job-only",
            ),
            pytest.param(
                "",
                "",
                "",
                "",
                (
                    "Pushed by: alice. Reviewed by: bob.\n"
                    "Reviewed in RootCoz.\n"
                    "Classification: PRODUCT BUG."
                ),
                id="base-3-line-bare-fallback",
            ),
            pytest.param(
                "https://rootcoz.example.com/results/job-123",
                "my-job",
                "42",
                "  First\tline\r\nSecond line\n\n\nThird paragraph  \n",
                (
                    "Pushed by: alice. Reviewed by: bob.\n"
                    "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
                    "Classification: PRODUCT BUG.\n"
                    "First line\n"
                    "Second line\n\n"
                    "Third paragraph"
                ),
                id="multiline-extra-with-paragraph-break",
            ),
        ],
    )
    def test_compose_waiver_comment_3_line_base_and_multiline_extra(
        self,
        report_url: str,
        job_name: str,
        build_number: str,
        extra_comment: str,
        expected: str,
    ):
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            job_name=job_name,
            build_number=build_number,
            report_url=report_url,
            pushed_by="alice",
        )
        comment = _compose_waiver_comment(
            ctx,
            reviewers=["bob"],
            classifications=["PRODUCT BUG"],
            extra_comment=extra_comment,
        )
        assert comment == expected
        assert not comment.endswith("\n")

    def test_sanitize_gating_free_text_preserves_multiline_and_urls(self):
        from rootcoz.utils import sanitize_gating_free_text

        pr_url = "https://github.com/RedHatQE/openshift-virtualization-tests/pull/7084"
        jira_url = "https://redhat.atlassian.net/browse/CNV-99405"
        raw = (
            "Wait for cluster to converge\n"
            "    its status on tier-2\r\n\n\n"
            f'\tpipelines: "network-gating" fix ({pr_url})\n'
            f"  tracked in: {jira_url}\n"
        )
        sanitized = sanitize_gating_free_text(raw)
        assert sanitized == (
            "Wait for cluster to converge\n"
            "its status on tier-2\n\n"
            f'pipelines: "network-gating" fix ({pr_url})\n'
            f"tracked in: {jira_url}"
        )
        assert "convergeits" not in sanitized
        assert "tier-2pipelines" not in sanitized
        assert pr_url in sanitized
        assert jira_url in sanitized

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("alert \x1b[31mred\x1b[0m \x1b]0;title\x07text", "alert red text"),
            ("ok\u200b\u00ad\u202e\ufeff\x00\x7f value", "ok value"),
            ("line1\u2028line2\u2029line3", "line1 line2 line3"),
            ("first\n\x1b]0;cross\nline\x07second", "first\nsecond"),
            ("", None),
            (None, None),
            ("   \n\t\r\n  ", None),
            ("\u200b\u00ad\u202e\ufeff", None),
            ("\x1b[31m\x1b[0m \u200b\n\t", None),
        ],
    )
    def test_sanitize_gating_free_text_strips_invisible_bidi_and_ansi(
        self, raw: str | None, expected: str | None
    ):
        from rootcoz.utils import sanitize_gating_free_text

        assert sanitize_gating_free_text(raw) == expected

    def test_sanitize_error_preserves_long_messages(self):
        assert _sanitize_error(RuntimeError("x" * 500)) == "x" * 500

    def test_sanitize_error_redacts_url_userinfo(self):
        message = "https://user:pass@wdb.example.com/api"  # pragma: allowlist secret
        result = _sanitize_error(RuntimeError(message))
        assert "user:pass" not in result
        assert "https://wdb.example.com/api" in result

    def test_sanitize_error_strips_control_chars(self):
        assert _sanitize_error(RuntimeError("bo\x00om")) == "boom"

    def test_sanitize_error_falls_back_to_class_name(self):
        assert _sanitize_error(RuntimeError()) == "RuntimeError"

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"id": 42}, 42),
            ({"id": True}, None),
            ({"id": 0}, None),
            ({"id": -3}, None),
            ({"id": "42"}, None),
            ({}, None),
        ],
    )
    def test_positive_integer_response_id(self, body: dict, expected: int | None):
        resp = httpx.Response(201, json=body)
        assert _positive_integer_response_id(resp) == expected

    def test_positive_integer_response_id_handles_bad_and_non_dict_json(self):
        assert (
            _positive_integer_response_id(httpx.Response(201, text="not json")) is None
        )
        assert _positive_integer_response_id(httpx.Response(201, json=[1, 2])) is None


class TestGreenwaveExporterConstructor:
    """GreenwaveExporter prerequisite validation."""

    def test_constructs_with_waiverdb_config(self):
        exporter = GreenwaveExporter(_make_settings())
        assert exporter.name == "greenwave"
        assert exporter.display_name == "Greenwave"
        assert exporter.is_enabled is True
        assert exporter.requires_subject_identifier is True
        assert exporter.needs_effective_classifications is True
        assert exporter._waiver_api_base == WAIVERDB_URL

    def test_normalizes_bare_host_url(self):
        exporter = GreenwaveExporter(_make_settings(GREENWAVE_URL=WAIVERDB_BASE))
        assert exporter._waiver_api_base == WAIVERDB_URL

    def test_missing_url_raises(self):
        with (
            patch.dict(os.environ, _build_env(), clear=True),
            pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"),
        ):
            GreenwaveExporter(Settings(_env_file=None, greenwave_auth_mode="bearer"))

    def test_non_bearer_mode_constructs_without_api_token(self):
        settings = _make_settings(
            "basic",
            GREENWAVE_API_TOKEN="",
            GREENWAVE_BASIC_USER="greenwave-user",
            GREENWAVE_BASIC_PASSWORD="greenwave-pass",  # pragma: allowlist secret
        )
        exporter = GreenwaveExporter(settings)
        assert exporter._auth.mode == "basic"

    @pytest.mark.parametrize(
        ("mode", "mode_env"),
        [
            ("bearer", {}),
            (
                "oidc",
                {
                    "GREENWAVE_OIDC_TOKEN_URL": "https://sso.example.com/token",
                    "GREENWAVE_OIDC_CLIENT_ID": "client-id",
                    "GREENWAVE_OIDC_CLIENT_SECRET": "client-secret",  # pragma: allowlist secret
                },
            ),
            (
                "mtls",
                {
                    "GREENWAVE_CLIENT_CERT": "/etc/ssl/client.crt",
                    "GREENWAVE_CLIENT_KEY": "/etc/ssl/client.key",
                },
            ),
            (
                "basic",
                {
                    "GREENWAVE_BASIC_USER": "greenwave-user",
                    "GREENWAVE_BASIC_PASSWORD": "greenwave-pass",  # pragma: allowlist secret
                },
            ),
        ],
    )
    def test_http_waiverdb_url_refused_in_credential_modes(
        self, mode: str, mode_env: dict[str, str]
    ):
        settings = _make_settings(
            mode,
            GREENWAVE_URL="http://waiverdb.example.com",
            **mode_env,
        )
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
            GreenwaveExporter(settings)

    def test_http_waiverdb_url_allowed_in_none_mode(self):
        for loopback in ("http://127.0.0.1:8899", "http://localhost:8080"):
            settings = _make_settings("none", GREENWAVE_URL=loopback)
            exporter = GreenwaveExporter(settings)
            assert exporter._auth.mode == "none"

            bearer = _make_settings("bearer", GREENWAVE_URL=loopback)
            with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
                GreenwaveExporter(bearer)

        remote = _make_settings("none", GREENWAVE_URL="http://waiverdb.example.com")
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
            GreenwaveExporter(remote)


class TestGreenwaveExporterPush:
    """WaiverDB-only push flow, eligibility gates, payload format, and errors."""

    @staticmethod
    def _make_exporter(mode: str = "bearer", **env_overrides: str) -> GreenwaveExporter:
        return GreenwaveExporter(_make_settings(mode, **env_overrides))

    @pytest.mark.parametrize(
        "missing_field",
        ["subject_identifier", "testcase", "product_version"],
    )
    @pytest.mark.parametrize("bad_value", ["", "   \t\n ", "\u200b\u00ad"])
    def test_push_rejects_explicit_blank_on_each_of_three_required_fields(
        self, missing_field: str, bad_value: str
    ):
        """Explicit blank/invisible value for required gating fields -> 422 without falling back."""
        exporter = self._make_exporter(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="tpl-subject",
            GREENWAVE_DEFAULT_TESTCASE="tpl-testcase",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="tpl-pv",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="tpl-comment",
        )
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            reviewed_by={"test_a": "alice"},
            job_metadata={"version": "4.23"},
            **{missing_field: bad_value},
        )
        with (
            _mock_waiver_http() as calls,
            pytest.raises(ExporterPrerequisiteError, match=missing_field),
        ):
            _run_push(exporter, ctx)
        assert calls == []

    @pytest.mark.parametrize("blank_comment", ["", "   \t\n ", "\u200b\u00ad"])
    def test_push_explicit_blank_waiver_comment_succeeds_and_suppresses_template(
        self, blank_comment: str
    ):
        """Explicit blank/whitespace/invisible waiver_comment succeeds and suppresses server template."""
        exporter = self._make_exporter(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Template note for {job_name}",
        )
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            reviewed_by={"test_a": "alice"},
            pushed_by="bob",
            waiver_comment=blank_comment,
            tracked_in_links={
                "test_a": [
                    {"tracked_in_url": "https://issues.redhat.com/browse/CNV-99"}
                ]
            },
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, ctx)
        assert result.success is True
        assert len(calls) == 1
        assert calls[0][1]["comment"] == (
            "Pushed by: bob. Reviewed by: alice.\n"
            "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
            "Classification: PRODUCT BUG."
        )
        assert not calls[0][1]["comment"].endswith("\n")
        assert "Template note" not in calls[0][1]["comment"]
        assert "CNV-99" not in calls[0][1]["comment"]

    def test_push_omitted_waiver_comment_uses_template_or_base_only(self):
        """Omitted waiver_comment uses GREENWAVE_DEFAULT_WAIVER_COMMENT if set, else base only."""
        # Without template (even with tracked-in links present): base comment only.
        exporter_no_tpl = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            job_name="cnv-gating",
            reviewed_by={"test_a": "alice"},
            pushed_by="bob",
            waiver_comment=None,
            tracked_in_links={
                "test_a": [{"tracked_in_url": "https://issues.redhat.com/browse/CNV-1"}]
            },
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter_no_tpl, ctx)
        assert result.success is True
        assert calls[0][1]["comment"] == (
            "Pushed by: bob. Reviewed by: alice.\n"
            "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
            "Classification: PRODUCT BUG."
        )
        assert not calls[0][1]["comment"].endswith("\n")
        assert "Tracked in" not in calls[0][1]["comment"]

        # With template: rendered template appended on a new line below base comment.
        exporter_with_tpl = self._make_exporter(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Auto note for {job_name}\n\nVerified safe",
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter_with_tpl, ctx)
        assert result.success is True
        assert calls[0][1]["comment"] == (
            "Pushed by: bob. Reviewed by: alice.\n"
            "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
            "Classification: PRODUCT BUG.\n"
            "Auto note for cnv-gating\n\n"
            "Verified safe"
        )

    def test_push_missing_all_three_required_fields_names_every_one(self):
        """One 422 names all 3 required unresolved/blank gating fields (never waiver_comment)."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            job_name="",
            build_number="",
            report_url="",
            subject_identifier=None,
            testcase="   ",
            product_version=None,
            waiver_comment="\u200b",
            reviewed_by={"test_a": "alice"},
        )
        with (
            _mock_waiver_http() as calls,
            pytest.raises(ExporterPrerequisiteError) as excinfo,
        ):
            _run_push(exporter, ctx)
        message = str(excinfo.value)
        for field in (
            "subject_identifier",
            "testcase",
            "product_version",
        ):
            assert field in message
        assert "waiver_comment" not in message
        assert calls == []

    def test_push_no_failures_returns_failure_without_http(self):
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, _make_context([]))
        assert result.success is False
        assert result.message == "No failures to waive"
        assert result.details["waived"] == 0
        assert result.details["pushed"] == 0
        assert result.details["errors"] == ["No failures in this scope to waive."]
        assert calls == []

    def test_push_reviews_unavailable_raises_503_prerequisite(self):
        """Reviewer lookup outage raises ReviewersUnavailable before any HTTP call."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={},
            reviews_unavailable=True,
        )
        with (
            _mock_waiver_http() as calls,
            pytest.raises(ReviewersUnavailable, match="reviewer lookup failed"),
        ):
            _run_push(exporter, ctx)
        assert calls == []

    def test_push_exact_waiverdb_payload_and_bare_url_normalization(self):
        """Submits one POST <base>/api/v1.0/waivers/ with exact WaiverDB JSON."""
        exporter = self._make_exporter(GREENWAVE_URL=WAIVERDB_BASE)
        with _mock_waiver_http(status_code=201, response_json={"id": 4242}) as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_net", "PRODUCT BUG", details="non-blocking bug")],
                    subject_identifier=f"\u200b {DEFAULT_SUBJECT} \u00ad",
                    testcase=f" {DEFAULT_TESTCASE}\u200b",
                    product_version=f" {DEFAULT_PRODUCT_VERSION} ",
                    waiver_comment=DEFAULT_COMMENT,
                    reviewed_by={"test_net": "ysegev"},
                    pushed_by="ysegev",
                ),
            )
        assert result.success is True
        assert result.message == "Submitted waiver to Greenwave"
        assert result.details == {
            "pushed": 1,
            "skipped": 0,
            "waived": 1,
            "errors": [],
            "details": {
                "waiver_ids": [4242],
                "subject_identifier": DEFAULT_SUBJECT,
                "product_version": DEFAULT_PRODUCT_VERSION,
                "testcase": DEFAULT_TESTCASE,
                "testcases": [DEFAULT_TESTCASE],
                "waived_testcases": [DEFAULT_TESTCASE],
                "failed_testcases": [],
                "waiver_attempted": True,
            },
        }
        assert len(calls) == 1
        request, payload = calls[0]
        assert request.method == "POST"
        assert str(request.url) == f"{WAIVERDB_URL}/waivers/"
        assert request.headers["Authorization"] == "Bearer wdb-token"
        assert payload == {
            "subject_type": "product-build",
            "subject_identifier": DEFAULT_SUBJECT,
            "testcase": DEFAULT_TESTCASE,
            "waived": True,
            "product_version": DEFAULT_PRODUCT_VERSION,
            "comment": (
                "Pushed by: ysegev. Reviewed by: ysegev.\n"
                "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
                f"Classification: PRODUCT BUG.\n{DEFAULT_COMMENT}"
            ),
        }

    @pytest.mark.parametrize(
        ("actor", "reviewer", "raw_comment", "expected_comment_body"),
        [
            pytest.param(
                "ysegev",
                "ysegev",
                (
                    'Known "tier-2"\n'
                    "  pipelines flake; fix in\n"
                    "  https://github.com/RedHatQE/"
                    "openshift-virtualization-tests/pull/7084"
                ),
                (
                    'Known "tier-2"\n'
                    "pipelines flake; fix in\n"
                    "https://github.com/RedHatQE/"
                    "openshift-virtualization-tests/pull/7084"
                ),
                id="ysegev-pr-url-multiline",
            ),
            pytest.param(
                "jpeimer",
                "jpeimer",
                (
                    "Non-blocking regression tracked in\r\n"
                    "\thttps://redhat.atlassian.net/browse/CNV-99405\n\n\n"
                    "  safe to ship for 4.23\n"
                ),
                (
                    "Non-blocking regression tracked in\n"
                    "https://redhat.atlassian.net/browse/CNV-99405\n\n"
                    "safe to ship for 4.23"
                ),
                id="jpeimer-jira-url-multiline",
            ),
        ],
    )
    def test_push_real_multiline_comments_preserve_urls_and_attribution(
        self,
        actor: str,
        reviewer: str,
        raw_comment: str,
        expected_comment_body: str,
    ):
        """Multi-line CNV waiver comments preserve line/paragraph breaks and URLs."""
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_gating", "PRODUCT BUG")],
                    waiver_comment=raw_comment,
                    reviewed_by={"test_gating": reviewer},
                    pushed_by=actor,
                ),
            )
        assert result.success is True
        assert len(calls) == 1
        comment = calls[0][1]["comment"]
        assert "\r" not in comment
        assert "\t" not in comment
        assert "  " not in comment
        assert "\n\n\n" not in comment
        assert not comment.endswith("\n")
        assert comment == (
            f"Pushed by: {actor}. Reviewed by: {reviewer}.\n"
            "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
            f"Classification: PRODUCT BUG.\n{expected_comment_body}"
        )

    def test_push_multi_failure_aggregates_classifications_and_reviewers(self):
        """Multiple failures produce 1 waiver with deduplicated classifications/reviewers."""
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [
                        _failure("test_a", "INFRASTRUCTURE"),
                        _failure("test_b", "PRODUCT BUG"),
                        _failure("test_c", "INFRASTRUCTURE"),
                    ],
                    waiver_comment="All 3 failures triaged and non-blocking",
                    reviewed_by={
                        "test_a": "alice",
                        "test_b": "bob",
                        "test_c": "alice",
                    },
                    pushed_by="alice",
                ),
            )
        assert result.success is True
        assert result.details["waived"] == 1
        assert len(calls) == 1
        assert calls[0][1]["comment"] == (
            "Pushed by: alice. Reviewed by: alice, bob.\n"
            "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
            "Classification: INFRASTRUCTURE, PRODUCT BUG.\n"
            "All 3 failures triaged and non-blocking"
        )

    def test_push_unclassified_fallback_and_empty_actor_fallback(self):
        """Empty classification -> UNCLASSIFIED; empty pushed_by -> rootcoz."""
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "")],
                    waiver_comment="Approved by release lead",
                    reviewed_by={"test_a": "alice"},
                    pushed_by="   ",
                ),
            )
        assert result.success is True
        assert calls[0][1]["comment"] == (
            "Pushed by: rootcoz. Reviewed by: alice.\n"
            "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
            "Classification: UNCLASSIFIED.\nApproved by release lead"
        )

    @pytest.mark.parametrize(
        (
            "report_url",
            "job_name",
            "build_number",
            "child_job_name",
            "child_build_number",
            "extra_comment",
            "expected_source_ref",
        ),
        [
            pytest.param(
                "",
                "nightly-job",
                "77",
                None,
                None,
                None,
                "Reviewed in RootCoz (nightly-job #77)",
                id="no-base-url-job-and-build",
            ),
            pytest.param(
                "",
                "nightly-job",
                "",
                None,
                None,
                None,
                "Reviewed in RootCoz (nightly-job)",
                id="no-base-url-job-only",
            ),
            pytest.param(
                "",
                "nightly-job",
                "0",
                None,
                None,
                None,
                "Reviewed in RootCoz (nightly-job)",
                id="no-base-url-build-zero-omitted",
            ),
            pytest.param(
                "",
                "",
                "",
                None,
                None,
                None,
                "Reviewed in RootCoz",
                id="no-base-url-no-job-name",
            ),
            pytest.param(
                "https://rootcoz.example.com/results/job-123#child-storage-55",
                "parent-pipeline",
                "10",
                "child-storage",
                55,
                "Safe to waive",
                "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123#child-storage-55",
                id="child-scope-with-anchor-and-extra-note",
            ),
            pytest.param(
                "",
                "parent-pipeline",
                "10",
                "child-storage",
                55,
                None,
                "Reviewed in RootCoz (child-storage #55)",
                id="child-scope-no-base-url-with-build",
            ),
            pytest.param(
                "",
                "parent-pipeline",
                "10",
                "child-storage",
                None,
                None,
                "Reviewed in RootCoz (child-storage)",
                id="child-scope-no-base-url-without-child-build",
            ),
        ],
    )
    def test_push_comment_source_ref_variants_and_child_scope(
        self,
        report_url: str,
        job_name: str,
        build_number: str,
        child_job_name: str | None,
        child_build_number: int | None,
        extra_comment: str | None,
        expected_source_ref: str,
    ):
        """WaiverDB comment formats source_ref for missing PUBLIC_BASE_URL and child scopes."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name=job_name,
            build_number=build_number,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
            report_url=report_url,
            waiver_comment=extra_comment,
            reviewed_by={"test_a": "bob"},
            pushed_by="alice",
            tracked_in_links={
                "test_a": [
                    {"tracked_in_url": "https://issues.redhat.com/browse/CNV-99"}
                ]
            },
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, ctx)
        assert result.success is True
        expected = (
            f"Pushed by: alice. Reviewed by: bob.\n{expected_source_ref}.\n"
            "Classification: INFRASTRUCTURE."
        )
        if extra_comment:
            expected = f"{expected}\n{extra_comment}"
        assert calls[0][1]["comment"] == expected
        assert not calls[0][1]["comment"].endswith("\n")
        assert "Tracked in" not in calls[0][1]["comment"]
        assert "CNV-99" not in calls[0][1]["comment"]

    def test_push_custom_subject_type_honored(self):
        exporter = self._make_exporter(GREENWAVE_SUBJECT_TYPE="koji_build")
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "alice"},
                ),
            )
        assert result.success is True
        assert calls[0][1]["subject_type"] == "koji_build"

    @pytest.mark.parametrize("blank", ["", "   ", "\u200b", " \u200b\t "])
    def test_push_blank_subject_type_fails_closed_with_prerequisite_error(
        self, blank: str
    ):
        """Blank/whitespace/invisible subject_type fails closed before touching WaiverDB."""
        base_settings = _make_settings(
            GREENWAVE_SUBJECT_TYPE=blank if blank in ("", "   ") else ""
        )
        assert base_settings.greenwave_subject_type == ""
        # Also verify require_subject_type and validate_push_fields fail closed,
        # while GreenwaveExporter normalizes blank values to "" at construction
        # and push() fails closed on unvalidated Settings copies carrying
        # blank/invisible values.
        raw_settings = base_settings.model_copy(
            update={"greenwave_subject_type": blank}
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
        )
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_SUBJECT_TYPE"):
            GreenwaveExporter.require_subject_type(blank)
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_SUBJECT_TYPE"):
            GreenwaveExporter.validate_push_fields(ctx, settings=raw_settings)

        exporter = GreenwaveExporter(raw_settings)
        with (
            _mock_waiver_http() as calls,
            pytest.raises(
                ExporterPrerequisiteError,
                match="GREENWAVE_SUBJECT_TYPE",
            ),
        ):
            _run_push(exporter, ctx)
        assert calls == []

    @pytest.mark.parametrize(
        ("field_name", "value", "expected_snippet"),
        [
            (
                "subject_identifier",
                "pkg-{tag}",
                "Greenwave subject_identifier contains unresolved placeholder {tag}.",
            ),
            (
                "product_version",
                "pkg-v{ver}",
                "Greenwave product_version contains unresolved placeholder {ver}.",
            ),
            (
                "testcase",
                "ci.{team}.gate",
                "Greenwave testcase contains unresolved placeholder {team}.",
            ),
            (
                "subject_identifier",
                "hco-{tag}-v{ver}-{tag}",
                "Greenwave subject_identifier contains unresolved placeholders {tag}, {ver}.",
            ),
            (
                "subject_identifier",
                "pkg-{TAG}",
                "Greenwave subject_identifier contains unresolved placeholder {TAG}.",
            ),
            (
                "product_version",
                "pkg-v{VER}",
                "Greenwave product_version contains unresolved placeholder {VER}.",
            ),
            (
                "subject_identifier",
                "hco-{TAG}-v{VER}-{TAG}-{tag}",
                "Greenwave subject_identifier contains unresolved placeholders {TAG}, {VER}, {tag}.",
            ),
        ],
    )
    def test_push_unresolved_placeholder_fails_closed_with_prerequisite_error(
        self, field_name: str, value: str, expected_snippet: str
    ):
        """Literal {placeholder} tokens fail closed before any WaiverDB call."""
        settings = _make_settings()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            **{field_name: value},
        )
        with pytest.raises(ExporterPrerequisiteError) as exc_info:
            GreenwaveExporter.validate_push_fields(ctx, settings=settings)
        assert expected_snippet in str(exc_info.value)

        exporter = GreenwaveExporter(settings)
        with (
            _mock_waiver_http() as calls,
            pytest.raises(ExporterPrerequisiteError) as push_exc,
        ):
            _run_push(exporter, ctx)
        assert expected_snippet in str(push_exc.value)
        assert calls == []

    def test_find_literal_placeholders_deduplicates_in_order(self):
        """find_literal_placeholders returns deduplicated {Name}/{name} tokens in appearance order."""
        assert find_literal_placeholders("pkg-{TAG}-v{ver}-{TAG}-{VER}-{0}") == [
            "{TAG}",
            "{ver}",
            "{VER}",
        ]
        assert find_literal_placeholders("concrete-build-1.2.3") == []

    def test_push_legitimate_values_without_placeholders_pass_validation(self):
        """Concrete gating identifiers without {name} tokens pass validation and push."""
        settings = _make_settings()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            subject_identifier="hco-bundle-registry-container-v4.19.48.rhel9-3",
            product_version="cnv-4.19",
            testcase="cnv-qe.product-build.tier-2.gating",
        )
        assert GreenwaveExporter.validate_push_fields(ctx, settings=settings) == (
            "hco-bundle-registry-container-v4.19.48.rhel9-3",
            ["cnv-qe.product-build.tier-2.gating"],
            "cnv-4.19",
            DEFAULT_COMMENT,
        )
        exporter = GreenwaveExporter(settings)
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, ctx)
        assert result.success is True
        assert len(calls) == 1
        assert (
            calls[0][1]["subject_identifier"]
            == "hco-bundle-registry-container-v4.19.48.rhel9-3"
        )

    @pytest.mark.parametrize(
        "classification",
        ["PRODUCT BUG", "CODE ISSUE", "INFRASTRUCTURE", "CUSTOM CLASS"],
    )
    def test_push_allows_any_human_reviewed_classification(self, classification: str):
        """Human-reviewed failures of ANY classification (including PRODUCT BUG) are waivable."""
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", classification)],
                    reviewed_by={"test_a": "jpeimer"},
                ),
            )
        assert result.success is True
        assert result.details["waived"] == 1
        assert len(calls) == 1
        assert f"Classification: {classification}." in calls[0][1]["comment"]

    def test_push_allows_mixed_human_reviewed_classifications_including_product_bug(
        self,
    ):
        """Mixed human-reviewed failures (including PRODUCT BUG) submit one waiver."""
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [
                        _failure("test_a", "INFRASTRUCTURE"),
                        _failure("test_b", "PRODUCT BUG"),
                        _failure("test_c", "CODE ISSUE"),
                    ],
                    reviewed_by={"test_a": "alice", "test_b": "bob", "test_c": "alice"},
                ),
            )
        assert result.success is True
        assert result.details["waived"] == 1
        assert len(calls) == 1
        assert (
            "Classification: INFRASTRUCTURE, PRODUCT BUG, CODE ISSUE."
            in calls[0][1]["comment"]
        )

    @pytest.mark.parametrize(
        ("failures", "reviewed_by", "expected_fragment"),
        [
            pytest.param(
                [_failure("test_a", "INFRASTRUCTURE")],
                {},
                "1 unreviewed failure(s)",
                id="single-unreviewed",
            ),
            pytest.param(
                [
                    _failure("test_a", "INFRASTRUCTURE"),
                    _failure("test_b", "INFRASTRUCTURE"),
                ],
                {"test_a": "alice"},
                "1 unreviewed failure(s)",
                id="mixed-unreviewed",
            ),
            pytest.param(
                [_failure("test_a", "INFRASTRUCTURE")],
                {"test_a": AI_SYSTEM_USERNAME},
                f"1 {AI_SYSTEM_USERNAME}-reviewed failure(s)",
                id="single-ai-reviewed",
            ),
            pytest.param(
                [
                    _failure("test_a", "INFRASTRUCTURE"),
                    _failure("test_b", "INFRASTRUCTURE"),
                ],
                {"test_a": "alice", "test_b": AI_SYSTEM_USERNAME},
                f"1 {AI_SYSTEM_USERNAME}-reviewed failure(s)",
                id="mixed-ai-reviewed",
            ),
            pytest.param(
                ["not-a-dict"],
                {},
                "1 malformed/uncoercible failure(s)",
                id="non-dict-entry",
            ),
            pytest.param(
                [{"error": "missing test_name"}],
                {},
                "1 malformed/uncoercible failure(s)",
                id="invalid-schema-entry",
            ),
            pytest.param(
                [_failure("test_a", "INFRASTRUCTURE"), "not-a-dict"],
                {"test_a": "alice"},
                "1 malformed/uncoercible failure(s)",
                id="mixed-malformed-entry",
            ),
        ],
    )
    def test_push_blocks_ineligible_failures_whole_push(
        self,
        failures: list[Any],
        reviewed_by: dict[str, str],
        expected_fragment: str,
    ):
        """Any unreviewed, AI-reviewed, or malformed failure blocks the waiver."""
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(failures, reviewed_by=reviewed_by),
            )
        assert result.success is False
        assert result.message == "Greenwave waiver blocked"
        assert result.details["waived"] == 0
        assert result.details["skipped"] == len(failures)
        assert result.details["errors"] == [expected_fragment]
        assert calls == []

    def test_push_uses_selected_non_bearer_auth_mode(self):
        """Basic auth mode sends Basic header on the WaiverDB POST."""
        exporter = self._make_exporter(
            "basic",
            GREENWAVE_API_TOKEN="",
            GREENWAVE_BASIC_USER="svc-rootcoz",
            GREENWAVE_BASIC_PASSWORD="not-a-real-password",  # pragma: allowlist secret
        )
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "alice"},
                ),
            )
        assert result.success is True
        expected = base64.b64encode(b"svc-rootcoz:not-a-real-password").decode()
        assert calls[0][0].headers["Authorization"] == f"Basic {expected}"

    def test_push_handles_200_and_missing_id(self):
        """HTTP 200 with a positive id succeeds; missing/invalid id fails closed."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
        )
        with _mock_waiver_http(status_code=200, response_json={"id": 99}):
            ok = _run_push(exporter, ctx)
        assert ok.success is True
        assert ok.message == "Submitted waiver to Greenwave"
        assert ok.details["waived"] == 1
        assert ok.details["details"]["waiver_ids"] == [99]

        bad_responses = [
            httpx.Response(200, json={}),
            httpx.Response(201, json={}),
            httpx.Response(200, json={"id": 0}),
            httpx.Response(201, json={"id": 0}),
            httpx.Response(200, json={"id": "bad"}),
            httpx.Response(201, json={"id": "bad"}),
            httpx.Response(
                200,
                text="<html>Login</html>",
                headers={"content-type": "text/html"},
            ),
            httpx.Response(
                201,
                text="<html>Login</html>",
                headers={"content-type": "text/html"},
            ),
        ]
        for bad_response in bad_responses:
            with _mock_waiver_http(handler=lambda _req, r=bad_response: r):
                result = _run_push(exporter, ctx)
            assert result.success is False
            assert result.details["waived"] == 0
            assert result.details["details"]["waiver_ids"] == []
            assert result.details["details"]["waiver_attempted"] is True
            assert result.details["errors"]
            assert any("id" in e.lower() for e in result.details["errors"])

    @pytest.mark.parametrize(
        ("status_code", "error", "fragment"),
        [
            (403, None, "403"),
            (422, None, "422"),
            (500, None, "500"),
            (204, None, "unexpected HTTP 204"),
            (
                201,
                httpx.ConnectError(
                    "failed connecting to https://user:secret@waiverdb.example.com"  # pragma: allowlist secret
                ),
                "https://waiverdb.example.com",
            ),
        ],
    )
    def test_push_waiverdb_errors_return_structured_failure(
        self, status_code: int, error: Exception | None, fragment: str
    ):
        """HTTP/transport errors fail once with sanitized error and waiver_attempted."""
        exporter = self._make_exporter()
        with _mock_waiver_http(status_code=status_code, error=error) as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "alice"},
                ),
            )
        assert len(calls) == 1
        assert result.success is False
        assert result.message == "Failed to submit waiver to Greenwave"
        assert result.details["waived"] == 0
        assert result.details["details"]["waiver_attempted"] is True
        assert result.details["details"]["product_version"] == DEFAULT_PRODUCT_VERSION
        assert result.details["details"]["testcase"] == DEFAULT_TESTCASE
        assert any(fragment in e for e in result.details["errors"])
        assert "user:secret" not in json.dumps(result.details)

    @pytest.mark.parametrize("error_cls", [FileNotFoundError, OSError])
    def test_push_unreadable_mtls_file_fails_closed_and_scrubs_the_path(
        self, tmp_path, error_cls
    ):
        """Missing mTLS cert/key/CA bundle returns failure with scrubbed paths."""
        cert = str(tmp_path / "client.crt")
        key = str(tmp_path / "client.key")
        ca_bundle = str(tmp_path / "ca.pem")
        exporter = self._make_exporter(
            "mtls",
            GREENWAVE_CLIENT_CERT=cert,
            GREENWAVE_CLIENT_KEY=key,
            GREENWAVE_CA_BUNDLE=ca_bundle,
        )
        with patch(
            "rootcoz.exporters.greenwave_auth._build_greenwave_ssl_context",
            side_effect=error_cls(2, "No such file or directory", cert),
        ):
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test-1", "PRODUCT BUG")],
                    reviewed_by={"test-1": "alice"},
                ),
            )
        assert result.success is False
        assert result.details["errors"]
        rendered = result.message + json.dumps(result.details)
        assert cert not in rendered
        assert key not in rendered
        assert ca_bundle not in rendered
        assert "<client-cert>" in rendered

    def test_push_teardown_aclose_oserror_preserves_waiver_success(
        self, caplog: pytest.LogCaptureFixture
    ):
        """Teardown OSError in aclose() scrubs paths and preserves a 201 waiver."""
        exporter = self._make_exporter(
            GREENWAVE_CLIENT_KEY="/secret/path/key.pem",
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
        )
        transport_cls, close_calls = _failing_close_transport(
            OSError("/secret/path/key.pem broken pipe on close")
        )

        with (
            capture_main_logs(
                caplog,
                logging.WARNING,
                logger="rootcoz.exporters.greenwave_exporter",
            ),
            _mock_waiver_http(
                response_json={"id": 777},
                transport_cls=transport_cls,
            ) as calls,
        ):
            result = _run_push(exporter, ctx)

        assert len(calls) == 1
        assert calls[0][0].method == "POST"
        assert calls[0][0].url.path == "/api/v1.0/waivers/"
        assert len(close_calls) >= 1
        assert result.success is True
        assert result.details["waived"] == 1
        assert result.details["details"]["waiver_ids"] == [777]
        assert result.details["errors"] == []
        warnings = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]
        assert any("<client-key>" in msg for msg in warnings)
        assert "/secret/path/key.pem" not in caplog.text

    def test_push_teardown_aclose_oserror_preserves_post_failure(self):
        """Teardown OSError in aclose() must not mask an original POST failure."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
        )
        transport_cls, close_calls = _failing_close_transport(
            OSError("broken pipe on close")
        )

        with _mock_waiver_http(
            status_code=500,
            transport_cls=transport_cls,
        ) as calls:
            result = _run_push(exporter, ctx)

        assert len(calls) == 1
        assert len(close_calls) >= 1
        assert result.success is False
        assert result.details["waived"] == 0
        assert any("500" in err for err in result.details["errors"])
        assert all("broken pipe" not in err for err in result.details["errors"])

    def test_push_client_aenter_oserror_fails_closed_and_scrubs_path(self):
        """Client __aenter__ OSError cleans up via aclose and scrubs key path."""
        exporter = self._make_exporter(
            GREENWAVE_CLIENT_KEY="/secret/path/key.pem",
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
        )
        mock_aclose = AsyncMock()
        with (
            patch.object(
                httpx.AsyncClient,
                "__aenter__",
                new=AsyncMock(side_effect=OSError("/secret/path/key.pem failed")),
            ),
            patch.object(httpx.AsyncClient, "aclose", new=mock_aclose),
            _mock_waiver_http() as calls,
        ):
            result = _run_push(exporter, ctx)

        assert calls == []
        mock_aclose.assert_awaited_once()
        assert result.success is False
        assert result.details["waived"] == 0
        assert result.details["errors"]
        rendered = result.message + json.dumps(result.details)
        assert "/secret/path/key.pem" not in rendered
        assert "<client-key>" in rendered


class TestGreenwaveEffectiveClassificationOverrides:
    """Human overrides in ExportContext.effective_classifications win."""

    @staticmethod
    def _make_exporter(**env_overrides: str) -> GreenwaveExporter:
        return GreenwaveExporter(_make_settings(**env_overrides))

    def test_override_to_product_bug_remains_waivable_with_override_in_comment(self):
        """INFRASTRUCTURE overridden to PRODUCT BUG is waivable and records PRODUCT BUG."""
        exporter = self._make_exporter()
        with _mock_waiver_http(response_json={"id": 200}) as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "reviewer"},
                    effective_classifications={("test_a", "", 0): "PRODUCT BUG"},
                ),
            )
        assert result.success is True
        assert result.details["waived"] == 1
        assert result.details["details"]["waiver_ids"] == [200]
        assert len(calls) == 1
        assert "Classification: PRODUCT BUG." in calls[0][1]["comment"]

    def test_override_from_product_bug_records_override_in_comment(self):
        """PRODUCT BUG overridden to INFRASTRUCTURE: waiver filed with override."""
        exporter = self._make_exporter()
        with _mock_waiver_http(response_json={"id": 201}) as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "PRODUCT BUG")],
                    reviewed_by={"test_a": "reviewer"},
                    effective_classifications={("test_a", "", 0): "INFRASTRUCTURE"},
                ),
            )
        assert result.success is True
        assert result.details["waived"] == 1
        assert result.details["details"]["waiver_ids"] == [201]
        assert "Classification: INFRASTRUCTURE." in calls[0][1]["comment"]

    def test_no_override_uses_stored_json(self):
        exporter = self._make_exporter()
        with _mock_waiver_http(response_json={"id": 201}) as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "reviewer"},
                ),
            )
        assert result.success is True
        assert result.details["waived"] == 1
        assert "Classification: INFRASTRUCTURE." in calls[0][1]["comment"]

    def test_child_scope_build_zero_override_applies_to_a_concrete_build(self):
        """Wildcard build-0 child override applies to concrete build 7."""
        exporter = self._make_exporter()
        with _mock_waiver_http(response_json={"id": 202}) as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "reviewer"},
                    effective_classifications={("test_a", "child-a", 0): "PRODUCT BUG"},
                    child_job_name="child-a",
                    child_build_number=7,
                ),
            )
        assert result.success is True
        assert result.details["waived"] == 1
        assert len(calls) == 1
        assert "Classification: PRODUCT BUG." in calls[0][1]["comment"]

    def test_child_scope_override_wins_over_root(self):
        """A child-scoped failure uses the child's override, not the root's."""
        overrides = {
            ("test_a", "", 0): "INFRASTRUCTURE",
            ("test_a", "child-a", 7): "PRODUCT BUG",
        }
        exporter = self._make_exporter()
        with _mock_waiver_http(response_json={"id": 203}) as calls:
            child_result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "reviewer"},
                    effective_classifications=overrides,
                    child_job_name="child-a",
                    child_build_number=7,
                ),
            )
            root_result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "reviewer"},
                    effective_classifications=overrides,
                ),
            )
        assert child_result.success is True
        assert root_result.success is True
        assert len(calls) == 2
        assert "Classification: PRODUCT BUG." in calls[0][1]["comment"]
        assert "Classification: INFRASTRUCTURE." in calls[1][1]["comment"]


class TestBuildExportContextEffectiveClassifications:
    """_build_export_context populates effective_classifications."""

    _RESULT_DATA: ClassVar[dict[str, Any]] = {
        "job_name": "j",
        "jenkins_url": "https://jenkins.example.com/job/j/1/",
        "failures": [{"test_name": "t1"}],
    }

    def _build(
        self,
        *,
        overrides_mock: Any,
        child_job_name: str | None = None,
        child_build_number: int | None = None,
        result_data: dict[str, Any] | None = None,
    ):
        from rootcoz.main import _build_export_context

        with (
            patch(
                "rootcoz.main._extract_base_url",
                return_value="https://rc.example.com",
            ),
            patch(
                "rootcoz.main.get_history_classification",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch(
                "rootcoz.storage.get_tracked_in_for_scope",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "rootcoz.storage.get_reviews_for_job",
                new_callable=AsyncMock,
                return_value={},
            ),
            overrides_mock,
        ):
            return asyncio.run(
                _build_export_context(
                    job_id="job-1",
                    result_data=result_data or self._RESULT_DATA,
                    settings=MagicMock(),
                    child_job_name=child_job_name,
                    child_build_number=child_build_number,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                )
            )

    def test_populates_overrides_from_storage(self):
        overrides = {("t1", "", 0): "PRODUCT BUG"}
        mock = patch(
            "rootcoz.storage.get_all_effective_classifications",
            new_callable=AsyncMock,
            return_value=overrides,
        )
        ctx = self._build(overrides_mock=mock)
        assert ctx.effective_classifications == overrides

    def test_child_scope_passes_job_scoped_table_through(self):
        overrides = {("t1", "child-a", 7): "PRODUCT BUG"}
        mock = patch(
            "rootcoz.storage.get_all_effective_classifications",
            new_callable=AsyncMock,
            return_value=overrides,
        )
        result_data = {
            **self._RESULT_DATA,
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "child-a",
                    "build_number": 7,
                    "failures": [{"test_name": "t1"}],
                }
            ],
        }
        ctx = self._build(
            overrides_mock=mock,
            child_job_name="child-a",
            child_build_number=7,
            result_data=result_data,
        )
        assert ctx.effective_classifications == overrides

    def test_storage_failure_refuses_instead_of_using_stale_json(self):
        from rootcoz.main import EffectiveClassificationsUnavailable

        mock = patch(
            "rootcoz.storage.get_all_effective_classifications",
            new_callable=AsyncMock,
            side_effect=RuntimeError("db down"),
        )
        with pytest.raises(EffectiveClassificationsUnavailable):
            self._build(overrides_mock=mock)


class TestGreenwaveExporterFactory:
    """_create_exporter dispatch and registry checks for greenwave."""

    def test_available_exporters_mirrors_greenwave_enabled(self):
        from rootcoz.main import _available_exporters

        disabled_entries = _available_exporters(_make_settings(GREENWAVE_URL=""))
        gw_disabled = next(e for e in disabled_entries if e.name == "greenwave")
        assert gw_disabled.enabled is False

        enabled_entries = _available_exporters(_make_settings())
        gw_enabled = next(e for e in enabled_entries if e.name == "greenwave")
        assert gw_enabled.enabled is True

    def test_create_greenwave_exporter(self):
        from rootcoz.main import _create_exporter

        exporter = _create_exporter("greenwave", _make_settings())
        assert isinstance(exporter, GreenwaveExporter)

    def test_create_greenwave_disabled_raises(self):
        from rootcoz.main import _create_exporter

        settings = MagicMock()
        settings.greenwave_enabled = False
        with pytest.raises(ValueError, match="disabled"):
            _create_exporter("greenwave", settings)

    def test_create_greenwave_missing_url_raises(self):
        from rootcoz.main import _create_exporter

        settings = MagicMock()
        settings.greenwave_enabled = True
        settings.greenwave_url = None
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
            _create_exporter("greenwave", settings)

    def test_create_greenwave_missing_token_raises(self):
        from rootcoz.main import _create_exporter

        settings = MagicMock()
        settings.greenwave_enabled = True
        settings.greenwave_url = WAIVERDB_URL
        settings.greenwave_auth_mode = "bearer"
        settings.greenwave_api_token = None
        with pytest.raises(ExporterPrerequisiteError, match="greenwave_api_token"):
            _create_exporter("greenwave", settings)

    def test_create_greenwave_http_url_with_credentials_fails_closed(self):
        from rootcoz.main import _create_exporter

        settings = MagicMock()
        settings.greenwave_enabled = True
        settings.greenwave_url = "http://waiverdb.example.com"
        settings.greenwave_auth_mode = "bearer"
        settings.greenwave_api_token = "wdb-token"  # pragma: allowlist secret
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
            _create_exporter("greenwave", settings)

    def test_exporter_classes_registry_contains_greenwave(self):
        from rootcoz.main import _EXPORTER_CLASSES

        assert "greenwave" in _EXPORTER_CLASSES

    def test_sensitive_settings_include_greenwave_secrets_only(self):
        from rootcoz.settings_registry import SENSITIVE_SETTINGS

        assert "greenwave_api_token" in SENSITIVE_SETTINGS
        assert "greenwave_oidc_client_secret" in SENSITIVE_SETTINGS
        assert "greenwave_basic_password" in SENSITIVE_SETTINGS
        assert "greenwave_waiver_token" not in SENSITIVE_SETTINGS


class TestGreenwaveExporterEndpoints:
    """API endpoint tests for the WaiverDB Greenwave push flow."""

    @pytest.fixture
    def temp_db_path(self, tmp_path):
        return tmp_path / "test.db"

    @pytest.fixture
    def _init_db(self, temp_db_path):
        from rootcoz import storage

        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(storage.init_db())
            yield

    @staticmethod
    def _context() -> ExportContext:
        return _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            reviewed_by={"test_a": "reviewer"},
        )

    def test_list_exporters_includes_greenwave(self, _init_db, temp_db_path):
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            response = client.get("/api/exporters")
            assert response.status_code == 200
            data = response.json()
            gw = next(e for e in data if e["name"] == "greenwave")
            assert gw["display_name"] == "Greenwave"
            assert gw["enabled"] is False

    def test_push_greenwave_disabled_returns_400(self, _init_db, temp_db_path):
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch(
                    "rootcoz.main._build_export_context",
                    new_callable=AsyncMock,
                    return_value=self._context(),
                ),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 400
            assert "disabled" in response.json()["detail"]

    def test_push_greenwave_reviewer_outage_returns_503(self, _init_db, temp_db_path):
        from tests.conftest import admin_login, make_app_client

        exporter = MagicMock()
        exporter.__enter__.return_value = exporter
        exporter.push = AsyncMock(
            side_effect=ReviewersUnavailable("reviewer lookup failed")
        )

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch(
                    "rootcoz.main._build_export_context",
                    new_callable=AsyncMock,
                    return_value=self._context(),
                ),
                patch("rootcoz.main._create_exporter", return_value=exporter),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 503
            assert "reviewer lookup failed" in response.json()["detail"]

    def test_push_greenwave_gate_review_storage_failure_returns_503_and_audits(
        self, _init_db, temp_db_path
    ):
        """Review lookup failure in _gate_unreviewed_push returns 503, makes 0 HTTP calls, and audits."""
        from rootcoz.main import app, get_settings
        from tests.conftest import admin_login, make_app_client

        gw_settings = _make_settings()

        for client in make_app_client(temp_db_path):
            admin_login(client)
            app.dependency_overrides[get_settings] = lambda: gw_settings
            try:
                with (
                    patch(
                        "rootcoz.main.record_audit", new_callable=AsyncMock
                    ) as mock_audit,
                    patch(
                        "rootcoz.main.get_result",
                        new_callable=AsyncMock,
                        return_value={
                            "result": {
                                "job_name": "cnv-net",
                                "build_number": 99,
                                "failures": [{"test_name": "test_a"}],
                            }
                        },
                    ),
                    patch(
                        "rootcoz.main.storage.get_reviews_for_job",
                        new_callable=AsyncMock,
                        side_effect=RuntimeError("db locked"),
                    ),
                    _mock_waiver_http() as recorded_calls,
                ):
                    response = client.post(
                        "/results/job-1/push/greenwave",
                        params={"waiver_comment": "secret waiver note"},
                    )
            finally:
                app.dependency_overrides.pop(get_settings, None)

            assert response.status_code == 503
            assert "Review lookup failed" in response.json()["detail"]
            assert recorded_calls == []
            calls = _export_push_audit_calls(mock_audit)
            assert len(calls) == 1
            assert calls[0].kwargs["outcome"] == "failure"
            details = calls[0].kwargs["details"]
            assert details["plugin"] == "greenwave"
            assert details["reason"] == "service_unavailable"
            assert "waiver_comment" not in details
            assert "secret waiver note" not in json.dumps(details)

    def test_push_reportportal_gate_review_storage_failure_returns_503_and_audits(
        self, _init_db, temp_db_path
    ):
        """Review lookup failure in _gate_unreviewed_push on RP push returns 503 and audits."""
        from rootcoz.main import app, get_settings
        from tests.conftest import admin_login, make_app_client

        rp_settings = Settings(
            reportportal_url="https://rp.example.com",
            reportportal_api_token="rp-token",
            reportportal_project="rp-proj",
        )

        for client in make_app_client(temp_db_path):
            admin_login(client)
            app.dependency_overrides[get_settings] = lambda: rp_settings
            try:
                with (
                    patch(
                        "rootcoz.main.record_audit", new_callable=AsyncMock
                    ) as mock_audit,
                    patch(
                        "rootcoz.main.get_result",
                        new_callable=AsyncMock,
                        return_value={
                            "result": {
                                "job_name": "cnv-net",
                                "build_number": 99,
                                "failures": [{"test_name": "test_a"}],
                            }
                        },
                    ),
                    patch(
                        "rootcoz.main.storage.get_reviews_for_job",
                        new_callable=AsyncMock,
                        side_effect=RuntimeError("db locked"),
                    ),
                ):
                    response = client.post("/results/job-1/push-reportportal")
            finally:
                app.dependency_overrides.pop(get_settings, None)

            assert response.status_code == 503
            assert "Review lookup failed" in response.json()["detail"]
            calls = _export_push_audit_calls(mock_audit)
            assert len(calls) == 1
            assert calls[0].kwargs["outcome"] == "failure"
            details = calls[0].kwargs["details"]
            assert details["plugin"] == "reportportal"
            assert details["reason"] == "service_unavailable"

    def test_push_reportportal_allow_unreviewed_bypasses_review_storage_failure(
        self, _init_db, temp_db_path
    ):
        """rp_allow_unreviewed_push=True skips the review DB read in _gate_unreviewed_push."""
        from rootcoz.main import app, get_settings
        from tests.conftest import admin_login, make_app_client

        rp_settings = Settings(
            reportportal_url="https://rp.example.com",
            reportportal_api_token="rp-token",
            reportportal_project="rp-proj",
            rp_allow_unreviewed_push=True,
        )

        for client in make_app_client(temp_db_path):
            admin_login(client)
            app.dependency_overrides[get_settings] = lambda: rp_settings
            try:
                with (
                    patch(
                        "rootcoz.main.get_result",
                        new_callable=AsyncMock,
                        return_value={
                            "result": {
                                "job_name": "cnv-net",
                                "build_number": 99,
                                "failures": [{"test_name": "test_a"}],
                            }
                        },
                    ),
                    patch(
                        "rootcoz.main.storage.get_reviews_for_job",
                        new_callable=AsyncMock,
                        side_effect=RuntimeError("db locked"),
                    ) as mock_reviews,
                    patch(
                        "rootcoz.main._execute_rp_push",
                        new_callable=AsyncMock,
                        return_value={
                            "pushed": 1,
                            "unmatched": [],
                            "errors": [],
                            "launch_id": 42,
                        },
                    ),
                ):
                    response = client.post("/results/job-1/push-reportportal")
                    bad_scope = client.post(
                        "/results/job-1/push-reportportal",
                        params={"child_job_name": "missing-child"},
                    )
            finally:
                app.dependency_overrides.pop(get_settings, None)

            assert response.status_code == 200
            assert response.json()["pushed"] == 1
            assert bad_scope.status_code == 400
            mock_reviews.assert_not_called()

    def test_push_greenwave_prerequisite_returns_422(self, _init_db, temp_db_path):
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch(
                    "rootcoz.main._build_export_context",
                    new_callable=AsyncMock,
                    return_value=self._context(),
                ),
                patch(
                    "rootcoz.main._create_exporter",
                    side_effect=ExporterPrerequisiteError("missing GREENWAVE_URL"),
                ),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 422
            assert "GREENWAVE_URL" in response.json()["detail"]

    def test_push_endpoint_empty_subject_type_returns_422_without_waiverdb_call(
        self, _init_db, temp_db_path
    ):
        """POST /push/greenwave fails closed (422) with zero HTTP calls when subject_type is unset."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings(GREENWAVE_SUBJECT_TYPE="")
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                settings,
                job_name="cnv-net-gating",
                build_number="146",
                job_metadata={"version": "4.23.0"},
            ) as env:
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params={
                        "subject_identifier": DEFAULT_SUBJECT,
                        "product_version": DEFAULT_PRODUCT_VERSION,
                        "testcase": DEFAULT_TESTCASE,
                    },
                )
            assert response.status_code == 422
            assert "GREENWAVE_SUBJECT_TYPE" in response.json()["detail"]
            assert env.recorded_calls == []

    @pytest.mark.parametrize(
        ("field_name", "value", "token"),
        [
            ("subject_identifier", "pkg-{tag}", "{tag}"),
            ("subject_identifier", "pkg-{TAG}", "{TAG}"),
            ("product_version", "pkg-v{ver}", "{ver}"),
            ("product_version", "pkg-v{VER}", "{VER}"),
            ("testcase", "ci.{team}.gate", "{team}"),
        ],
    )
    def test_push_endpoint_unresolved_placeholder_returns_422_without_waiverdb_call(
        self, _init_db, temp_db_path, field_name: str, value: str, token: str
    ):
        """POST /push/greenwave rejects unresolved {placeholder} tokens with HTTP 422 and zero WaiverDB calls."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings()
        params = {
            "subject_identifier": DEFAULT_SUBJECT,
            "product_version": DEFAULT_PRODUCT_VERSION,
            "testcase": DEFAULT_TESTCASE,
            field_name: value,
        }
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                settings,
                job_name="cnv-net-gating",
                build_number="146",
                job_metadata={"version": "4.23.0"},
            ) as env:
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params=params,
                )
            assert response.status_code == 422
            detail = response.json()["detail"]
            assert field_name in detail
            assert token in detail
            assert env.recorded_calls == []

    def test_push_greenwave_plumbs_and_normalizes_query_params(
        self, _init_db, temp_db_path
    ):
        """POST /push/greenwave forwards all 4 waiver params and normalizes blanks."""
        from tests.conftest import admin_login, make_app_client

        pr_url = "https://github.com/RedHatQE/openshift-virtualization-tests/pull/7084"
        mock_exporter = MagicMock()
        mock_exporter.push = AsyncMock(
            return_value=ExporterResult(
                success=True,
                message="Submitted waiver to Greenwave (id=201)",
                details={
                    "pushed": 0,
                    "skipped": 0,
                    "waived": 1,
                    "errors": [],
                    "details": {"waiver_ids": [201]},
                },
            )
        )
        mock_exporter.__enter__ = MagicMock(return_value=mock_exporter)
        mock_exporter.__exit__ = MagicMock(return_value=False)

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch(
                    "rootcoz.main._build_export_context", new_callable=AsyncMock
                ) as mock_ctx,
                patch("rootcoz.main._create_exporter", return_value=mock_exporter),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                mock_ctx.return_value = self._context()

                resp_ok = client.post(
                    "/results/job-1/push/greenwave",
                    params={
                        "subject_identifier": DEFAULT_SUBJECT,
                        "product_version": DEFAULT_PRODUCT_VERSION,
                        "testcase": DEFAULT_TESTCASE,
                        "waiver_comment": f'Known "tier-2"\n  pipelines ({pr_url})',
                    },
                )
                assert resp_ok.status_code == 200
                kwargs = mock_ctx.call_args.kwargs
                assert kwargs["subject_identifier"] == DEFAULT_SUBJECT
                assert kwargs["product_version"] == DEFAULT_PRODUCT_VERSION
                assert kwargs["testcase"] == DEFAULT_TESTCASE
                assert kwargs["waiver_comment"] == (
                    f'Known "tier-2"\npipelines ({pr_url})'
                )

                resp_blank = client.post(
                    "/results/job-1/push/greenwave",
                    params={
                        "subject_identifier": "  ",
                        "product_version": "   ",
                        "testcase": "\t  ",
                        "waiver_comment": "\n  ",
                    },
                )
                assert resp_blank.status_code == 200
                blank_kwargs = mock_ctx.call_args.kwargs
                assert blank_kwargs["subject_identifier"] == ""
                assert blank_kwargs["product_version"] == ""
                assert blank_kwargs["testcase"] == ""
                assert blank_kwargs["waiver_comment"] == ""

                resp_omitted = client.post("/results/job-1/push/greenwave")
                assert resp_omitted.status_code == 200
                omitted_kwargs = mock_ctx.call_args.kwargs
                assert omitted_kwargs["subject_identifier"] is None
                assert omitted_kwargs["product_version"] is None
                assert omitted_kwargs["testcase"] is None
                assert omitted_kwargs["waiver_comment"] is None

    @staticmethod
    @contextmanager
    def _patch_live_greenwave_endpoint(
        settings: Settings,
        *,
        status_code: int = 201,
        response_json: dict[str, Any] | None = None,
        job_name: str = "my-job",
        build_number: str = "42",
        job_metadata: dict[str, Any] | None = None,
        tracked_in_links: dict[str, list[dict[str, Any]]] | None = None,
    ):
        """Patch endpoint dependencies around the real GreenwaveExporter."""
        from rootcoz.main import app, get_settings

        async def _fake_context(**kwargs: Any) -> ExportContext:
            return _make_context(
                kwargs["result_data"]["failures"],
                job_name=job_name,
                build_number=build_number,
                subject_identifier=kwargs.get("subject_identifier"),
                waiver_comment=kwargs.get("waiver_comment"),
                product_version=kwargs.get("product_version"),
                testcase=kwargs.get("testcase"),
                reviewed_by={"test_a": "reviewer"},
                pushed_by=kwargs.get("pushed_by") or "admin",
                job_metadata=job_metadata,
                tracked_in_links=tracked_in_links,
            )

        app.dependency_overrides[get_settings] = lambda: settings
        try:
            with (
                patch(
                    "rootcoz.main.get_result",
                    new_callable=AsyncMock,
                    return_value={
                        "result": {"failures": [_failure("test_a", "PRODUCT BUG")]}
                    },
                ) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ) as mock_unreviewed,
                patch(
                    "rootcoz.main._build_export_context",
                    new_callable=AsyncMock,
                    side_effect=_fake_context,
                ) as mock_ctx,
                _mock_waiver_http(
                    status_code=status_code, response_json=response_json
                ) as recorded_calls,
            ):
                yield SimpleNamespace(
                    mock_get=mock_get,
                    mock_unreviewed=mock_unreviewed,
                    mock_ctx=mock_ctx,
                    recorded_calls=recorded_calls,
                )
        finally:
            app.dependency_overrides.pop(get_settings, None)

    @pytest.mark.parametrize(
        "blank_field",
        ["subject_identifier", "testcase", "product_version"],
    )
    def test_push_endpoint_explicit_blank_field_returns_422_without_http(
        self, _init_db, temp_db_path, blank_field: str
    ):
        """Passing explicit blank '' for any required gating field returns 422 without defaulting."""
        from tests.conftest import admin_login, make_app_client

        params = {
            "subject_identifier": DEFAULT_SUBJECT,
            "product_version": DEFAULT_PRODUCT_VERSION,
            "testcase": DEFAULT_TESTCASE,
            "waiver_comment": DEFAULT_COMMENT,
        }
        params[blank_field] = ""

        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="tpl-subject",
            GREENWAVE_DEFAULT_TESTCASE="tpl-testcase",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="tpl-pv",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="tpl-comment",
        )
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                settings, job_metadata={"version": "4.23"}
            ) as env:
                response = client.post("/results/job-1/push/greenwave", params=params)
            assert response.status_code == 422
            assert blank_field in response.json()["detail"]
            assert env.recorded_calls == []

    @pytest.mark.parametrize(
        "blank_field",
        ["subject_identifier", "testcase", "product_version"],
    )
    @pytest.mark.parametrize("blank_value", ["", "   ", "\u200b"])
    def test_push_endpoint_explicit_blank_through_real_context_returns_422(
        self, _init_db, temp_db_path, blank_field: str, blank_value: str
    ):
        """Real _build_export_context preserves explicit blank/whitespace/invisible -> 422."""
        from rootcoz.main import app, get_settings
        from tests.conftest import admin_login, make_app_client

        params = {
            "subject_identifier": DEFAULT_SUBJECT,
            "product_version": DEFAULT_PRODUCT_VERSION,
            "testcase": DEFAULT_TESTCASE,
            "waiver_comment": DEFAULT_COMMENT,
        }
        params[blank_field] = blank_value

        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="tpl-subject",
            GREENWAVE_DEFAULT_TESTCASE="tpl-testcase",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="tpl-pv",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="tpl-comment",
        )
        for client in make_app_client(temp_db_path):
            admin_login(client)
            app.dependency_overrides[get_settings] = lambda: settings
            try:
                with (
                    patch(
                        "rootcoz.main.get_result",
                        new_callable=AsyncMock,
                        return_value={
                            "result": {
                                "job_name": "cnv-net-gating",
                                "build_number": 42,
                                "failures": [_failure("test_a", "PRODUCT BUG")],
                            }
                        },
                    ),
                    patch(
                        "rootcoz.main._unreviewed_failure_count",
                        new_callable=AsyncMock,
                        return_value=0,
                    ),
                    patch(
                        "rootcoz.main.storage.get_job_metadata",
                        new_callable=AsyncMock,
                        return_value={
                            "team": "cnv-qe",
                            "tier": "tier-2",
                            "version": "4.23.0",
                        },
                    ),
                    _mock_waiver_http() as recorded_calls,
                ):
                    response = client.post(
                        "/results/job-1/push/greenwave", params=params
                    )
            finally:
                app.dependency_overrides.pop(get_settings, None)
            assert response.status_code == 422
            assert blank_field in response.json()["detail"]
            assert recorded_calls == []

    @pytest.mark.parametrize("blank_comment", ["", "   ", "\u200b"])
    def test_push_endpoint_blank_waiver_comment_succeeds_and_suppresses_template(
        self, _init_db, temp_db_path, blank_comment: str
    ):
        """Explicit blank/whitespace/invisible waiver_comment returns 200 and suppresses template."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Server note for {job_name}",
        )
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                settings,
                status_code=201,
                response_json={"id": 401},
                job_name="cnv-net-gating",
                build_number="146",
                job_metadata={"version": "4.23.0"},
            ) as env:
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params={"waiver_comment": blank_comment},
                )
            assert response.status_code == 200
            assert response.json()["waived"] == 1
            assert len(env.recorded_calls) == 1
            _, payload = env.recorded_calls[0]
            assert payload["comment"] == (
                "Pushed by: admin. Reviewed by: reviewer.\n"
                "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
                "Classification: PRODUCT BUG."
            )
            assert not payload["comment"].endswith("\n")
            assert "Server note" not in payload["comment"]

    def test_push_endpoint_omitted_waiver_comment_uses_template_and_generic_fallbacks(
        self, _init_db, temp_db_path
    ):
        """Omitting waiver_comment uses GREENWAVE_DEFAULT_WAIVER_COMMENT; omitted ids use fallbacks."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Server note for {job_name}",
        )
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                settings,
                status_code=201,
                response_json={"id": 402},
                job_name="cnv-net-gating",
                build_number="146",
                job_metadata={"version": "4.23.0"},
            ) as env:
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 200
            assert response.json()["waived"] == 1
            assert len(env.recorded_calls) == 1
            _, payload = env.recorded_calls[0]
            assert payload["subject_identifier"] == "cnv-net-gating-146"
            assert payload["testcase"] == "cnv-net-gating"
            assert payload["product_version"] == "4.23.0"
            assert payload["comment"] == (
                "Pushed by: admin. Reviewed by: reviewer.\n"
                "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
                "Classification: PRODUCT BUG.\nServer note for cnv-net-gating"
            )

    def test_push_endpoint_post_validation_refusal_audits_resolved_fields(
        self, _init_db, temp_db_path
    ):
        """Post-validation refusals (SSO 401 & ReviewersUnavailable 503) audit resolved fields."""
        from rootcoz.auth.sso import tokens as auth_sso_tokens
        from rootcoz.main import app, get_settings
        from tests.conftest import admin_login, make_app_client

        sso_settings = _sso_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="nvr-{version}-{build_number}",
            GREENWAVE_DEFAULT_TESTCASE="{team}.{job_name}",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="cnv-{version}",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="secret waiver note {job_name}",
        )
        bearer_settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="nvr-{version}-{build_number}",
            GREENWAVE_DEFAULT_TESTCASE="{team}.{job_name}",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="cnv-{version}",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="secret waiver note {job_name}",
        )

        for client in make_app_client(temp_db_path):
            admin_login(client)

            # 1. SSO 401 after validate_push_fields succeeded
            with (
                patch(
                    "rootcoz.main.record_audit", new_callable=AsyncMock
                ) as mock_audit,
                patch(
                    "rootcoz.main.auth_sso_tokens.resolve_redhat_sso_tokens",
                    new_callable=AsyncMock,
                    side_effect=auth_sso_tokens.DelegatedTokenError(
                        "SSO session expired", status_code=401
                    ),
                ),
                self._patch_live_greenwave_endpoint(
                    sso_settings,
                    job_name="cnv-net",
                    build_number="99",
                    job_metadata={"team": "cnv-qe", "version": "4.23.0"},
                ) as env,
            ):
                resp_401 = client.post("/results/job-1/push/greenwave")
            assert resp_401.status_code == 401
            assert env.recorded_calls == []
            calls = _export_push_audit_calls(mock_audit)
            assert len(calls) == 1
            assert calls[0].kwargs["outcome"] == "denied"
            details_401 = calls[0].kwargs["details"]
            assert details_401["subject_identifier"] == "nvr-4.23.0-99"
            assert details_401["testcase"] == "cnv-qe.cnv-net"
            assert details_401["product_version"] == "cnv-4.23.0"
            assert "waiver_comment" not in details_401
            assert "secret waiver note" not in json.dumps(details_401)

            # 2. ReviewersUnavailable 503 during exporter.push() (real _build_export_context)
            app.dependency_overrides[get_settings] = lambda: bearer_settings
            try:
                with (
                    patch(
                        "rootcoz.main.record_audit", new_callable=AsyncMock
                    ) as mock_audit_503,
                    patch(
                        "rootcoz.main.get_result",
                        new_callable=AsyncMock,
                        return_value={
                            "result": {
                                "job_name": "cnv-net",
                                "build_number": 99,
                                "failures": [_failure("test_a", "PRODUCT BUG")],
                            }
                        },
                    ),
                    patch(
                        "rootcoz.main._unreviewed_failure_count",
                        new_callable=AsyncMock,
                        return_value=0,
                    ),
                    patch(
                        "rootcoz.main.storage.get_job_metadata",
                        new_callable=AsyncMock,
                        return_value={"team": "cnv-qe", "version": "4.23.0"},
                    ),
                    patch(
                        "rootcoz.main.storage.get_reviews_for_job",
                        new_callable=AsyncMock,
                        side_effect=RuntimeError("reviews DB down"),
                    ),
                    _mock_waiver_http() as recorded_calls_503,
                ):
                    resp_503 = client.post("/results/job-1/push/greenwave")
            finally:
                app.dependency_overrides.pop(get_settings, None)
            assert resp_503.status_code == 503
            assert recorded_calls_503 == []
            calls_503 = _export_push_audit_calls(mock_audit_503)
            assert len(calls_503) == 1
            assert calls_503[0].kwargs["outcome"] == "failure"
            details_503 = calls_503[0].kwargs["details"]
            assert details_503["subject_identifier"] == "nvr-4.23.0-99"
            assert details_503["testcase"] == "cnv-qe.cnv-net"
            assert details_503["product_version"] == "cnv-4.23.0"
            assert details_503["reason"] == "service_unavailable"
            assert "waiver_comment" not in details_503
            assert "secret waiver note" not in json.dumps(details_503)

    def test_push_endpoint_missing_product_version_without_metadata_or_template_returns_422(
        self, _init_db, temp_db_path
    ):
        """Omitting product_version when job has no version metadata and no template returns 422."""
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                _make_settings(),
                job_name="cnv-net-gating",
                build_number="146",
                job_metadata={"team": "cnv", "tier": "1"},
            ) as env:
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 422
            detail = response.json()["detail"]
            assert "product_version" in detail
            assert "subject_identifier" not in detail
            assert "testcase" not in detail
            assert "waiver_comment" not in detail
            assert env.recorded_calls == []

    def test_push_endpoint_unset_templates_use_generic_fallbacks_when_version_present(
        self, _init_db, temp_db_path
    ):
        """Without templates, subject/testcase/product_version fall back to job context and metadata.version."""
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                _make_settings(),
                status_code=201,
                response_json={"id": 403},
                job_name="cnv-net-gating",
                build_number="146",
                job_metadata={"version": "4.23.0", "team": "cnv", "tier": "1"},
            ) as env:
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 200
            assert response.json()["waived"] == 1
            assert len(env.recorded_calls) == 1
            _, payload = env.recorded_calls[0]
            assert payload["subject_identifier"] == "cnv-net-gating-146"
            assert payload["testcase"] == "cnv-net-gating"
            assert payload["product_version"] == "4.23.0"
            assert payload["comment"] == (
                "Pushed by: admin. Reviewed by: reviewer.\n"
                "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
                "Classification: PRODUCT BUG."
            )

    def test_push_endpoint_empty_job_name_and_version_returns_422(
        self, _init_db, temp_db_path
    ):
        """Omitting all 4 fields with empty job_name, version, and template returns 422."""
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                _make_settings(),
                job_name="",
                build_number="",
            ) as env:
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 422
            assert "product_version" in response.json()["detail"]
            assert env.recorded_calls == []

    @pytest.mark.parametrize(
        ("setting_overrides", "missing_field"),
        [
            (
                {
                    "GREENWAVE_TAG_PATTERN": r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$",
                    "GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER": "hco-bundle-registry-container-{tag}",
                },
                "subject_identifier",
            ),
            (
                {
                    "GREENWAVE_TAG_PATTERN": r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$",
                    "GREENWAVE_DEFAULT_PRODUCT_VERSION": "cnv-{release}",
                },
                "product_version",
            ),
            (
                {
                    "GREENWAVE_DEFAULT_TESTCASE": "cnv-{team}",
                },
                "testcase",
            ),
        ],
    )
    def test_push_endpoint_configured_template_unresolved_fails_closed_422(
        self,
        _init_db,
        temp_db_path,
        setting_overrides: dict[str, str],
        missing_field: str,
    ):
        """Configured GREENWAVE_DEFAULT_* template with missing placeholder fails closed (422)."""
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                _make_settings(**setting_overrides),
                job_name="cnv-net-gating",
                build_number="146",
                job_metadata={"version": "4.23", "team": ""},
            ) as env:
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 422
            assert missing_field in response.json()["detail"]
            assert env.recorded_calls == []

    def test_push_endpoint_defaulted_push_audits_resolved_values(
        self, _init_db, temp_db_path
    ):
        """Omitting all 4 params resolves server templates/fallbacks and audits them."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="hco-bundle-v{version}-{build_number}",
            GREENWAVE_DEFAULT_TESTCASE="{team}.{tier}.{job_name}",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="cnv-{version}",
        )
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with (
                patch(
                    "rootcoz.main.record_audit", new_callable=AsyncMock
                ) as mock_audit,
                self._patch_live_greenwave_endpoint(
                    settings,
                    status_code=201,
                    response_json={"id": 303},
                    job_name="cnv-net-gating",
                    build_number="146",
                    job_metadata={
                        "team": "cnv-qe",
                        "tier": "tier-2",
                        "version": "4.23.0",
                    },
                    tracked_in_links={
                        "test_a": [
                            {
                                "tracked_in_url": "https://issues.redhat.com/browse/CNV-99"
                            }
                        ]
                    },
                ) as env,
            ):
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 200
            assert response.json()["waived"] == 1
            assert len(env.recorded_calls) == 1
            _, payload = env.recorded_calls[0]
            assert payload["subject_identifier"] == "hco-bundle-v4.23.0-146"
            assert payload["testcase"] == "cnv-qe.tier-2.cnv-net-gating"
            assert payload["product_version"] == "cnv-4.23.0"
            assert payload["comment"] == (
                "Pushed by: admin. Reviewed by: reviewer.\n"
                "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
                "Classification: PRODUCT BUG."
            )
            assert "Tracked in" not in payload["comment"]
            assert "CNV-99" not in payload["comment"]
            calls = _export_push_audit_calls(mock_audit)
            assert len(calls) == 1
            audit_details = calls[0].kwargs["details"]
            assert audit_details["subject_identifier"] == "hco-bundle-v4.23.0-146"
            assert audit_details["testcase"] == "cnv-qe.tier-2.cnv-net-gating"
            assert audit_details["product_version"] == "cnv-4.23.0"
            assert audit_details["waiver_ids"] == [303]
            assert "waiver_comment" not in audit_details

    def test_push_greenwave_audit_on_success_error_and_refusals(
        self, _init_db, temp_db_path
    ):
        """export.push audit logs gating identifiers and never waiver_comment."""
        from tests.conftest import admin_login, make_app_client

        private_comment = "private waiver justification text"
        full_params = {
            "subject_identifier": DEFAULT_SUBJECT,
            "product_version": DEFAULT_PRODUCT_VERSION,
            "testcase": DEFAULT_TESTCASE,
            "waiver_comment": private_comment,
        }
        settings = _make_settings()

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with patch(
                "rootcoz.main.record_audit", new_callable=AsyncMock
            ) as mock_audit:
                # 1. Successful WaiverDB push.
                with self._patch_live_greenwave_endpoint(
                    settings, status_code=201, response_json={"id": 201}
                ):
                    resp_ok = client.post(
                        "/results/job-1/push/greenwave", params=full_params
                    )
                assert resp_ok.status_code == 200
                assert resp_ok.json()["waived"] == 1
                calls = _export_push_audit_calls(mock_audit)
                assert len(calls) == 1
                assert calls[0].kwargs["outcome"] == "success"
                ok_details = calls[0].kwargs["details"]
                assert ok_details["subject_identifier"] == DEFAULT_SUBJECT
                assert ok_details["testcase"] == DEFAULT_TESTCASE
                assert ok_details["product_version"] == DEFAULT_PRODUCT_VERSION
                assert ok_details["waived"] == 1
                assert ok_details["waiver_ids"] == [201]
                assert "waiver_comment" not in ok_details
                assert private_comment not in json.dumps(ok_details)

                # 2. Failed WaiverDB HTTP 403 error.
                with self._patch_live_greenwave_endpoint(settings, status_code=403):
                    resp_err = client.post(
                        "/results/job-1/push/greenwave", params=full_params
                    )
                assert resp_err.status_code == 200
                assert resp_err.json()["success"] is False
                assert resp_err.json()["waived"] == 0
                calls = _export_push_audit_calls(mock_audit)
                assert len(calls) == 2
                assert calls[1].kwargs["outcome"] == "failure"
                err_details = calls[1].kwargs["details"]
                assert err_details["subject_identifier"] == DEFAULT_SUBJECT
                assert err_details["testcase"] == DEFAULT_TESTCASE
                assert err_details["product_version"] == DEFAULT_PRODUCT_VERSION
                assert err_details["waived"] == 0
                assert "waiver_comment" not in err_details
                assert private_comment not in json.dumps(err_details)

                # 3. Early refusal: 422 explicit blank product_version.
                params_blank_pv = {**full_params, "product_version": ""}
                with self._patch_live_greenwave_endpoint(settings):
                    resp_422 = client.post(
                        "/results/job-1/push/greenwave", params=params_blank_pv
                    )
                assert resp_422.status_code == 422
                calls = _export_push_audit_calls(mock_audit)
                assert len(calls) == 3
                assert calls[2].kwargs["outcome"] == "failure"
                refused_422 = calls[2].kwargs["details"]
                assert refused_422["subject_identifier"] == DEFAULT_SUBJECT
                assert refused_422["testcase"] == DEFAULT_TESTCASE
                assert "product_version" not in refused_422
                assert "waiver_comment" not in refused_422
                assert private_comment not in json.dumps(refused_422)

                # 4. Early refusal: 409 unreviewed gate (omits comment).
                with self._patch_live_greenwave_endpoint(settings) as env:
                    env.mock_unreviewed.return_value = 2
                    resp_409 = client.post(
                        "/results/job-1/push/greenwave", params=full_params
                    )
                    env.mock_ctx.assert_not_called()
                assert resp_409.status_code == 409
                calls = _export_push_audit_calls(mock_audit)
                assert len(calls) == 4
                assert calls[3].kwargs["outcome"] == "failure"
                refused_409 = calls[3].kwargs["details"]
                assert refused_409["subject_identifier"] == DEFAULT_SUBJECT
                assert refused_409["testcase"] == DEFAULT_TESTCASE
                assert refused_409["product_version"] == DEFAULT_PRODUCT_VERSION
                assert "waiver_comment" not in refused_409
                assert private_comment not in json.dumps(refused_409)

    def test_push_greenwave_strips_url_userinfo_in_waiverdb_and_audit_including_409_refusal(
        self, _init_db, temp_db_path
    ):
        """Explicit gating identifiers with URL userinfo are stripped in WaiverDB and audit (including 409)."""
        from tests.conftest import admin_login, make_app_client

        params = {
            "subject_identifier": (
                "https://u1:p1@subj.example/build-1"  # pragma: allowlist secret
            ),
            "testcase": (
                "ht\u200btps://u2:p2@tc.example/case-1"  # pragma: allowlist secret
            ),
            "product_version": (
                "https://u3:p3@pv.example/v1"  # pragma: allowlist secret
            ),
            "waiver_comment": (
                "See ht\u200btps://u4:p4@tracker.example/1"  # pragma: allowlist secret
            ),
        }
        settings = _make_settings()

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with patch(
                "rootcoz.main.record_audit", new_callable=AsyncMock
            ) as mock_audit:
                # 1. Successful push strips userinfo from WaiverDB payload AND audit row.
                with self._patch_live_greenwave_endpoint(
                    settings, status_code=201, response_json={"id": 401}
                ) as env:
                    resp_ok = client.post(
                        "/results/job-1/push/greenwave", params=params
                    )
                assert resp_ok.status_code == 200
                assert len(env.recorded_calls) == 1
                _, payload = env.recorded_calls[0]
                assert payload["subject_identifier"] == "https://subj.example/build-1"
                assert payload["testcase"] == "https://tc.example/case-1"
                assert payload["product_version"] == "https://pv.example/v1"
                assert "See https://tracker.example/1" in payload["comment"]
                for leaked in ("u1:p1", "u2:p2", "u3:p3", "u4:p4"):
                    assert leaked not in json.dumps(payload)

                calls = _export_push_audit_calls(mock_audit)
                assert len(calls) == 1
                ok_details = calls[0].kwargs["details"]
                assert (
                    ok_details["subject_identifier"] == "https://subj.example/build-1"
                )
                assert ok_details["testcase"] == "https://tc.example/case-1"
                assert ok_details["product_version"] == "https://pv.example/v1"
                for leaked in ("u1:p1", "u2:p2", "u3:p3", "u4:p4"):
                    assert leaked not in json.dumps(ok_details)

                # 2. Pre-validation 409 unreviewed refusal strips userinfo in audit row.
                with self._patch_live_greenwave_endpoint(settings) as env:
                    env.mock_unreviewed.return_value = 1
                    resp_409 = client.post(
                        "/results/job-1/push/greenwave", params=params
                    )
                    env.mock_ctx.assert_not_called()
                assert resp_409.status_code == 409
                calls = _export_push_audit_calls(mock_audit)
                assert len(calls) == 2
                refused_409 = calls[1].kwargs["details"]
                assert (
                    refused_409["subject_identifier"] == "https://subj.example/build-1"
                )
                assert refused_409["testcase"] == "https://tc.example/case-1"
                assert refused_409["product_version"] == "https://pv.example/v1"
                assert "waiver_comment" not in refused_409
                for leaked in ("u1:p1", "u2:p2", "u3:p3", "u4:p4"):
                    assert leaked not in json.dumps(refused_409)


class TestEffectiveClassificationsFailClosed:
    """A gating push must not proceed on possibly-stale classifications."""

    @pytest.fixture(autouse=True)
    def _init_db(self, temp_db_path):
        from rootcoz import storage

        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(storage.init_db())
            yield

    def test_push_returns_503_when_overrides_unreadable(self, temp_db_path):
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with (
                patch(
                    "rootcoz.main.storage.get_all_effective_classifications",
                    new=AsyncMock(side_effect=RuntimeError("db down")),
                ),
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
                patch("rootcoz.main._create_exporter") as mock_create,
            ):
                mock_get.return_value = {
                    "result": {
                        "job_name": "j",
                        "build_number": 1,
                        "failures": [{"test_name": "t"}],
                    }
                }
                response = client.post("/results/job-1/push/greenwave")

            assert response.status_code == 503, response.text
            assert "overrides" in response.json()["detail"].lower()
            mock_create.assert_not_called()

    def test_exporter_declares_it_needs_effective_classifications(self):
        assert GreenwaveExporter.needs_effective_classifications is True

    def test_only_gating_exporters_request_the_lookup(self):
        from rootcoz.main import _exporter_needs_effective_classifications

        assert _exporter_needs_effective_classifications(["greenwave"]) is True
        assert _exporter_needs_effective_classifications(["reportportal"]) is False
        assert _exporter_needs_effective_classifications(["datadog"]) is False
        assert _exporter_needs_effective_classifications([]) is False


class TestGreenwaveUnreviewedPushGate:
    """Greenwave obeys main's unreviewed-push gate and has no escape hatch."""

    @pytest.fixture(autouse=True)
    def _init_db(self, tmp_path):
        from rootcoz import storage

        with patch.object(storage, "DB_PATH", tmp_path / "gate.db"):
            asyncio.run(storage.init_db())
            yield

    def test_push_is_refused_with_409_and_names_the_scope(self, tmp_path):
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(tmp_path / "gate.db"):
            admin_login(client)
            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=2,
                ),
                patch("rootcoz.main._create_exporter") as mock_create,
            ):
                mock_get.return_value = {
                    "result": {
                        "job_name": "j",
                        "build_number": 1,
                        "failures": [{"test_name": "t"}],
                    }
                }
                response = client.post("/results/job-1/push/greenwave")

            assert response.status_code == 409, response.text
            detail = response.json()["detail"]
            assert "2 unreviewed failure(s)" in detail
            assert "ALLOW_UNREVIEWED_PUSH" not in detail
            mock_create.assert_not_called()

    def test_greenwave_exposes_no_unreviewed_push_toggle(self):
        from rootcoz.main import _UNREVIEWED_PUSH_TOGGLE_FIELDS

        assert "greenwave" not in _UNREVIEWED_PUSH_TOGGLE_FIELDS
        assert set(_UNREVIEWED_PUSH_TOGGLE_FIELDS) == {"reportportal", "datadog"}


class TestGatingRefusalAudit:
    """A refused gating push leaves an audit row with a meaningful reason."""

    @pytest.fixture(autouse=True)
    def _init_db(self, tmp_path):
        from rootcoz import storage

        self.db_path = tmp_path / "audit.db"
        with patch.object(storage, "DB_PATH", self.db_path):
            asyncio.run(storage.init_db())
            yield

    def test_refusal_is_audited_with_service_unavailable(self):
        from rootcoz import storage
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(self.db_path):
            admin_login(client)
            with (
                patch(
                    "rootcoz.main.storage.get_all_effective_classifications",
                    new=AsyncMock(side_effect=RuntimeError("db down")),
                ),
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch(
                    "rootcoz.main._unreviewed_failure_count",
                    new_callable=AsyncMock,
                    return_value=0,
                ),
            ):
                mock_get.return_value = {
                    "result": {
                        "job_name": "j",
                        "build_number": 1,
                        "failures": [{"test_name": "t"}],
                    }
                }
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 503

        async def _events():
            with patch.object(storage, "DB_PATH", self.db_path):
                return await storage.list_audit_events(limit=50)

        page = asyncio.run(_events())
        events = page["events"] if isinstance(page, dict) else page
        push_rows = [e for e in events if e.get("action") == "export.push"]
        assert push_rows, "a refused push must leave an audit row"
        row = push_rows[0]
        assert row["outcome"] == "failure"
        assert row["details"]["reason"] == "service_unavailable"
        assert row["target_id"] == "job-1"
        assert row["details"]["plugin"] == "greenwave"


class TestAutoPushOverridesUnavailableAudit:
    """The per-scope overrides-unavailable skip leaves an audit row too."""

    @pytest.fixture
    async def setup_test_db(self, tmp_path):
        from rootcoz import storage

        self.db_path = tmp_path / "auto.db"
        with patch.object(storage, "DB_PATH", self.db_path):
            await storage.init_db()
            yield self.db_path

    async def test_scope_skip_is_audited(self, setup_test_db):
        from rootcoz import storage as st
        from rootcoz.main import (
            EffectiveClassificationsUnavailable,
            _auto_review_matching_failures,
        )

        result_data = {
            "job_name": "my-job",
            "build_number": 101,
            "failures": [
                {
                    "test_name": "test_a",
                    "error": "err",
                    "error_signature": "sig-a",
                    "analysis": {"classification": "INFRASTRUCTURE"},
                }
            ],
        }
        settings = Settings(
            **{
                k.lower(): v
                for k, v in _build_env(AUTO_PUSH_EXPORTERS="reportportal").items()
            }
        )
        with (
            patch.object(st, "DB_PATH", setup_test_db),
            patch(
                "rootcoz.main._match_and_auto_review_failures",
                new_callable=AsyncMock,
                return_value=(1, 1),
            ),
            patch(
                "rootcoz.main._auto_review_child_failures",
                new_callable=AsyncMock,
                return_value=(0, 0),
            ),
            patch(
                "rootcoz.main._unreviewed_failure_count",
                new_callable=AsyncMock,
                return_value=0,
            ),
            patch("rootcoz.main._all_failures_ai_reviewed", return_value=True),
            patch(
                "rootcoz.main._build_export_context",
                new_callable=AsyncMock,
                side_effect=EffectiveClassificationsUnavailable("nope"),
            ),
            patch("rootcoz.main._create_exporter") as mock_create,
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )
            mock_create.assert_not_called()
            page = await st.list_audit_events(action="export.push", limit=20)

        rows = page["events"] if isinstance(page, dict) else page
        assert rows, "the per-scope refusal must leave an audit row"
        assert rows[0]["details"]["reason"] == "overrides_unavailable"
        assert rows[0]["details"]["scope"] == "root#0"
        assert rows[0]["actor"] == "rootcoz-ai"


class TestReviewerLookupFlag:
    """The reviewer-lookup FAILURE must be distinguishable from 'no reviews'."""

    @pytest.mark.asyncio
    async def test_failed_review_lookup_sets_the_flag(self, initialized_db):
        from rootcoz import main as main_module

        with patch.object(
            main_module.storage,
            "get_reviews_for_job",
            AsyncMock(side_effect=RuntimeError("db down")),
        ):
            context = await main_module._build_export_context(
                job_id="job-1",
                result_data={
                    "job_name": "my-job",
                    "build_number": 42,
                    "failures": [{"test_name": "test_a"}],
                },
                settings=_make_settings(),
                fetch_history=False,
                fetch_tracked_in_links=False,
            )
        assert context.reviews_unavailable is True
        assert context.reviewed_by == {}

    @pytest.mark.asyncio
    async def test_successful_lookup_with_no_reviews_does_not_set_the_flag(
        self, initialized_db
    ):
        from rootcoz import main as main_module

        with patch.object(
            main_module.storage, "get_reviews_for_job", AsyncMock(return_value={})
        ):
            context = await main_module._build_export_context(
                job_id="job-1",
                result_data={
                    "job_name": "my-job",
                    "build_number": 42,
                    "failures": [{"test_name": "test_a"}],
                },
                settings=_make_settings(),
                fetch_history=False,
                fetch_tracked_in_links=False,
            )
        assert context.reviews_unavailable is False


# --- sso mode: the CALLER's browser Red Hat SSO session --------------------

_SSO_ENV = {
    "SSO_REDHAT_ISSUER": "https://sso.redhat.com/auth/realms/redhat-external",
    "SSO_REDHAT_CLIENT_ID": "rootcoz",
    "SSO_REDHAT_CLIENT_SECRET": "sec",  # pragma: allowlist secret
}


def _sso_settings(**overrides: str) -> Settings:
    env = dict(_SSO_ENV)
    env.update(overrides)
    return _make_settings("sso", **env)


class TestSsoModeExporter:
    """The exporter has no deployment credential in sso mode: the caller's is used."""

    def test_missing_caller_tokens_refused_at_construction(self):
        with pytest.raises(ExporterPrerequisiteError, match="caller Red Hat SSO"):
            GreenwaveExporter(_sso_settings())

    def test_http_waiverdb_refused_at_construction(self):
        settings = _sso_settings(GREENWAVE_URL="http://waiverdb.example.com")
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
            GreenwaveExporter(
                settings,
                user_sso_tokens=UserSSOGreenwaveTokens(access_token="tok"),
            )

    def test_push_sends_callers_bearer_token_to_waiverdb(self):
        """Single-token SSO sends the caller's Bearer token on POST /waivers/."""
        settings = _sso_settings(GREENWAVE_SSO_AUDIENCE="waiverdb")
        exporter = GreenwaveExporter(
            settings,
            user_sso_tokens=UserSSOGreenwaveTokens(access_token="waiver-bearer"),
        )
        with _mock_waiver_http(response_json={"id": 201}) as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "reviewer"},
                ),
            )
        assert result.success is True
        assert result.details["waived"] == 1
        assert len(calls) == 1
        assert str(calls[0][0].url) == f"{WAIVERDB_URL}/waivers/"
        assert calls[0][0].headers["Authorization"] == "Bearer waiver-bearer"


class TestGreenwaveTemplateAndDefaults:
    """Safe template rendering, job-data fallbacks, tracked-in links, and capabilities."""

    def test_render_greenwave_template_substitutes_all_five_vars(self):
        variables = {
            "job_name": "cnv-gating",
            "build_number": "146",
            "team": "cnv-qe",
            "tier": "tier-2",
            "version": "4.23.0",
        }
        rendered = render_greenwave_template(
            "{team}.{tier}.{job_name}-{version}-{build_number}", variables
        )
        assert rendered == "cnv-qe.tier-2.cnv-gating-4.23.0-146"

    @pytest.mark.parametrize("template", [None, "", "   \t\n "])
    def test_render_greenwave_template_empty_returns_none(self, template: str | None):
        assert render_greenwave_template(template, {"job_name": "j"}) is None

    def test_render_greenwave_template_aborts_on_missing_known_var(self):
        """Missing referenced var returns None instead of half-rendered string."""
        assert (
            render_greenwave_template(
                "hco-bundle-registry-container-v{version}",
                {"job_name": "my-job", "version": ""},
            )
            is None
        )
        assert (
            render_greenwave_template(
                "hco-bundle-registry-container-v{version}",
                {"job_name": "my-job"},
            )
            is None
        )

    def test_render_greenwave_template_aborts_on_unknown_and_leaves_format_injection_literal(
        self,
    ):
        variables = {"job_name": "my-job", "version": "4.23"}
        # Missing/unknown identifier placeholder aborts and returns None
        assert render_greenwave_template("{unknown}-{job_name}", variables) is None
        assert (
            render_greenwave_template(
                "hco-bundle-registry-container-v{release}", variables
            )
            is None
        )
        # Python str.format attribute/index/dunder syntax stays literal and harmless
        assert (
            render_greenwave_template(
                "{0.__class__.__mro__} {job_name.__class__} {__class__} {0} {version}",
                variables,
            )
            == "{0.__class__.__mro__} {job_name.__class__} {__class__} {0} 4.23"
        )
        # Values containing placeholder-like tokens are not expanded recursively
        assert (
            render_greenwave_template(
                "{job_name}", {"job_name": "literal-{version}", "version": "4.23"}
            )
            == "literal-{version}"
        )

    def test_resolve_defaults_prefers_templates_and_fails_closed_on_missing_var(self):
        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="nvr-{version}-{build_number}",
            GREENWAVE_DEFAULT_TESTCASE="{team}.{job_name}",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="product-{tier}",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Auto-waived {job_name} #{build_number}",
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="net-gating",
            build_number="88",
            job_metadata={"team": "cnv", "version": "4.23"},  # tier missing!
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=settings)
        assert defaults == {
            "subject_identifier": "nvr-4.23-88",
            "testcase": "cnv.net-gating",
            # Configured template needed {tier} (missing) -> fails closed (no version fallback)
            "product_version": None,
            "waiver_comment": "Auto-waived net-gating #88",
        }
        with pytest.raises(ExporterPrerequisiteError, match="product_version"):
            GreenwaveExporter.validate_push_fields(ctx, settings=settings)

        # When version is also missing, configured subject_identifier also fails closed
        ctx_no_version = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="net-gating",
            build_number="88",
            job_metadata={"team": "cnv"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        no_ver_defaults = resolve_greenwave_defaults(ctx_no_version, settings=settings)
        assert no_ver_defaults == {
            "subject_identifier": None,
            "testcase": "cnv.net-gating",
            "product_version": None,
            "waiver_comment": "Auto-waived net-gating #88",
        }
        with pytest.raises(
            ExporterPrerequisiteError,
            match=r"subject_identifier.*product_version",
        ):
            GreenwaveExporter.validate_push_fields(ctx_no_version, settings=settings)

    def test_configured_templates_fail_closed_vs_unset_generic_fallbacks(self):
        """Explicitly configured templates fail closed on missing placeholders; unset templates fall back."""
        tag_pattern = r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$"
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="cnv-gating",
            build_number="146",
            tags=["nightly"],  # no tag matches tag_pattern
            job_metadata={"version": "4.23", "team": ""},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )

        # 1. Configured subject_identifier referencing missing {tag} fails closed (no job-build fallback)
        subj_settings = _make_settings(
            GREENWAVE_TAG_PATTERN=tag_pattern,
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="hco-bundle-registry-container-{tag}",
        )
        subj_defaults = resolve_greenwave_defaults(ctx, settings=subj_settings)
        assert subj_defaults["subject_identifier"] is None
        assert subj_defaults["testcase"] == "cnv-gating"
        assert subj_defaults["product_version"] == "4.23"
        with pytest.raises(ExporterPrerequisiteError, match="subject_identifier"):
            GreenwaveExporter.validate_push_fields(ctx, settings=subj_settings)

        # 2. Configured product_version referencing missing {release} fails closed (no job_metadata.version fallback)
        pv_settings = _make_settings(
            GREENWAVE_TAG_PATTERN=tag_pattern,
            GREENWAVE_DEFAULT_PRODUCT_VERSION="cnv-{release}",
        )
        pv_defaults = resolve_greenwave_defaults(ctx, settings=pv_settings)
        assert pv_defaults["subject_identifier"] == "cnv-gating-146"
        assert pv_defaults["testcase"] == "cnv-gating"
        assert pv_defaults["product_version"] is None
        with pytest.raises(ExporterPrerequisiteError, match="product_version"):
            GreenwaveExporter.validate_push_fields(ctx, settings=pv_settings)

        # 3. Configured testcase referencing empty {team} fails closed (no job_name fallback)
        tc_settings = _make_settings(
            GREENWAVE_DEFAULT_TESTCASE="cnv-{team}",
        )
        tc_defaults = resolve_greenwave_defaults(ctx, settings=tc_settings)
        assert tc_defaults["subject_identifier"] == "cnv-gating-146"
        assert tc_defaults["testcase"] is None
        assert tc_defaults["product_version"] == "4.23"
        with pytest.raises(ExporterPrerequisiteError, match="testcase"):
            GreenwaveExporter.validate_push_fields(ctx, settings=tc_settings)

        # 4. Unset/blank templates ("" or settings=None) still use generic fallbacks
        for unset_settings in (_make_settings(), None):
            unset_defaults = resolve_greenwave_defaults(ctx, settings=unset_settings)
            assert unset_defaults == {
                "subject_identifier": "cnv-gating-146",
                "testcase": "cnv-gating",
                "product_version": "4.23",
                "waiver_comment": None,
            }

    def test_invisible_or_ansi_only_templates_fallback_and_ansi_wrapped_fail_closed(
        self,
    ):
        """Invisible/ANSI-only templates act as unset; ANSI-wrapped templates with missing vars fail closed."""
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="cnv-gating",
            build_number="146",
            job_metadata={"version": "4.23", "team": ""},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )

        # Invisible/ANSI-only templates sanitize to None -> generic fallbacks apply
        for invisible_tpl in ("\x1b[31m\x1b[0m\u200b", "\u202e\x07"):
            invisible_settings = _make_settings(
                GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER=invisible_tpl,
                GREENWAVE_DEFAULT_TESTCASE=invisible_tpl,
                GREENWAVE_DEFAULT_PRODUCT_VERSION=invisible_tpl,
            )
            assert resolve_greenwave_defaults(ctx, settings=invisible_settings) == {
                "subject_identifier": "cnv-gating-146",
                "testcase": "cnv-gating",
                "product_version": "4.23",
                "waiver_comment": None,
            }

        # ANSI-wrapped templates with unresolved {team} still fail closed to None
        ansi_wrapped_settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="\x1b[32m{team}-{version}\x1b[0m",
            GREENWAVE_DEFAULT_TESTCASE="\x1b[32m{team}-{version}\x1b[0m",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="\x1b[32m{team}-{version}\x1b[0m",
        )
        assert resolve_greenwave_defaults(ctx, settings=ansi_wrapped_settings) == {
            "subject_identifier": None,
            "testcase": None,
            "product_version": None,
            "waiver_comment": None,
        }

    def test_waiver_comment_template_presanitized_before_rendering(self):
        """Waiver comment templates are sanitized before placeholder substitution."""
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="cnv-gating",
            build_number="146",
            job_metadata={"version": "4.23"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )

        # Invisible char inside placeholder name is stripped before rendering
        zwsp_settings = _make_settings(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="{job_\u200bname}",
        )
        assert (
            resolve_greenwave_defaults(ctx, settings=zwsp_settings)["waiver_comment"]
            == "cnv-gating"
        )

        # Embedded URL userinfo (even containing an unset placeholder) is stripped before rendering
        userinfo_settings = _make_settings(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="https://{user}:pass@host/{job_name}",  # pragma: allowlist secret
        )
        assert (
            resolve_greenwave_defaults(ctx, settings=userinfo_settings)[
                "waiver_comment"
            ]
            == "https://host/cnv-gating"
        )

        # Invisible/ANSI-only comment templates return None
        for invisible_tpl in ("\x1b[31m\x1b[0m\u200b", "\u202e\x07"):
            invisible_settings = _make_settings(
                GREENWAVE_DEFAULT_WAIVER_COMMENT=invisible_tpl,
            )
            assert (
                resolve_greenwave_defaults(ctx, settings=invisible_settings)[
                    "waiver_comment"
                ]
                is None
            )

    def test_resolve_defaults_unset_templates_use_generic_fallbacks_and_no_comment_fallback(
        self,
    ):
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="parent-pipeline",
            build_number="10",
            child_job_name="child-gating-job",
            child_build_number=55,
            report_url="https://rootcoz.example.com/results/job-123#child",
            job_metadata={"version": "cnv-4.23"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=_make_settings())
        assert defaults == {
            "subject_identifier": "child-gating-job-55",
            "testcase": "child-gating-job",
            "product_version": "cnv-4.23",
            "waiver_comment": None,
        }

    def test_resolve_defaults_subject_identifier_fallback_chain(self):
        """subject_identifier falls back: template -> matched {tag} -> {job}-{build} -> {job} -> None."""
        tag_pattern = r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$"

        # 1. Configured template wins over matched {tag} and job-build
        tpl_settings = _make_settings(
            GREENWAVE_TAG_PATTERN=tag_pattern,
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="custom-{release}",
        )
        ctx_with_tag = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="cnv-gating",
            build_number="42",
            tags=["nightly", "v4.23.0.rhel9-146"],
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(ctx_with_tag, settings=tpl_settings)[
                "subject_identifier"
            ]
            == "custom-4.23.0"
        )

        # 2a. Configured template with unresolved placeholder fails closed (no tag/job fallback)
        unresolved_tpl_settings = _make_settings(
            GREENWAVE_TAG_PATTERN=tag_pattern,
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="missing-{tier}",
        )
        assert (
            resolve_greenwave_defaults(ctx_with_tag, settings=unresolved_tpl_settings)[
                "subject_identifier"
            ]
            is None
        )

        # 2b. Unset template -> matched {tag} wins over {job_name}-{build_number}
        unset_tpl_settings = _make_settings(GREENWAVE_TAG_PATTERN=tag_pattern)
        assert (
            resolve_greenwave_defaults(ctx_with_tag, settings=unset_tpl_settings)[
                "subject_identifier"
            ]
            == "v4.23.0.rhel9-146"
        )

        # 3. Unset template + no tag match -> {job_name}-{build_number}
        ctx_no_tag = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="cnv-gating",
            build_number="42",
            tags=["nightly"],
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(ctx_no_tag, settings=unset_tpl_settings)[
                "subject_identifier"
            ]
            == "cnv-gating-42"
        )

        # 4. Unset template + no build_number -> {job_name}
        ctx_job_only = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="cnv-gating",
            build_number="",
            tags=["nightly"],
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(ctx_job_only, settings=unset_tpl_settings)[
                "subject_identifier"
            ]
            == "cnv-gating"
        )

        # 5. Unset template + empty job_name and no tag match -> None (and testcase also None)
        ctx_empty = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="",
            build_number="",
            tags=[],
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        empty_defaults = resolve_greenwave_defaults(
            ctx_empty, settings=unset_tpl_settings
        )
        assert empty_defaults["subject_identifier"] is None
        assert empty_defaults["testcase"] is None

    def test_resolve_defaults_product_version_falls_back_to_metadata_and_never_fabricates(
        self,
    ):
        """product_version falls back to job_metadata.version (child-first), never fabricated when absent."""
        root_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="net-gating",
            build_number="88",
            job_metadata={"version": "4.23"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(root_ctx, settings=_make_settings())[
                "product_version"
            ]
            == "4.23"
        )

        child_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="parent-pipeline",
            build_number="10",
            child_job_name="child-storage",
            child_build_number=55,
            job_metadata={"version": "4.23-child"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(child_ctx, settings=_make_settings())[
                "product_version"
            ]
            == "4.23-child"
        )

        no_version_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="net-gating",
            build_number="88",
            tags=["v4.23.0.rhel9-1"],
            job_metadata={"team": "cnv", "tier": "tier-2"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(
                no_version_ctx,
                settings=_make_settings(
                    GREENWAVE_TAG_PATTERN=r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$"
                ),
            )["product_version"]
            is None
        )

    def test_resolve_defaults_child_first_product_version_via_build_export_context(
        self,
    ):
        """Child-scoped _build_export_context prefers child job_metadata.version over parent's."""
        from rootcoz.main import _build_export_context

        result_data = {
            "job_name": "parent-pipeline",
            "build_number": 10,
            "jenkins_url": "https://jenkins.example.com/job/parent-pipeline/10/",
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "child-storage",
                    "build_number": 55,
                    "failures": [_failure("test_a", "INFRASTRUCTURE")],
                },
                {
                    "job_name": "child-net",
                    "build_number": 56,
                    "failures": [_failure("test_b", "INFRASTRUCTURE")],
                },
            ],
        }
        settings = _make_settings()

        async def _fake_metadata(name: str) -> dict[str, Any] | None:
            if name == "child-storage":
                return {"version": "4.23-child", "team": "storage"}
            if name == "parent-pipeline":
                return {"version": "4.23-parent", "team": "cnv"}
            return None

        with (
            patch(
                "rootcoz.main.storage.get_job_metadata",
                new_callable=AsyncMock,
                side_effect=_fake_metadata,
            ),
            patch(
                "rootcoz.storage.get_reviews_for_job",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "rootcoz.main.storage.get_all_effective_classifications",
                new_callable=AsyncMock,
                return_value={},
            ),
        ):
            child_ctx = asyncio.run(
                _build_export_context(
                    job_id="job-child-ver",
                    result_data=result_data,
                    settings=settings,
                    child_job_name="child-storage",
                    child_build_number=55,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                )
            )
            inherited_ctx = asyncio.run(
                _build_export_context(
                    job_id="job-child-ver",
                    result_data=result_data,
                    settings=settings,
                    child_job_name="child-net",
                    child_build_number=56,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                )
            )
        child_defaults = resolve_greenwave_defaults(child_ctx, settings=settings)
        assert child_defaults["product_version"] == "4.23-child"
        assert child_defaults["testcase"] == "child-storage"
        assert child_defaults["subject_identifier"] == "child-storage-55"
        assert child_defaults["waiver_comment"] is None

        inherited_defaults = resolve_greenwave_defaults(
            inherited_ctx, settings=settings
        )
        assert inherited_defaults["product_version"] == "4.23-parent"
        assert inherited_defaults["testcase"] == "child-net"
        assert inherited_defaults["subject_identifier"] == "child-net-56"
        assert inherited_defaults["waiver_comment"] is None

    def test_resolve_defaults_incomplete_version_template_fails_closed(self):
        """Incomplete {version} template returns None instead of half-rendered or job_name."""
        settings = _make_settings(
            GREENWAVE_DEFAULT_PRODUCT_VERSION="hco-bundle-registry-container-v{version}",
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="net-gating",
            build_number="88",
            job_metadata={"team": "cnv"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=settings)
        assert defaults["product_version"] is None

    def test_resolve_defaults_cnv_tag_pattern_extraction(self):
        """Real CNV tag regex extracts {tag} and {release} for all three gating identifiers."""
        settings = _make_settings(
            GREENWAVE_TAG_PATTERN=r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$",
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="hco-bundle-registry-container-{tag}",
            GREENWAVE_DEFAULT_PRODUCT_VERSION=(
                "hco-bundle-registry-container-v{release}"
            ),
            GREENWAVE_DEFAULT_TESTCASE="cnv-qe.product-build.tier-{tier}.{team}",
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="cnv-gating-pipeline",
            build_number="146",
            child_job_name="child-storage-tier1",
            child_build_number=22,
            tags=["maya", "v4.22.14.rhel9-1"],
            job_metadata={"tier": "1", "team": "storage-platform"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=settings)
        assert defaults["subject_identifier"] == (
            "hco-bundle-registry-container-v4.22.14.rhel9-1"
        )
        assert defaults["product_version"] == "hco-bundle-registry-container-v4.22.14"
        assert defaults["testcase"] == "cnv-qe.product-build.tier-1.storage-platform"

        # When no tag matches the pattern, BOTH configured {tag} and {release}
        # templates fail closed (no job-build or metadata.version fallback) -> 422.
        no_match_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="cnv-gating-pipeline",
            tags=["maya", "nightly"],
            job_metadata={"tier": "1", "team": "storage-platform", "version": "4.22"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        no_match_defaults = resolve_greenwave_defaults(no_match_ctx, settings=settings)
        assert no_match_defaults["subject_identifier"] is None
        assert no_match_defaults["product_version"] is None
        assert (
            no_match_defaults["testcase"]
            == "cnv-qe.product-build.tier-1.storage-platform"
        )
        with pytest.raises(
            ExporterPrerequisiteError,
            match=r"subject_identifier.*product_version",
        ):
            GreenwaveExporter.validate_push_fields(no_match_ctx, settings=settings)

    def test_extract_greenwave_tag_vars_edge_cases(self):
        """Extractor handles empty inputs, non-strings, invalid/ReDoS regex, and unanchored patterns."""
        assert extract_greenwave_tag_vars([], r"^v(?P<release>\d+)$") == {}
        assert extract_greenwave_tag_vars(None, r"^v(?P<release>\d+)$") == {}
        assert extract_greenwave_tag_vars(["v1"], "") == {}
        assert extract_greenwave_tag_vars(["v1"], None) == {}
        assert extract_greenwave_tag_vars(["v1"], "[invalid") == {}
        assert extract_greenwave_tag_vars(["aaaaa"], "(a+)+") == {}
        # Skips non-strings and invisible/blank entries, takes first matching tag
        extracted = extract_greenwave_tag_vars(
            [123, "", "   ", "\u200b", "maya", "v4.22.14.rhel9-1", "v4.23.0.rhel9-2"],  # type: ignore[list-item]
            r"^v(?P<release>\d+\.\d+\.\d+)(?:\.rhel\d+)?-\d+$",
        )
        assert extracted == {"tag": "v4.22.14.rhel9-1", "release": "4.22.14"}
        # Unanchored pattern uses search()
        assert extract_greenwave_tag_vars(
            ["build-v4.22.14-rc1"],
            r"v(?P<release>\d+\.\d+\.\d+)",
        ) == {"tag": "build-v4.22.14-rc1", "release": "4.22.14"}

    @pytest.mark.parametrize("pattern", [None, "", "   "])
    @pytest.mark.parametrize(
        ("tags", "expected"),
        [
            (
                ["v5.0.1.rhel9-32"],
                {"tag": "v5.0.1.rhel9-32", "ver": "5.0.1"},
            ),
            (
                ["v4.12.40-21"],
                {"tag": "v4.12.40-21", "ver": "4.12.40"},
            ),
            (
                ["1.2.3-4.el9"],
                {"tag": "1.2.3-4.el9", "ver": "1.2.3"},
            ),
            (
                ["9.4-12"],
                {"tag": "9.4-12", "ver": "9.4"},
            ),
            (
                [
                    "ruthn",
                    "timer trigger",
                    "generic webhook trigger",
                    "re-analyze",
                    "4.22",
                    "v5.0.1.rhel9-32",
                ],
                {"tag": "v5.0.1.rhel9-32", "ver": "5.0.1"},
            ),
            (
                [
                    "ruthn",
                    "timer trigger",
                    "generic webhook trigger",
                    "re-analyze",
                    "4.22",
                ],
                {},
            ),
        ],
    )
    def test_extract_greenwave_tag_vars_builtin_default_pattern(
        self, pattern: str | None, tags: list[str], expected: dict[str, str]
    ):
        """Built-in build-tag pattern extracts {tag} and bare numeric {ver} when GREENWAVE_TAG_PATTERN is unset/blank."""
        assert extract_greenwave_tag_vars(tags, pattern) == expected

    def test_extract_greenwave_tag_vars_custom_pattern_wins_without_builtin_fallback(
        self,
    ):
        """Explicit custom GREENWAVE_TAG_PATTERN wins and does not fall back to the built-in pattern."""
        custom = r"^release-(?P<rel>\d+\.\d+)$"
        # Custom pattern matches its own tag
        assert extract_greenwave_tag_vars(
            ["v5.0.1.rhel9-32", "release-4.23"], custom
        ) == {"tag": "release-4.23", "rel": "4.23"}
        # When custom pattern does NOT match, returns {} (no fallback to built-in)
        assert extract_greenwave_tag_vars(["v5.0.1.rhel9-32"], custom) == {}

    def test_resolve_defaults_uses_builtin_tag_pattern_when_unset(self):
        """Templates referencing {tag} and {ver} resolve automatically without GREENWAVE_TAG_PATTERN."""
        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="hco-bundle-registry-container-{tag}",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="hco-bundle-registry-container-v{ver}",
        )
        assert settings.greenwave_tag_pattern == ""
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            tags=["ruthn", "timer trigger", "v5.0.1.rhel9-32"],
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=settings)
        assert (
            defaults["subject_identifier"]
            == "hco-bundle-registry-container-v5.0.1.rhel9-32"
        )
        assert defaults["product_version"] == "hco-bundle-registry-container-v5.0.1"

    def test_resolve_defaults_ver_falls_back_to_metadata_version_without_doubling_v(
        self,
    ):
        """{ver} falls back to metadata.version (stripping leading v/V), while tag capture wins."""
        v_settings = _make_settings(
            GREENWAVE_DEFAULT_PRODUCT_VERSION="foo-v{ver}",
        )
        # 1. With matching build tag -> tag capture wins over metadata.version
        with_tag = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            tags=["v5.0.1.rhel9-32"],
            job_metadata={"version": "4.19"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(with_tag, settings=v_settings)["product_version"]
            == "foo-v5.0.1"
        )

        # 2. Without matching tag -> metadata.version populates {ver}, stripping leading v/V
        for raw_version in ("4.19", "v4.19", "V4.19"):
            no_tag = _make_context(
                [_failure("test_a", "INFRASTRUCTURE")],
                tags=["nightly"],
                job_metadata={"version": raw_version},
                subject_identifier=None,
                testcase=None,
                product_version=None,
                waiver_comment=None,
            )
            assert (
                resolve_greenwave_defaults(no_tag, settings=v_settings)[
                    "product_version"
                ]
                == "foo-v4.19"
            )

        # 3. Without tag and without usable metadata.version -> fails closed (None)
        for empty_version in ("", "v", "V"):
            no_ver = _make_context(
                [_failure("test_a", "INFRASTRUCTURE")],
                tags=["nightly"],
                job_metadata={"version": empty_version},
                subject_identifier=None,
                testcase=None,
                product_version=None,
                waiver_comment=None,
            )
            assert (
                resolve_greenwave_defaults(no_ver, settings=v_settings)[
                    "product_version"
                ]
                is None
            )

        # 4. Non-v product template resolves identically with or without a tag
        rhel_settings = _make_settings(
            GREENWAVE_DEFAULT_PRODUCT_VERSION="rhel-{ver}",
        )
        rhel_with_tag = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            tags=["9.4-12"],
            job_metadata={"version": "9.3"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        rhel_no_tag = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            tags=[],
            job_metadata={"version": "9.4"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(rhel_with_tag, settings=rhel_settings)[
                "product_version"
            ]
            == "rhel-9.4"
        )
        assert (
            resolve_greenwave_defaults(rhel_no_tag, settings=rhel_settings)[
                "product_version"
            ]
            == "rhel-9.4"
        )

        # 5. Custom GREENWAVE_TAG_PATTERN explicitly capturing (?P<ver>...) wins over metadata.version
        custom_settings = _make_settings(
            GREENWAVE_TAG_PATTERN=r"^custom-(?P<ver>v\d+\.\d+)$",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="pkg-{ver}",
        )
        custom_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            tags=["custom-v8.2"],
            job_metadata={"version": "7.0"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert (
            resolve_greenwave_defaults(custom_ctx, settings=custom_settings)[
                "product_version"
            ]
            == "pkg-v8.2"
        )

    def test_get_result_exposes_builtin_greenwave_tag_vars_when_pattern_unset(
        self, tmp_path
    ):
        """GET /results/{job_id} extracts greenwave_tag_vars via built-in pattern when GREENWAVE_TAG_PATTERN is unset."""
        from rootcoz import storage
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings()
        assert settings.greenwave_tag_pattern == ""
        db_path = tmp_path / "builtin_tag_vars.db"
        with patch.object(storage, "DB_PATH", db_path):
            asyncio.run(storage.init_db())
            for client in make_app_client(db_path):
                admin_login(client)
                with (
                    patch("rootcoz.main.get_settings", return_value=settings),
                    patch(
                        "rootcoz.main.get_result",
                        new_callable=AsyncMock,
                        return_value={
                            "job_id": "job-builtin-tags",
                            "status": "completed",
                            "result": {
                                "job_name": "cnv-pipe",
                                "tags": [
                                    "ruthn",
                                    "timer trigger",
                                    "4.22",
                                    "v5.0.1.rhel9-32",
                                ],
                                "failures": [],
                            },
                        },
                    ),
                ):
                    resp = client.get("/results/job-builtin-tags")
                assert resp.status_code == 200
                assert resp.json()["greenwave_tag_vars"] == {
                    "tag": "v5.0.1.rhel9-32",
                    "ver": "5.0.1",
                }

    def test_extract_greenwave_tag_vars_strips_url_userinfo_before_capture(self):
        """Embedded URL credentials are stripped BEFORE regex matching so capture groups never leak secrets."""
        cred_tag = "https://user:secret@host/v1.2.3"  # pragma: allowlist secret

        # A pattern capturing everything before '@' must NOT match or leak userinfo.
        assert extract_greenwave_tag_vars([cred_tag], r"(?P<before_at>[^@]+)@") == {}

        # A pattern capturing the authority before /v... sees the sanitized host only.
        extracted = extract_greenwave_tag_vars(
            [cred_tag],
            r"^https://(?P<origin>[^/]+)/v(?P<release>\d+\.\d+\.\d+)$",
        )
        assert extracted == {
            "tag": "https://host/v1.2.3",
            "origin": "host",
            "release": "1.2.3",
        }
        assert "secret" not in str(extracted)
        assert "user" not in str(extracted)

        # End-to-end WaiverDB defaults resolution never leaks credentials into fields.
        settings = _make_settings(
            GREENWAVE_TAG_PATTERN=r"^https://(?P<origin>[^/]+)/v(?P<release>\d+\.\d+\.\d+)$",
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="{origin}-{release}",
            GREENWAVE_DEFAULT_TESTCASE="gate.{origin}",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="product-{release}",
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            tags=[cred_tag],
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment="Reviewed",
        )
        resolved = resolve_greenwave_defaults(ctx, settings=settings)
        assert resolved["subject_identifier"] == "host-1.2.3"
        assert resolved["testcase"] == "gate.host"
        assert resolved["product_version"] == "product-1.2.3"
        assert "secret" not in str(resolved)
        assert "user" not in str(resolved)

    def test_extract_greenwave_tag_vars_skips_overlong_tags_and_logs_invalid_pattern(
        self, caplog: pytest.LogCaptureFixture
    ):
        """Tags > 256 chars are skipped safely; invalid patterns log a warning and return {}."""
        from rootcoz.exporters.greenwave_exporter import _compile_greenwave_tag_pattern

        overlong = "v1.2.3-" + ("x" * 260)
        assert len(overlong) > 256
        assert (
            extract_greenwave_tag_vars([overlong], r"^v(?P<release>\d+\.\d+\.\d+)")
            == {}
        )
        # Subsequent tag within 256 chars still matches cleanly.
        assert extract_greenwave_tag_vars(
            [overlong, "v4.5.6-ok"],
            r"^v(?P<release>\d+\.\d+\.\d+)",
        ) == {"tag": "v4.5.6-ok", "release": "4.5.6"}

        _compile_greenwave_tag_pattern.cache_clear()
        with capture_main_logs(
            caplog,
            logging.WARNING,
            logger="rootcoz.exporters.greenwave_exporter",
        ):
            assert extract_greenwave_tag_vars(["v1"], "(a|a)+$") == {}
        assert any(
            "Ignoring invalid GREENWAVE_TAG_PATTERN" in rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.WARNING
        )

    def test_validate_push_fields_empty_job_name_version_and_template_fails_422(self):
        """Empty job_name + empty metadata.version + empty template still fails 422."""
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            job_name="",
            build_number="",
            job_metadata={},
            subject_identifier="explicit-subject",
            testcase="explicit-testcase",
            product_version=None,
            waiver_comment="explicit comment",
        )
        with pytest.raises(ExporterPrerequisiteError, match="product_version"):
            GreenwaveExporter.validate_push_fields(ctx, settings=_make_settings())

    def test_resolve_defaults_waiver_comment_only_uses_template_without_fallbacks(self):
        """waiver_comment resolves ONLY from GREENWAVE_DEFAULT_WAIVER_COMMENT (None when unset/unresolved)."""
        # 1. Tracked-in URLs present, no template -> None (no Tracked in fallback)
        ctx_tracked = _make_context(
            [_failure("t1", "PRODUCT BUG"), _failure("t2", "PRODUCT BUG")],
            tracked_in_links={
                "t1": [
                    {
                        "tracked_in_url": "https://user:pass@issues.redhat.com/browse/CNV-1"  # pragma: allowlist secret
                    },
                    {"url": "https://github.com/org/repo/issues/7"},
                ],
                "t2": [
                    {"tracked_in_url": "https://issues.redhat.com/browse/CNV-1"},
                ],
            },
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert resolve_greenwave_defaults(ctx_tracked)["waiver_comment"] is None

        # 2. Report URL / job_name / build_number present, no template -> None (no Reviewed in RootCoz fallback)
        ctx_report = _make_context(
            [_failure("t1", "INFRASTRUCTURE")],
            job_name="nightly-job",
            build_number="77",
            report_url="https://rootcoz.example.com/results/job-123",
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        assert resolve_greenwave_defaults(ctx_report)["waiver_comment"] is None

        # 3. Unresolved template (missing placeholder var) -> None
        unresolved_settings = _make_settings(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Tier {tier} note",
        )
        assert (
            resolve_greenwave_defaults(ctx_report, settings=unresolved_settings)[
                "waiver_comment"
            ]
            is None
        )

        # 4. Resolved template -> rendered comment
        resolved_settings = _make_settings(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Reviewed {job_name} #{build_number}",
        )
        assert (
            resolve_greenwave_defaults(ctx_report, settings=resolved_settings)[
                "waiver_comment"
            ]
            == "Reviewed nightly-job #77"
        )

    @pytest.mark.parametrize(
        ("build_number", "child_job_name", "child_build_number", "expected_job"),
        [
            ("0", None, None, "nightly-job"),
            (" 0 ", None, None, "nightly-job"),
            ("42", "child-job", 0, "child-job"),
        ],
    )
    def test_resolve_defaults_treats_zero_build_number_as_absent(
        self,
        build_number: str,
        child_job_name: str | None,
        child_build_number: int | None,
        expected_job: str,
    ):
        """build_number='0' and child_build_number=0 are treated as absent ('')."""
        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="pkg-{job_name}-{build_number}",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Waived {job_name} #{build_number}",
        )
        ctx = _make_context(
            [_failure("t1", "INFRASTRUCTURE")],
            job_name="nightly-job",
            build_number=build_number,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
            report_url="",
            job_metadata={"version": "4.23"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=settings)
        # Configured template referencing {build_number} fails closed (None);
        # unset testcase falls back to job name; waiver_comment stays None.
        assert defaults["subject_identifier"] is None
        assert defaults["testcase"] == expected_job
        assert defaults["waiver_comment"] is None

        # When subject_identifier template is unset, fallback omits '-0'.
        unset_defaults = resolve_greenwave_defaults(ctx, settings=_make_settings())
        assert unset_defaults["subject_identifier"] == expected_job
        assert unset_defaults["testcase"] == expected_job

    def test_resolve_defaults_child_job_without_child_build_does_not_inherit_root_build(
        self,
    ):
        """Scoped child job with child_build_number=None must not inherit root build_number."""
        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="pkg-{job_name}-{build_number}",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Waived {job_name} #{build_number}",
        )
        ctx = _make_context(
            [_failure("t1", "INFRASTRUCTURE")],
            job_name="nightly-job",
            build_number="99",
            child_job_name="child-a",
            child_build_number=None,
            report_url=None,
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=settings)
        # Configured template referencing {build_number} fails closed (never inherits '99')
        assert defaults["subject_identifier"] is None
        assert defaults["testcase"] == "child-a"
        assert defaults["waiver_comment"] is None

        # Unset template falls back to child_job_name without inheriting root build '99'
        unset_defaults = resolve_greenwave_defaults(ctx, settings=_make_settings())
        assert unset_defaults["subject_identifier"] == "child-a"
        assert unset_defaults["testcase"] == "child-a"

    def test_resolve_defaults_root_scope_preserves_root_build_when_child_build_is_zero(
        self,
    ):
        """Root scope (child_job_name=None) keeps root build_number even if child_build_number=0."""
        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="pkg-{job_name}-{build_number}",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Waived {job_name} #{build_number}",
        )
        ctx = _make_context(
            [_failure("t1", "INFRASTRUCTURE")],
            job_name="nightly-job",
            build_number="99",
            child_job_name=None,
            child_build_number=0,
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=settings)
        assert defaults["subject_identifier"] == "pkg-nightly-job-99"
        assert defaults["testcase"] == "nightly-job"
        assert defaults["waiver_comment"] == "Waived nightly-job #99"

    def test_resolve_defaults_strips_url_credentials_in_comment_template(self):
        """Embedded URL userinfo in GREENWAVE_DEFAULT_WAIVER_COMMENT is stripped."""
        settings = _make_settings(
            GREENWAVE_DEFAULT_WAIVER_COMMENT=(
                "See https://alice:s3cr3t@issues.example.com/browse/{job_name}"  # pragma: allowlist secret
            ),
        )
        ctx = _make_context(
            [_failure("t1", "INFRASTRUCTURE")],
            job_name="cnv-gating",
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(ctx, settings=settings)
        assert (
            defaults["waiver_comment"]
            == "See https://issues.example.com/browse/cnv-gating"
        )
        assert "alice" not in (defaults["waiver_comment"] or "")
        assert "s3cr3t" not in (defaults["waiver_comment"] or "")

    def test_explicit_waiver_comment_strips_url_credentials_before_waiverdb(self):
        """Explicit waiver_comment strips embedded URL userinfo in validate and push."""
        raw_comment = (
            "See https://user:secret@tracker.example/1"  # pragma: allowlist secret
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            pushed_by="alice",
            waiver_comment=raw_comment,
        )
        _, _, _, validated_comment = GreenwaveExporter.validate_push_fields(ctx)
        assert validated_comment == "See https://tracker.example/1"
        assert "user:secret" not in validated_comment

        exporter = GreenwaveExporter(_make_settings())
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, ctx)
        assert result.success is True
        assert len(calls) == 1
        sent_comment = calls[0][1]["comment"]
        assert sent_comment == (
            "Pushed by: alice. Reviewed by: alice.\n"
            "Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.\n"
            "Classification: INFRASTRUCTURE.\nSee https://tracker.example/1"
        )
        assert "user:secret" not in sent_comment
        assert "secret" not in sent_comment

    def test_explicit_override_wins_over_defaults(self):
        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="tpl-subject",
            GREENWAVE_DEFAULT_TESTCASE="tpl-testcase",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="tpl-pv",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="tpl-comment",
        )
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            subject_identifier="explicit-subject",
            testcase=None,
            product_version="explicit-pv",
            waiver_comment=None,
        )
        subject, testcases, pv, comment = GreenwaveExporter.validate_push_fields(
            ctx, settings=settings
        )
        assert (subject, testcases, pv, comment) == (
            "explicit-subject",
            ["tpl-testcase"],
            "explicit-pv",
            "tpl-comment",
        )

    def test_greenwave_exporter_does_not_request_tracked_in_links(self):
        from rootcoz.main import _exporter_needs_tracked_in_links

        assert GreenwaveExporter.needs_tracked_in_links is False
        assert (
            _exporter_needs_tracked_in_links(["greenwave"], _make_settings()) is False
        )

    def test_capabilities_and_get_result_expose_greenwave_defaults_and_public_base_url(
        self, tmp_path
    ):
        from rootcoz import main as main_module
        from rootcoz import storage
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings(
            PUBLIC_BASE_URL="https://rootcoz.example.com/",
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER="pkg-{version}-{build_number}",
            GREENWAVE_DEFAULT_TESTCASE="{team}.{job_name}",
            GREENWAVE_DEFAULT_PRODUCT_VERSION="product-{version}",
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Waived {job_name}",
        )
        caps = main_module._build_capabilities(settings)
        assert caps["public_base_url"] == "https://rootcoz.example.com"
        assert caps["greenwave_defaults"] == {
            "subject_identifier": "pkg-{version}-{build_number}",
            "testcase": "{team}.{job_name}",
            "product_version": "product-{version}",
            "waiver_comment": "Waived {job_name}",
        }

        db_path = tmp_path / "caps_result.db"
        with patch.object(storage, "DB_PATH", db_path):
            asyncio.run(storage.init_db())
            for client in make_app_client(db_path):
                admin_login(client)
                with (
                    patch("rootcoz.main.get_settings", return_value=settings),
                    patch(
                        "rootcoz.main.get_result",
                        new_callable=AsyncMock,
                        return_value={
                            "job_id": "job-caps",
                            "status": "completed",
                            "result": {"job_name": "my-job", "failures": []},
                        },
                    ),
                ):
                    resp = client.get("/results/job-caps")
                assert resp.status_code == 200
                body = resp.json()
                assert body["capabilities"]["public_base_url"] == (
                    "https://rootcoz.example.com"
                )
                assert body["capabilities"]["greenwave_defaults"] == {
                    "subject_identifier": "pkg-{version}-{build_number}",
                    "testcase": "{team}.{job_name}",
                    "product_version": "product-{version}",
                    "waiver_comment": "Waived {job_name}",
                }

    def test_capabilities_and_get_result_strip_url_userinfo_in_greenwave_defaults(
        self, tmp_path
    ):
        """GET /api/capabilities and GET /results/{job_id} strip URL userinfo in defaults."""
        from rootcoz import storage
        from tests.conftest import admin_login, make_app_client

        env_overrides = {
            "GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER": (
                "https://u1:p1@subj.example/{job_name}"  # pragma: allowlist secret
            ),
            "GREENWAVE_DEFAULT_TESTCASE": (
                "https://u2:p2@tc.example/{job_name}"  # pragma: allowlist secret
            ),
            "GREENWAVE_DEFAULT_PRODUCT_VERSION": (
                "https://u3:p3@pv.example/{version}"  # pragma: allowlist secret
            ),
            "GREENWAVE_DEFAULT_WAIVER_COMMENT": (
                "See https://user:secret@tracker.example/1"  # pragma: allowlist secret
            ),
        }
        expected_defaults = {
            "subject_identifier": "https://subj.example/{job_name}",
            "testcase": "https://tc.example/{job_name}",
            "product_version": "https://pv.example/{version}",
            "waiver_comment": "See https://tracker.example/1",
        }
        db_path = tmp_path / "caps_userinfo.db"
        with patch.object(storage, "DB_PATH", db_path):
            asyncio.run(storage.init_db())
            for client in make_app_client(db_path, env_overrides):
                admin_login(client)
                caps_resp = client.get("/api/capabilities")
                assert caps_resp.status_code == 200
                assert caps_resp.json()["greenwave_defaults"] == expected_defaults

                with patch(
                    "rootcoz.main.get_result",
                    new_callable=AsyncMock,
                    return_value={
                        "job_id": "job-caps-userinfo",
                        "status": "completed",
                        "result": {"job_name": "my-job", "failures": []},
                    },
                ):
                    result_resp = client.get("/results/job-caps-userinfo")
                assert result_resp.status_code == 200
                assert (
                    result_resp.json()["capabilities"]["greenwave_defaults"]
                    == expected_defaults
                )

    def test_template_and_explicit_identifiers_strip_url_userinfo_before_waiverdb(self):
        """Template-resolved and explicit identifiers strip URL userinfo before WaiverDB."""
        settings = _make_settings(
            GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER=(
                "https://u1:p1@subj.example/{job_name}"  # pragma: allowlist secret
            ),
            GREENWAVE_DEFAULT_TESTCASE=(
                "https://u2:p2@tc.example/{job_name}"  # pragma: allowlist secret
            ),
            GREENWAVE_DEFAULT_PRODUCT_VERSION=(
                "https://u3:p3@pv.example/{version}"  # pragma: allowlist secret
            ),
            GREENWAVE_DEFAULT_WAIVER_COMMENT=(
                "See https://u4:p4@tracker.example/{job_name}"  # pragma: allowlist secret
            ),
        )
        # 1. Template-resolved fields
        tpl_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            pushed_by="alice",
            job_name="cnv-gating",
            job_metadata={"version": "4.23"},
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        exporter = GreenwaveExporter(settings)
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, tpl_ctx)
        assert result.success is True
        assert len(calls) == 1
        tpl_payload = calls[0][1]
        assert tpl_payload["subject_identifier"] == "https://subj.example/cnv-gating"
        assert tpl_payload["testcase"] == "https://tc.example/cnv-gating"
        assert tpl_payload["product_version"] == "https://pv.example/4.23"
        assert "See https://tracker.example/cnv-gating" in tpl_payload["comment"]
        for leaked in ("u1:p1", "u2:p2", "u3:p3", "u4:p4"):
            assert leaked not in json.dumps(tpl_payload)

        # 2. Explicit fields
        explicit_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            pushed_by="alice",
            subject_identifier=(
                "https://u5:p5@subj.example/explicit"  # pragma: allowlist secret
            ),
            testcase="https://u6:p6@tc.example/explicit",  # pragma: allowlist secret
            product_version=(
                "https://u7:p7@pv.example/explicit"  # pragma: allowlist secret
            ),
            waiver_comment=(
                "See https://u8:p8@tracker.example/explicit"  # pragma: allowlist secret
            ),
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, explicit_ctx)
        assert result.success is True
        assert len(calls) == 1
        exp_payload = calls[0][1]
        assert exp_payload["subject_identifier"] == "https://subj.example/explicit"
        assert exp_payload["testcase"] == "https://tc.example/explicit"
        assert exp_payload["product_version"] == "https://pv.example/explicit"
        assert "See https://tracker.example/explicit" in exp_payload["comment"]
        for leaked in ("u5:p5", "u6:p6", "u7:p7", "u8:p8"):
            assert leaked not in json.dumps(exp_payload)

    @pytest.mark.parametrize("injected", ["\x00", "\u200b"])
    def test_control_or_invisible_char_in_scheme_normalized_before_userinfo_strip(
        self, injected: str, tmp_path
    ):
        """Control/invisible chars inside URL schemes are stripped BEFORE userinfo redaction."""
        from rootcoz import storage
        from tests.conftest import admin_login, make_app_client

        raw_subject = (
            f"ht{injected}tps://user:secret@subj.example/1"  # pragma: allowlist secret
        )
        raw_testcase = (
            f"ht{injected}tps://user:secret@tc.example/1"  # pragma: allowlist secret
        )
        raw_pv = (
            f"ht{injected}tps://user:secret@pv.example/1"  # pragma: allowlist secret
        )
        raw_comment = f"See ht{injected}tps://user:secret@tracker.example/1"  # pragma: allowlist secret

        settings = _make_settings().model_copy(
            update={
                "greenwave_default_subject_identifier": raw_subject,
                "greenwave_default_testcase": raw_testcase,
                "greenwave_default_product_version": raw_pv,
                "greenwave_default_waiver_comment": raw_comment,
            }
        )

        # 1. resolve_greenwave_defaults() & WaiverDB submission via templates
        tpl_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            pushed_by="alice",
            subject_identifier=None,
            testcase=None,
            product_version=None,
            waiver_comment=None,
        )
        defaults = resolve_greenwave_defaults(tpl_ctx, settings=settings)
        assert defaults == {
            "subject_identifier": "https://subj.example/1",
            "testcase": "https://tc.example/1",
            "product_version": "https://pv.example/1",
            "waiver_comment": "See https://tracker.example/1",
        }
        exporter = GreenwaveExporter(settings)
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, tpl_ctx)
        assert result.success is True
        assert "user:secret" not in json.dumps(calls[0][1])
        assert "secret" not in json.dumps(calls[0][1])

        # 2. Explicit fields in validate_push_fields() & WaiverDB submission
        explicit_ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            pushed_by="alice",
            subject_identifier=raw_subject,
            testcase=raw_testcase,
            product_version=raw_pv,
            waiver_comment=raw_comment,
        )
        assert GreenwaveExporter.validate_push_fields(explicit_ctx) == (
            "https://subj.example/1",
            ["https://tc.example/1"],
            "https://pv.example/1",
            "See https://tracker.example/1",
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, explicit_ctx)
        assert result.success is True
        assert "user:secret" not in json.dumps(calls[0][1])
        assert "secret" not in json.dumps(calls[0][1])

        # 3. GET /api/capabilities strips control/invisible char before userinfo redaction
        from rootcoz import main as main_module

        db_path = tmp_path / f"caps_ctrl_{ord(injected)}.db"
        with patch.object(storage, "DB_PATH", db_path):
            asyncio.run(storage.init_db())
            for client in make_app_client(db_path):
                admin_login(client)
                main_module.app.dependency_overrides[main_module.get_settings] = (
                    lambda: settings
                )
                try:
                    caps_resp = client.get("/api/capabilities")
                finally:
                    main_module.app.dependency_overrides.pop(
                        main_module.get_settings, None
                    )
                assert caps_resp.status_code == 200
                gw_defaults = caps_resp.json()["greenwave_defaults"]
                assert gw_defaults == {
                    "subject_identifier": "https://subj.example/1",
                    "testcase": "https://tc.example/1",
                    "product_version": "https://pv.example/1",
                    "waiver_comment": "See https://tracker.example/1",
                }
                assert "user:secret" not in json.dumps(gw_defaults)
                assert "secret" not in json.dumps(gw_defaults)


class TestGreenwaveMultiTestcasePush:
    """Multi-select testcase waiving: sequential POSTs, dedup, partial failures, 422 guards."""

    @staticmethod
    def _make_exporter(**env_overrides: str) -> GreenwaveExporter:
        return GreenwaveExporter(_make_settings(**env_overrides))

    def test_multi_testcase_happy_path_uses_single_client(self):
        """3 testcases submit 3 sequential POSTs over ONE AsyncClient with shared metadata."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            pushed_by="alice",
            testcase=None,
            testcases=["suite.tc-1", "suite.tc-2", "suite.tc-3"],
        )
        next_id = iter([101, 102, 103])
        client_creations = 0
        recorded: list[tuple[httpx.Request, dict[str, Any]]] = []
        real_client = httpx.AsyncClient

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode())
            recorded.append((request, body))
            return httpx.Response(201, json={"id": next(next_id)})

        def _counting_factory(**kwargs: Any) -> httpx.AsyncClient:
            nonlocal client_creations
            client_creations += 1
            kwargs["transport"] = httpx.MockTransport(_handler)
            return real_client(**kwargs)

        with patch(
            "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient",
            _counting_factory,
        ):
            result = _run_push(exporter, ctx)

        assert client_creations == 1
        assert len(recorded) == 3
        assert result.success is True
        assert result.message == "Submitted 3 waivers to Greenwave"
        assert result.details == {
            "pushed": 3,
            "skipped": 0,
            "waived": 3,
            "errors": [],
            "details": {
                "waiver_ids": [101, 102, 103],
                "subject_identifier": DEFAULT_SUBJECT,
                "product_version": DEFAULT_PRODUCT_VERSION,
                "testcases": ["suite.tc-1", "suite.tc-2", "suite.tc-3"],
                "waived_testcases": ["suite.tc-1", "suite.tc-2", "suite.tc-3"],
                "failed_testcases": [],
                "waiver_attempted": True,
            },
        }
        assert "testcase" not in result.details["details"]
        assert [body["testcase"] for _, body in recorded] == [
            "suite.tc-1",
            "suite.tc-2",
            "suite.tc-3",
        ]
        # Identical shared WaiverDB payload fields across every testcase.
        shared_keys = (
            "subject_type",
            "subject_identifier",
            "product_version",
            "comment",
            "waived",
        )
        first_shared = {k: recorded[0][1][k] for k in shared_keys}
        for _, body in recorded[1:]:
            assert {k: body[k] for k in shared_keys} == first_shared

    def test_multi_testcase_deduplicates_preserving_order(self):
        """Duplicate testcase names are collapsed in appearance order before POSTing."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            testcase=None,
            testcases=["suite.tc-a", "suite.tc-b", "suite.tc-a"],
        )
        ids = iter([11, 12])

        def _handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(201, json={"id": next(ids)})

        with _mock_waiver_http(_handler) as calls:
            result = _run_push(exporter, ctx)

        assert result.success is True
        assert result.message == "Submitted 2 waivers to Greenwave"
        assert result.details["waived"] == 2
        assert result.details["pushed"] == 2
        assert result.details["details"]["waiver_ids"] == [11, 12]
        assert result.details["details"]["testcases"] == ["suite.tc-a", "suite.tc-b"]
        assert [body["testcase"] for _, body in calls] == ["suite.tc-a", "suite.tc-b"]

    def test_multi_testcase_partial_failure(self):
        """2 succeed + 1 HTTP 500 -> success=False, waived=2, prefixed error."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            testcase=None,
            testcases=["suite.tc-a", "suite.tc-b", "suite.tc-c"],
        )
        ids = iter([1, 2])

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode())
            if body["testcase"] == "suite.tc-c":
                return httpx.Response(500, text="internal failure", request=request)
            return httpx.Response(201, json={"id": next(ids)})

        with _mock_waiver_http(_handler) as calls:
            result = _run_push(exporter, ctx)

        assert len(calls) == 3
        assert result.success is False
        assert result.message == "Submitted 2 of 3 waivers to Greenwave"
        assert result.details["waived"] == 2
        assert result.details["pushed"] == 2
        assert result.details["details"]["waiver_ids"] == [1, 2]
        assert result.details["details"]["waived_testcases"] == [
            "suite.tc-a",
            "suite.tc-b",
        ]
        assert result.details["details"]["failed_testcases"] == ["suite.tc-c"]
        assert len(result.details["errors"]) == 1
        assert result.details["errors"][0].startswith("suite.tc-c: ")

    def test_multi_testcase_all_failed(self):
        """All testcases fail -> success=False, waived=0, plural message, prefixed errors."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            testcase=None,
            testcases=["suite.tc-a", "suite.tc-b"],
        )

        with _mock_waiver_http(status_code=500) as calls:
            result = _run_push(exporter, ctx)

        assert len(calls) == 2
        assert result.success is False
        assert result.message == "Failed to submit waivers to Greenwave"
        assert result.details["waived"] == 0
        assert result.details["pushed"] == 0
        assert result.details["details"]["waiver_ids"] == []
        assert result.details["details"]["waived_testcases"] == []
        assert result.details["details"]["failed_testcases"] == [
            "suite.tc-a",
            "suite.tc-b",
        ]
        assert len(result.details["errors"]) == 2
        assert result.details["errors"][0].startswith("suite.tc-a: ")
        assert result.details["errors"][1].startswith("suite.tc-b: ")

    @pytest.mark.parametrize(
        ("bad_testcases", "expected_snippet"),
        [
            ([], "testcase"),
            ([""], "testcase"),
            (["suite.tc-a", ""], "testcase"),
            (["suite.tc-a", "   "], "testcase"),
            (["suite.tc-a", "suite-{tag}"], "{tag}"),
            ([f"suite.tc-{i}" for i in range(51)], "50"),
            (["suite.same"] * 51, "50"),
        ],
    )
    def test_multi_testcase_validation_fails_closed_before_http(
        self, bad_testcases: list[str], expected_snippet: str
    ):
        """Empty list, blank entries, placeholders, and >50 cap raise 422 before HTTP."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            testcase=None,
            testcases=bad_testcases,
        )
        with (
            _mock_waiver_http() as calls,
            pytest.raises(ExporterPrerequisiteError) as exc_info,
        ):
            _run_push(exporter, ctx)
        assert expected_snippet in str(exc_info.value)
        assert calls == []

    def test_max_50_testcases_is_allowed(self):
        """Exactly 50 distinct testcases pass validate_push_fields."""
        fifty = [f"suite.tc-{i}" for i in range(50)]
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            testcase=None,
            testcases=fifty,
        )
        _, resolved_testcases, _, _ = GreenwaveExporter.validate_push_fields(
            ctx, settings=_make_settings()
        )
        assert resolved_testcases == fifty

    def test_single_testcase_list_preserves_backward_compatible_shape(self):
        """testcases=['suite.only'] keeps testcase, singular message, and unprefixed error."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            reviewed_by={"test_a": "alice"},
            testcase=None,
            testcases=["suite.only"],
        )
        with _mock_waiver_http(status_code=201, response_json={"id": 77}) as calls:
            ok = _run_push(exporter, ctx)
        assert len(calls) == 1
        assert ok.success is True
        assert ok.message == "Submitted waiver to Greenwave"
        assert ok.details["waived"] == 1
        assert ok.details["pushed"] == 1
        assert ok.details["details"]["testcase"] == "suite.only"
        assert ok.details["details"]["testcases"] == ["suite.only"]
        assert ok.details["details"]["waived_testcases"] == ["suite.only"]
        assert ok.details["details"]["failed_testcases"] == []

        with _mock_waiver_http(status_code=500):
            err = _run_push(exporter, ctx)
        assert err.success is False
        assert err.message == "Failed to submit waiver to Greenwave"
        assert not err.details["errors"][0].startswith("suite.only: ")
