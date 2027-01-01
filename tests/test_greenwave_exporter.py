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

from rootcoz.config import (
    MAX_GREENWAVE_TESTCASES,
    Settings,
    greenwave_scheme_error,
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
    GreenwaveExporter,
    _positive_integer_response_id,
    _resolve_scope_identity,
    _sanitize_error,
    normalize_waiverdb_api_base,
    render_waiver_comment,
)
from rootcoz.storage import AI_SYSTEM_USERNAME
from tests.conftest import build_test_env as _build_env
from tests.conftest import capture_main_logs

WAIVERDB_BASE = "https://waiverdb.example.com"
WAIVERDB_URL = f"{WAIVERDB_BASE}/api/v1.0"
DEFAULT_SUBJECT_TYPE = "product-build"
DEFAULT_SUBJECT = "my-bundle-container-v4.23.0.rhel9-146"
DEFAULT_PRODUCT_VERSION = "my-bundle-container-v4.23.0"
DEFAULT_TESTCASE = "ci-team.product-build.fresh-install.tier-2.test-pytest-net-gating"
DEFAULT_COMMENT = "Known tier-2 flake tracked in PROJ-99405"
_UNSET = object()


def _make_waiver(
    *,
    subject_type: str = DEFAULT_SUBJECT_TYPE,
    subject_identifier: str = DEFAULT_SUBJECT,
    product_version: str = DEFAULT_PRODUCT_VERSION,
    testcases: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "subject_type": subject_type,
        "subject_identifier": subject_identifier,
        "product_version": product_version,
        "testcases": list(testcases) if testcases is not None else [DEFAULT_TESTCASE],
    }


def _greenwave_env(**overrides: str) -> dict[str, str]:
    """Baseline env with Greenwave WaiverDB configured (bearer mode, enabled)."""
    env = _build_env(
        ENABLE_GREENWAVE="true",
        GREENWAVE_URL=WAIVERDB_URL,
        GREENWAVE_API_TOKEN="wdb-token",  # pragma: allowlist secret
    )
    env.update(overrides)
    return env


@contextmanager
def _greenwave_enabled_app():
    """Override ``get_settings`` with Greenwave enabled (bearer mode).

    ``greenwave_auth_mode`` is DB-only, so env overrides alone cannot pass
    the disabled-integration refusal that runs before the unreviewed push gate.
    """
    from rootcoz.main import app, get_settings

    settings = _make_settings()
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield settings
    finally:
        app.dependency_overrides.pop(get_settings, None)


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
    waiver: Any = _UNSET,
    subject_identifier: str | None = DEFAULT_SUBJECT,
    waiver_comment: str | None = DEFAULT_COMMENT,
    product_version: str | None = DEFAULT_PRODUCT_VERSION,
    testcase: str | None = None,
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
    if waiver is _UNSET:
        allowed_tcs: list[str]
        if testcases:
            allowed_tcs = [
                tc for tc in testcases if isinstance(tc, str) and tc.strip()
            ] or [DEFAULT_TESTCASE]
        elif testcase and testcase.strip():
            allowed_tcs = [testcase.strip()]
        else:
            allowed_tcs = [DEFAULT_TESTCASE]
        resolved_waiver: dict[str, Any] | None = _make_waiver(
            subject_identifier=subject_identifier or DEFAULT_SUBJECT,
            product_version=product_version or DEFAULT_PRODUCT_VERSION,
            testcases=allowed_tcs,
        )
    else:
        resolved_waiver = waiver
    return ExportContext(
        job_id="job-123",
        job_name=job_name,
        build_number=build_number,
        jenkins_url="https://jenkins.example.com",
        failures=failures,
        report_url=report_url,
        waiver=resolved_waiver,
        waiver_comment=waiver_comment,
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
            env = _build_env(ENABLE_GREENWAVE="true", GREENWAVE_URL=loopback)
            with patch.dict(os.environ, env, clear=True):
                settings = Settings(_env_file=None, greenwave_auth_mode="none")
            assert settings.greenwave_enabled

        remote_env = _build_env(
            ENABLE_GREENWAVE="true", GREENWAVE_URL="http://waiverdb.example.com"
        )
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

        comment = render_waiver_comment(
            ctx,
            reviewers=["\x1b[31mrev1\x1b[0m", "\x1b]0;title\x07rev2"],
            classifications=["\x1b[31mINFRASTRUCTURE\x1b[0m"],
            template="Reviewed by: {reviewed_by}. Waived by: {waived_by}. ({job_name} #{build_number}) [{classification}]",
        )
        assert (
            comment
            == "Reviewed by: rev1, rev2. Waived by: alice. (red-job #42) [INFRASTRUCTURE]"
        )
        explicit = render_waiver_comment(
            ctx,
            reviewers=["rev1"],
            classifications=["INFRASTRUCTURE"],
            explicit_comment="note \x1b[31mred\x1b[0m \x1b]0;title\x07ok",
        )
        assert (
            explicit
            == "Reviewed by: rev1.\nWaived by: alice.\nGenerated by RootCoz (AI).\nnote red ok"
        )
        for residue in ("[31m", "[0m", "]0;title", "\x1b"):
            assert residue not in job_name
            assert residue not in build_number
            assert residue not in comment
            assert residue not in explicit

    def test_render_waiver_comment_default_template_custom_and_explicit(self):
        """render_waiver_comment always renders the admin template and appends optional user text."""
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            job_name="nightly-job",
            build_number="77",
            report_url="https://rootcoz.example.com/results/job-123",
            pushed_by="alice",
        )
        # Default template with omitted/empty explicit_comment sends ONLY the admin comment
        default_rendered = render_waiver_comment(
            ctx, reviewers=["bob"], classifications=["PRODUCT BUG"]
        )
        assert (
            default_rendered
            == "Reviewed by: bob.\nWaived by: alice.\nGenerated by RootCoz (AI)."
        )
        assert (
            render_waiver_comment(
                ctx,
                reviewers=["bob"],
                classifications=["PRODUCT BUG"],
                explicit_comment="   \n\t",
            )
            == default_rendered
        )

        # Blank template falls back to DEFAULT_GREENWAVE_WAIVER_COMMENT
        blank_tpl = render_waiver_comment(
            ctx, reviewers=["bob"], classifications=["PRODUCT BUG"], template="   \n\t"
        )
        assert blank_tpl == default_rendered

        # Custom template supports all 6 placeholders & leaves unknown ones literal
        custom_template = (
            "Reviewed: {reviewed_by} | Waived: {waived_by}\n"
            "Job: {job_name} #{build_number} ({classification})\n"
            "Report: {report_url} {unknown_var} {0}"
        )
        custom = render_waiver_comment(
            ctx,
            reviewers=["bob", "carol", "bob"],
            classifications=["PRODUCT BUG", "INFRASTRUCTURE"],
            template=custom_template,
        )
        assert custom == (
            "Reviewed: bob, carol | Waived: alice\n"
            "Job: nightly-job #77 (PRODUCT BUG, INFRASTRUCTURE)\n"
            "Report: https://rootcoz.example.com/results/job-123 {unknown_var} {0}"
        )

        # Single-pass: placeholder inside a variable value is NOT re-expanded
        single_pass = render_waiver_comment(
            ctx,
            reviewers=["{waived_by}"],
            classifications=["PRODUCT BUG"],
        )
        assert (
            single_pass
            == "Reviewed by: {waived_by}.\nWaived by: alice.\nGenerated by RootCoz (AI)."
        )

        # Explicit comment is appended on a new line after the admin comment (never overwrites)
        explicit = render_waiver_comment(
            ctx,
            reviewers=["bob"],
            classifications=["PRODUCT BUG"],
            explicit_comment="  First\tline\r\nSecond line\n\n\nThird paragraph  \n",
        )
        assert (
            explicit
            == f"{default_rendered}\nFirst line\nSecond line\n\nThird paragraph"
        )

        # Custom admin template + non-empty user comment appends on a new line
        custom_with_user = render_waiver_comment(
            ctx,
            reviewers=["bob", "carol", "bob"],
            classifications=["PRODUCT BUG", "INFRASTRUCTURE"],
            template=custom_template,
            explicit_comment="Tracked in PROJ-123",
        )
        assert custom_with_user == f"{custom}\nTracked in PROJ-123"

        # Custom template that renders empty falls back to rendered default (never literal {reviewed_by})
        ctx_no_url = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            report_url="",
            pushed_by="alice",
        )
        empty_custom = render_waiver_comment(
            ctx_no_url,
            reviewers=["bob"],
            classifications=["PRODUCT BUG"],
            template="{report_url}",
        )
        assert empty_custom == default_rendered
        assert "{reviewed_by}" not in empty_custom
        assert "{waived_by}" not in empty_custom

    def test_sanitize_gating_free_text_preserves_multiline_and_urls(self):
        from rootcoz.utils import sanitize_gating_free_text

        pr_url = "https://github.com/example-org/example-tests/pull/7084"
        jira_url = "https://jira.example.com/browse/PROJ-99405"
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

    @pytest.mark.parametrize("missing_waiver", [None, {}, "not-a-dict", []])
    def test_push_rejects_missing_waiver_metadata(self, missing_waiver: Any):
        """Missing or empty context.waiver raises missing-metadata prerequisite error."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            waiver=missing_waiver,
            reviewed_by={"test_a": "alice"},
        )
        with (
            _mock_waiver_http() as calls,
            pytest.raises(
                ExporterPrerequisiteError,
                match="This job has no waiver metadata",
            ),
        ):
            _run_push(exporter, ctx)
        assert calls == []

    @pytest.mark.parametrize(
        "invalid_waiver",
        [
            {
                "subject_type": "",
                "subject_identifier": "s",
                "product_version": "p",
                "testcases": ["t"],
            },
            {
                "subject_type": "koji_build",
                "subject_identifier": "  ",
                "product_version": "p",
                "testcases": ["t"],
            },
            {
                "subject_type": "koji_build",
                "subject_identifier": "s",
                "product_version": "\u200b",
                "testcases": ["t"],
            },
            {
                "subject_type": "koji_build",
                "subject_identifier": "s",
                "product_version": "p",
                "testcases": [],
            },
            {
                "subject_type": "koji_build",
                "subject_identifier": "s",
                "product_version": "p",
                "testcases": [""],
            },
            {
                "subject_type": "koji_build",
                "subject_identifier": "s",
                "product_version": "p",
                "testcases": ["x" * 513],
            },
            {"subject_type": "secret-val-xyz", "subject_identifier": 12345},
        ],
    )
    def test_push_rejects_invalid_waiver_metadata_without_echoing_input(
        self, invalid_waiver: dict[str, Any]
    ):
        """Non-empty invalid context.waiver raises generic invalid-metadata error without echoing."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            waiver=invalid_waiver,
            reviewed_by={"test_a": "alice"},
        )
        with (
            _mock_waiver_http() as calls,
            pytest.raises(
                ExporterPrerequisiteError,
                match="This job's waiver metadata is invalid.",
            ) as exc_info,
        ):
            _run_push(exporter, ctx)
        assert calls == []
        assert "secret-val-xyz" not in str(exc_info.value)

    def test_client_kwargs_disables_redirects_and_dead_export_context_fields_removed(
        self,
    ):
        """_client_kwargs disables redirects and ExportContext drops dead fields."""
        exporter = self._make_exporter()
        assert exporter._client_kwargs()["follow_redirects"] is False
        assert not hasattr(ExportContext, "subject_identifier")
        assert not hasattr(ExportContext, "product_version")

    def test_push_rejects_unknown_testcase_not_in_waiver_metadata(self):
        """Requesting a testcase not in context.waiver['testcases'] raises 422 naming it."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            waiver=_make_waiver(testcases=["suite.tc-a", "suite.tc-b"]),
            testcases=["suite.tc-a", "suite.not-allowed"],
            reviewed_by={"test_a": "alice"},
        )
        with (
            _mock_waiver_http() as calls,
            pytest.raises(ExporterPrerequisiteError, match="suite.not-allowed"),
        ):
            _run_push(exporter, ctx)
        assert calls == []

    @pytest.mark.parametrize("blank_comment", [None, "", "   \t\n ", "\u200b\u00ad"])
    def test_push_omitted_or_blank_waiver_comment_renders_default_template(
        self, blank_comment: str | None
    ):
        """Omitted/blank waiver_comment renders greenwave_default_waiver_comment."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            reviewed_by={"test_a": "alice"},
            pushed_by="bob",
            waiver_comment=blank_comment,
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, ctx)
        assert result.success is True
        assert len(calls) == 1
        assert (
            calls[0][1]["comment"]
            == "Reviewed by: alice.\nWaived by: bob.\nGenerated by RootCoz (AI)."
        )

    def test_push_custom_server_comment_template_rendered(self):
        """Custom GREENWAVE_DEFAULT_WAIVER_COMMENT is rendered alone or with user comment appended."""
        exporter = self._make_exporter(
            GREENWAVE_DEFAULT_WAIVER_COMMENT=(
                "Reviewed by {reviewed_by}, waived by {waived_by} "
                "for {job_name} #{build_number} ({classification}) {report_url}"
            )
        )
        expected_admin = (
            "Reviewed by alice, waived by bob for ci-gating #146 "
            "(PRODUCT BUG) https://rootcoz.example.com/results/job-123"
        )
        ctx = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            job_name="ci-gating",
            build_number="146",
            reviewed_by={"test_a": "alice"},
            pushed_by="bob",
            waiver_comment=None,
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, ctx)
        assert result.success is True
        assert calls[0][1]["comment"] == expected_admin

        ctx_with_note = _make_context(
            [_failure("test_a", "PRODUCT BUG")],
            job_name="ci-gating",
            build_number="146",
            reviewed_by={"test_a": "alice"},
            pushed_by="bob",
            waiver_comment="Tracked in PROJ-123",
        )
        with _mock_waiver_http() as calls:
            result = _run_push(exporter, ctx_with_note)
        assert result.success is True
        assert calls[0][1]["comment"] == f"{expected_admin}\nTracked in PROJ-123"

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
                    waiver=_make_waiver(
                        subject_type="product-build",
                        subject_identifier=f"\u200b {DEFAULT_SUBJECT} \u00ad",
                        product_version=f" {DEFAULT_PRODUCT_VERSION} ",
                        testcases=[f" {DEFAULT_TESTCASE}\u200b"],
                    ),
                    waiver_comment=DEFAULT_COMMENT,
                    reviewed_by={"test_net": "charlie"},
                    pushed_by="charlie",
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
                "subject_type": "product-build",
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
                "Reviewed by: charlie.\nWaived by: charlie.\n"
                f"Generated by RootCoz (AI).\n{DEFAULT_COMMENT}"
            ),
        }

    @pytest.mark.parametrize(
        ("raw_comment", "expected_comment_body"),
        [
            pytest.param(
                (
                    'Known "tier-2"\n'
                    "  pipelines flake; fix in\n"
                    "  https://github.com/example-org/"
                    "example-tests/pull/7084"
                ),
                (
                    'Known "tier-2"\n'
                    "pipelines flake; fix in\n"
                    "https://github.com/example-org/"
                    "example-tests/pull/7084"
                ),
                id="charlie-pr-url-multiline",
            ),
            pytest.param(
                (
                    "Non-blocking regression tracked in\r\n"
                    "\thttps://jira.example.com/browse/PROJ-99405\n\n\n"
                    "  safe to ship for 4.23\n"
                ),
                (
                    "Non-blocking regression tracked in\n"
                    "https://jira.example.com/browse/PROJ-99405\n\n"
                    "safe to ship for 4.23"
                ),
                id="dana-jira-url-multiline",
            ),
        ],
    )
    def test_push_real_multiline_comments_preserve_urls(
        self,
        raw_comment: str,
        expected_comment_body: str,
    ):
        """Multi-line user waiver comments are appended after the admin comment with breaks and URLs preserved."""
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_gating", "PRODUCT BUG")],
                    waiver_comment=raw_comment,
                    reviewed_by={"test_gating": "charlie"},
                    pushed_by="charlie",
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
            "Reviewed by: charlie.\nWaived by: charlie.\n"
            f"Generated by RootCoz (AI).\n{expected_comment_body}"
        )

    def test_push_multi_failure_aggregates_classifications_and_reviewers(self):
        """Multiple failures produce 1 waiver with deduplicated reviewers/classifications in template."""
        exporter = self._make_exporter(
            GREENWAVE_DEFAULT_WAIVER_COMMENT=(
                "Reviewed by: {reviewed_by}. Waived by: {waived_by}. "
                "Classification: {classification}."
            )
        )
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [
                        _failure("test_a", "INFRASTRUCTURE"),
                        _failure("test_b", "PRODUCT BUG"),
                        _failure("test_c", "INFRASTRUCTURE"),
                    ],
                    waiver_comment=None,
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
            "Reviewed by: alice, bob. Waived by: alice. "
            "Classification: INFRASTRUCTURE, PRODUCT BUG."
        )

    def test_push_unclassified_fallback_and_empty_actor_fallback(self):
        """Empty classification -> UNCLASSIFIED; empty pushed_by -> rootcoz."""
        exporter = self._make_exporter(
            GREENWAVE_DEFAULT_WAIVER_COMMENT=(
                "Reviewed by: {reviewed_by}. Waived by: {waived_by}. "
                "Classification: {classification}."
            )
        )
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "")],
                    waiver_comment=None,
                    reviewed_by={"test_a": "alice"},
                    pushed_by="   ",
                ),
            )
        assert result.success is True
        assert calls[0][1]["comment"] == (
            "Reviewed by: alice. Waived by: rootcoz. Classification: UNCLASSIFIED."
        )

    def test_push_custom_subject_type_from_waiver_honored(self):
        exporter = self._make_exporter()
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    waiver=_make_waiver(subject_type="koji_build"),
                    reviewed_by={"test_a": "alice"},
                ),
            )
        assert result.success is True
        assert calls[0][1]["subject_type"] == "koji_build"
        assert result.details["details"]["subject_type"] == "koji_build"

    @pytest.mark.parametrize(
        "classification",
        ["PRODUCT BUG", "CODE ISSUE", "INFRASTRUCTURE", "CUSTOM CLASS"],
    )
    def test_push_allows_any_human_reviewed_classification(self, classification: str):
        """Human-reviewed failures of ANY classification (including PRODUCT BUG) are waivable."""
        exporter = self._make_exporter(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Reviewed by: {reviewed_by}. Classification: {classification}."
        )
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", classification)],
                    waiver_comment=None,
                    reviewed_by={"test_a": "dana"},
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
        exporter = self._make_exporter(
            GREENWAVE_DEFAULT_WAIVER_COMMENT="Classification: {classification}."
        )
        with _mock_waiver_http() as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [
                        _failure("test_a", "INFRASTRUCTURE"),
                        _failure("test_b", "PRODUCT BUG"),
                        _failure("test_c", "CODE ISSUE"),
                    ],
                    waiver_comment=None,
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
        """Any unreviewed or malformed failure blocks the waiver."""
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

    @pytest.mark.parametrize(
        (
            "failures",
            "reviewed_by",
            "pushed_by",
            "expected_reviewed_by",
            "expected_auto_count",
        ),
        [
            pytest.param(
                [_failure("test_a", "INFRASTRUCTURE")],
                {"test_a": AI_SYSTEM_USERNAME},
                "alice",
                "Auto-reviewed by RootCoz",
                1,
                id="pure-single-auto-reviewed",
            ),
            pytest.param(
                [
                    _failure("test_a", "INFRASTRUCTURE"),
                    _failure("test_b", "INFRASTRUCTURE"),
                ],
                {"test_a": AI_SYSTEM_USERNAME, "test_b": AI_SYSTEM_USERNAME},
                "alice",
                "Auto-reviewed by RootCoz",
                2,
                id="pure-multiple-auto-reviewed-deduped",
            ),
            pytest.param(
                [
                    _failure("test_a", "INFRASTRUCTURE"),
                    _failure("test_b", "INFRASTRUCTURE"),
                ],
                {"test_a": AI_SYSTEM_USERNAME, "test_b": "alice"},
                "bob",
                "alice, Auto-reviewed by RootCoz",
                1,
                id="mixed-ai-then-human",
            ),
            pytest.param(
                [
                    _failure("test_a", "INFRASTRUCTURE"),
                    _failure("test_b", "INFRASTRUCTURE"),
                ],
                {"test_a": "alice", "test_b": AI_SYSTEM_USERNAME},
                "bob",
                "alice, Auto-reviewed by RootCoz",
                1,
                id="mixed-human-then-ai",
            ),
            pytest.param(
                [_failure("test_a", "INFRASTRUCTURE")],
                {"test_a": AI_SYSTEM_USERNAME},
                AI_SYSTEM_USERNAME,
                "Auto-reviewed by RootCoz",
                1,
                id="auto-push-actor",
            ),
        ],
    )
    def test_push_and_render_comment_allow_auto_reviewed_failures(
        self,
        failures: list[dict[str, Any]],
        reviewed_by: dict[str, str],
        pushed_by: str,
        expected_reviewed_by: str,
        expected_auto_count: int,
    ):
        """Auto-reviewed failures waive cleanly with deterministic attribution and count."""
        exporter = self._make_exporter()
        ctx = _make_context(
            failures,
            reviewed_by=reviewed_by,
            pushed_by=pushed_by,
            waiver_comment=None,
        )
        expected_comment = (
            f"Reviewed by: {expected_reviewed_by}.\n"
            f"Waived by: {pushed_by}.\n"
            "Generated by RootCoz (AI)."
        )

        rendered = render_waiver_comment(
            ctx,
            reviewers=[reviewed_by[f["test_name"]] for f in failures],
            classifications=["INFRASTRUCTURE"] * len(failures),
        )
        assert rendered == expected_comment

        with _mock_waiver_http() as calls:
            result = _run_push(exporter, ctx)

        assert result.success is True
        assert result.details["waived"] == 1
        assert (
            result.details["details"]["auto_reviewed_failures"] == expected_auto_count
        )
        assert len(calls) == 1
        waiver_comment = calls[0][1]["comment"]
        assert waiver_comment == expected_comment
        assert "<reviewer>" not in waiver_comment
        assert "Reviewed by: ." not in waiver_comment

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
            (204, None, "WaiverDB returned HTTP 204"),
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

    @pytest.mark.parametrize("path", ["push", "status"])
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            pytest.param(
                {"json": {"message": "user svc is not authorized\nfor suite.tc-1"}},
                "WaiverDB returned HTTP 403: user svc is not authorized for suite.tc-1",
                id="message",
            ),
            pytest.param(
                {
                    "json": {
                        "validation_error": [
                            {"loc": ["testcase"], "msg": "field required"},
                            {"loc": ["subject", 0], "msg": "bad", "input": "raw-in"},
                            "junk",
                        ]
                    }
                },
                "WaiverDB returned HTTP 403: testcase: field required; subject.0: bad",
                id="validation-error",
            ),
            pytest.param(
                {
                    "json": {
                        "message": "Bearer gw-secret-token refused, see "  # pragma: allowlist secret
                        "https://user:pw@docs.example.com/waive?sig=abc /secret/ca.pem"  # pragma: allowlist secret
                    }
                },
                "WaiverDB returned HTTP 403: Bearer [REDACTED] refused, see "
                "https://docs.example.com/waive <ca-bundle>",
                id="secrets-are-removed",
            ),
            *[
                pytest.param(body, "WaiverDB returned HTTP 403", id=name)
                for name, body in {
                    "empty": {"content": b""},
                    "html": {"text": "<html>proxy trace</html>"},
                    "not-an-object": {"json": ["trace"]},
                    "other-json": {"json": {"trace": "internal"}},
                    "message-not-text": {"json": {"message": {"a": 1}}},
                    "blank-message": {"json": {"message": " \n "}},
                    "malformed-errors": {"json": {"validation_error": "x"}},
                    "oversized": {"json": {"message": "x" * (64 * 1024)}},
                }.items()
            ],
        ],
    )
    def test_refusal_shows_the_reason_waiverdb_gave(
        self,
        path: str,
        body: dict[str, Any],
        expected: str,
    ):
        exporter = self._make_exporter(
            GREENWAVE_API_TOKEN="gw-secret-token",  # pragma: allowlist secret
            GREENWAVE_CA_BUNDLE="/secret/ca.pem",
        )
        with (
            patch(
                "rootcoz.exporters.greenwave_auth._build_greenwave_ssl_context",
                return_value=True,
            ),
            _mock_waiver_http(handler=lambda _req: httpx.Response(403, **body)),
        ):
            if path == "status":
                with pytest.raises(RuntimeError) as exc_info:
                    asyncio.run(exporter.fetch_waiver_status(_make_waiver()))
                assert str(exc_info.value) == expected
                return
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    reviewed_by={"test_a": "alice"},
                ),
            )
        assert result.success is False
        assert result.details["errors"] == [expected]

    @pytest.mark.parametrize(
        ("password", "message", "expected"),
        [
            ("long-enough-pw", "bad long-enough-pw", ": bad [REDACTED]"),
            ("short", "bad short", ": [REDACTED]"),
            ("short", "", ""),
        ],
    )
    def test_refusal_never_shows_the_basic_password(
        self, password: str, message: str, expected: str
    ):
        exporter = self._make_exporter(
            "basic",
            GREENWAVE_BASIC_USER="svc",
            GREENWAVE_BASIC_PASSWORD=password,
        )
        with (
            _mock_waiver_http(status_code=401, response_json={"message": message}),
            pytest.raises(RuntimeError) as exc_info,
        ):
            asyncio.run(exporter.fetch_waiver_status(_make_waiver()))
        assert str(exc_info.value) == f"WaiverDB returned HTTP 401{expected}"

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
        env_overrides.setdefault(
            "GREENWAVE_DEFAULT_WAIVER_COMMENT",
            "Reviewed by: {reviewed_by}. Classification: {classification}.",
        )
        return GreenwaveExporter(_make_settings(**env_overrides))

    def test_override_to_product_bug_remains_waivable_with_override_in_comment(self):
        """INFRASTRUCTURE overridden to PRODUCT BUG is waivable and records PRODUCT BUG."""
        exporter = self._make_exporter()
        with _mock_waiver_http(response_json={"id": 200}) as calls:
            result = _run_push(
                exporter,
                _make_context(
                    [_failure("test_a", "INFRASTRUCTURE")],
                    waiver_comment=None,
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
                    waiver_comment=None,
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
                    waiver_comment=None,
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
                    waiver_comment=None,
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
                    waiver_comment=None,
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
                    waiver_comment=None,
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
                _greenwave_enabled_app(),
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
                                "job_name": "ci-net",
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
                                "job_name": "ci-net",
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
                                "job_name": "ci-net",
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
                _greenwave_enabled_app(),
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

    def test_push_endpoint_missing_waiver_metadata_returns_422_without_waiverdb_call(
        self, _init_db, temp_db_path
    ):
        """POST /push/greenwave fails closed (422) with zero HTTP calls when job has no waiver."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings()
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(settings, waiver=None) as env:
                response = client.post("/results/job-1/push/greenwave")
            assert response.status_code == 422
            assert "This job has no waiver metadata" in response.json()["detail"]
            assert env.recorded_calls == []

    def test_push_endpoint_unknown_testcase_returns_422_without_waiverdb_call(
        self, _init_db, temp_db_path
    ):
        """POST /push/greenwave rejects a testcase not in job.waiver.testcases with HTTP 422."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings()
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(settings) as env:
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params={"testcase": "suite.not-in-waiver"},
                )
            assert response.status_code == 422
            assert "suite.not-in-waiver" in response.json()["detail"]
            assert env.recorded_calls == []

    def test_push_greenwave_plumbs_and_normalizes_query_params(
        self, _init_db, temp_db_path
    ):
        """POST /push/greenwave forwards waiver, testcase, and waiver_comment params."""
        from tests.conftest import admin_login, make_app_client

        pr_url = "https://github.com/example-org/example-tests/pull/7084"
        waiver = _make_waiver()
        mock_exporter = MagicMock()
        mock_exporter.push = AsyncMock(
            return_value=ExporterResult(
                success=True,
                message="Submitted waiver to Greenwave (id=201)",
                details={
                    "pushed": 1,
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
                _greenwave_enabled_app(),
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
                mock_get.return_value = {
                    "result": {"failures": [{"test_name": "t"}]},
                    "waiver": waiver,
                }
                mock_ctx.return_value = self._context()

                resp_ok = client.post(
                    "/results/job-1/push/greenwave",
                    params={
                        "testcase": DEFAULT_TESTCASE,
                        "waiver_comment": f'Known "tier-2"\n  pipelines ({pr_url})',
                    },
                )
                assert resp_ok.status_code == 200
                kwargs = mock_ctx.call_args.kwargs
                assert kwargs["waiver"] == waiver
                assert kwargs["testcase"] == DEFAULT_TESTCASE
                assert kwargs["waiver_comment"] == (
                    f'Known "tier-2"\npipelines ({pr_url})'
                )

                resp_blank = client.post(
                    "/results/job-1/push/greenwave",
                    params={
                        "testcase": "\t  ",
                        "waiver_comment": "\n  ",
                    },
                )
                assert resp_blank.status_code == 200
                blank_kwargs = mock_ctx.call_args.kwargs
                assert blank_kwargs["testcase"] == ""
                assert blank_kwargs["waiver_comment"] == ""

                resp_omitted = client.post("/results/job-1/push/greenwave")
                assert resp_omitted.status_code == 200
                omitted_kwargs = mock_ctx.call_args.kwargs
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
        waiver: Any = _UNSET,
        failures: list[dict[str, Any]] | None = None,
        reviewed_by: dict[str, str] | None = None,
    ):
        """Patch endpoint dependencies around the real GreenwaveExporter."""
        from rootcoz.main import app, get_settings

        effective_waiver = _make_waiver() if waiver is _UNSET else waiver
        effective_failures = (
            failures if failures is not None else [_failure("test_a", "PRODUCT BUG")]
        )
        effective_reviewed_by = (
            reviewed_by if reviewed_by is not None else {"test_a": "reviewer"}
        )

        async def _fake_context(**kwargs: Any) -> ExportContext:
            return _make_context(
                kwargs["result_data"]["failures"],
                job_name=job_name,
                build_number=build_number,
                waiver=kwargs.get("waiver"),
                waiver_comment=kwargs.get("waiver_comment"),
                testcase=kwargs.get("testcase"),
                testcases=kwargs.get("testcases"),
                reviewed_by=effective_reviewed_by,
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
                        "result": {"failures": effective_failures},
                        "waiver": effective_waiver,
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

    @pytest.mark.parametrize("blank_tc", ["", "   ", "\u200b"])
    def test_push_endpoint_explicit_blank_testcase_returns_422_without_http(
        self, _init_db, temp_db_path, blank_tc: str
    ):
        """Passing explicit blank testcase returns 422 with zero WaiverDB HTTP calls."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings()
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(settings) as env:
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params={"testcase": blank_tc},
                )
            assert response.status_code == 422
            assert "testcase" in response.json()["detail"]
            assert env.recorded_calls == []

    @pytest.mark.parametrize("blank_comment", ["", "   ", "\u200b"])
    def test_push_endpoint_blank_waiver_comment_uses_default_comment(
        self, _init_db, temp_db_path, blank_comment: str
    ):
        """Blank/whitespace/invisible waiver_comment renders default WaiverDB comment."""
        from tests.conftest import admin_login, make_app_client

        settings = _make_settings()
        for client in make_app_client(temp_db_path):
            admin_login(client)
            with self._patch_live_greenwave_endpoint(
                settings,
                status_code=201,
                response_json={"id": 401},
            ) as env:
                response = client.post(
                    "/results/job-1/push/greenwave",
                    params={"waiver_comment": blank_comment},
                )
            assert response.status_code == 200
            assert response.json()["waived"] == 1
            assert len(env.recorded_calls) == 1
            _, payload = env.recorded_calls[0]
            assert (
                payload["comment"]
                == "Reviewed by: reviewer.\nWaived by: admin.\nGenerated by RootCoz (AI)."
            )

    def test_push_endpoint_post_validation_refusal_audits_resolved_fields(
        self, _init_db, temp_db_path
    ):
        """Post-validation refusals (SSO 401 & ReviewersUnavailable 503) audit resolved fields."""
        from rootcoz.auth.sso import tokens as auth_sso_tokens
        from rootcoz.main import app, get_settings
        from tests.conftest import admin_login, make_app_client

        sso_settings = _sso_settings()
        bearer_settings = _make_settings()
        waiver = _make_waiver(
            subject_type="product-build",
            subject_identifier="nvr-4.23.0-99",
            product_version="my-product-4.23.0",
            testcases=["ci-team.ci-net"],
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
                    waiver=waiver,
                ) as env,
            ):
                resp_401 = client.post(
                    "/results/job-1/push/greenwave",
                    params={"waiver_comment": "secret waiver note"},
                )
            assert resp_401.status_code == 401
            assert env.recorded_calls == []
            calls = _export_push_audit_calls(mock_audit)
            assert len(calls) == 1
            assert calls[0].kwargs["outcome"] == "denied"
            details_401 = calls[0].kwargs["details"]
            assert details_401["subject_type"] == "product-build"
            assert details_401["subject_identifier"] == "nvr-4.23.0-99"
            assert details_401["testcase"] == "ci-team.ci-net"
            assert details_401["product_version"] == "my-product-4.23.0"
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
                                "job_name": "ci-net",
                                "build_number": 99,
                                "failures": [_failure("test_a", "PRODUCT BUG")],
                            },
                            "waiver": waiver,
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
                        return_value={"team": "ci-team", "version": "4.23.0"},
                    ),
                    patch(
                        "rootcoz.main.storage.get_reviews_for_job",
                        new_callable=AsyncMock,
                        side_effect=RuntimeError("reviews DB down"),
                    ),
                    _mock_waiver_http() as recorded_calls_503,
                ):
                    resp_503 = client.post(
                        "/results/job-1/push/greenwave",
                        params={"waiver_comment": "secret waiver note"},
                    )
            finally:
                app.dependency_overrides.pop(get_settings, None)
            assert resp_503.status_code == 503
            assert recorded_calls_503 == []
            calls_503 = _export_push_audit_calls(mock_audit_503)
            assert len(calls_503) == 1
            assert calls_503[0].kwargs["outcome"] == "failure"
            details_503 = calls_503[0].kwargs["details"]
            assert details_503["subject_type"] == "product-build"
            assert details_503["subject_identifier"] == "nvr-4.23.0-99"
            assert details_503["testcase"] == "ci-team.ci-net"
            assert details_503["product_version"] == "my-product-4.23.0"
            assert details_503["reason"] == "service_unavailable"
            assert "waiver_comment" not in details_503
            assert "secret waiver note" not in json.dumps(details_503)

    def test_push_greenwave_audit_on_success_error_and_refusals(
        self, _init_db, temp_db_path
    ):
        """export.push audit logs gating identifiers and never waiver_comment."""
        from tests.conftest import admin_login, make_app_client

        private_comment = "private waiver justification text"
        full_params = {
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
                assert ok_details["subject_type"] == DEFAULT_SUBJECT_TYPE
                assert ok_details["subject_identifier"] == DEFAULT_SUBJECT
                assert ok_details["testcase"] == DEFAULT_TESTCASE
                assert ok_details["product_version"] == DEFAULT_PRODUCT_VERSION
                assert ok_details["waived"] == 1
                assert ok_details["waiver_ids"] == [201]
                assert "auto_reviewed_failures" not in ok_details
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
                assert err_details["subject_type"] == DEFAULT_SUBJECT_TYPE
                assert err_details["subject_identifier"] == DEFAULT_SUBJECT
                assert err_details["testcase"] == DEFAULT_TESTCASE
                assert err_details["product_version"] == DEFAULT_PRODUCT_VERSION
                assert err_details["waived"] == 0
                assert "waiver_comment" not in err_details
                assert private_comment not in json.dumps(err_details)

                # 3. Early refusal: 422 unknown testcase.
                with self._patch_live_greenwave_endpoint(settings):
                    resp_422 = client.post(
                        "/results/job-1/push/greenwave",
                        params={
                            "testcase": "unknown.tc",
                            "waiver_comment": private_comment,
                        },
                    )
                assert resp_422.status_code == 422
                calls = _export_push_audit_calls(mock_audit)
                assert len(calls) == 3
                assert calls[2].kwargs["outcome"] == "failure"
                refused_422 = calls[2].kwargs["details"]
                assert refused_422["subject_type"] == DEFAULT_SUBJECT_TYPE
                assert refused_422["subject_identifier"] == DEFAULT_SUBJECT
                assert refused_422["testcase"] == "unknown.tc"
                assert refused_422["product_version"] == DEFAULT_PRODUCT_VERSION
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
                assert refused_409["subject_type"] == DEFAULT_SUBJECT_TYPE
                assert refused_409["subject_identifier"] == DEFAULT_SUBJECT
                assert refused_409["testcase"] == DEFAULT_TESTCASE
                assert refused_409["product_version"] == DEFAULT_PRODUCT_VERSION
                assert "waiver_comment" not in refused_409
                assert private_comment not in json.dumps(refused_409)

                # 5. Successful push waiving auto-reviewed failures audits the count and never waiver_comment.
                with self._patch_live_greenwave_endpoint(
                    settings,
                    status_code=201,
                    response_json={"id": 205},
                    failures=[
                        _failure("test_a", "PRODUCT BUG"),
                        _failure("test_b", "INFRASTRUCTURE"),
                    ],
                    reviewed_by={"test_a": AI_SYSTEM_USERNAME, "test_b": "alice"},
                ):
                    resp_ai = client.post(
                        "/results/job-1/push/greenwave", params=full_params
                    )
                assert resp_ai.status_code == 200
                assert resp_ai.json()["waived"] == 1
                calls = _export_push_audit_calls(mock_audit)
                assert len(calls) == 5
                assert calls[4].kwargs["outcome"] == "success"
                ai_details = calls[4].kwargs["details"]
                assert ai_details["auto_reviewed_failures"] == 1
                assert ai_details["waiver_ids"] == [205]
                assert "waiver_comment" not in ai_details
                assert private_comment not in json.dumps(ai_details)

    def test_push_greenwave_strips_url_userinfo_in_waiverdb_and_audit_including_409_refusal(
        self, _init_db, temp_db_path
    ):
        """Gating identifiers with URL userinfo are stripped in WaiverDB and audit (including 409)."""
        from tests.conftest import admin_login, make_app_client

        waiver = _make_waiver(
            subject_identifier="https://u1:p1@subj.example/build-1",  # pragma: allowlist secret
            testcases=[
                "ht\u200btps://u2:p2@tc.example/case-1",  # pragma: allowlist secret
            ],
            product_version="https://u3:p3@pv.example/v1",  # pragma: allowlist secret
        )
        params = {
            "testcase": (
                "ht\u200btps://u2:p2@tc.example/case-1"  # pragma: allowlist secret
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
                    settings, status_code=201, response_json={"id": 401}, waiver=waiver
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
                assert payload["comment"] == (
                    "Reviewed by: reviewer.\nWaived by: admin.\n"
                    "Generated by RootCoz (AI).\nSee https://tracker.example/1"
                )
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
                with self._patch_live_greenwave_endpoint(
                    settings, waiver=waiver
                ) as env:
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
                _greenwave_enabled_app(),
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
                _greenwave_enabled_app(),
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
                _greenwave_enabled_app(),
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
                "subject_type": DEFAULT_SUBJECT_TYPE,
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
            (["suite.tc-a", "suite.unknown"], "suite.unknown"),
            ([f"suite.tc-{i}" for i in range(51)], "50"),
            (["suite.tc-a"] * 51, "50"),
        ],
    )
    def test_multi_testcase_validation_fails_closed_before_http(
        self, bad_testcases: list[str], expected_snippet: str
    ):
        """Empty list, blank entries, unknown testcase, and >50 cap raise 422 before HTTP."""
        exporter = self._make_exporter()
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            waiver=_make_waiver(testcases=["suite.tc-a", "suite.tc-b"]),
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
        fifty = [f"suite.tc-{i}" for i in range(MAX_GREENWAVE_TESTCASES)]
        ctx = _make_context(
            [_failure("test_a", "INFRASTRUCTURE")],
            waiver=_make_waiver(testcases=fifty),
            testcase=None,
            testcases=fifty,
        )
        (
            resolved_subject_type,
            resolved_subject,
            resolved_testcases,
            resolved_pv,
            _,
        ) = GreenwaveExporter.validate_push_fields(ctx, settings=_make_settings())
        assert resolved_subject_type == DEFAULT_SUBJECT_TYPE
        assert resolved_subject == DEFAULT_SUBJECT
        assert resolved_testcases == fifty
        assert resolved_pv == DEFAULT_PRODUCT_VERSION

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


class TestFetchWaiverStatus:
    """Tests for GreenwaveExporter.fetch_waiver_status."""

    @staticmethod
    def _make_exporter() -> GreenwaveExporter:
        return GreenwaveExporter(_make_settings())

    def test_resolves_waived_unwaived_and_un_waived_preserving_order(self):
        exporter = self._make_exporter()
        waiver = _make_waiver(
            testcases=["suite.tc-waived", "suite.tc-unwaived", "suite.tc-un_waived"]
        )
        seen_urls: list[str] = []
        seen_auth: list[str] = []
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            seen_auth.append(request.headers.get("Authorization", ""))
            return httpx.Response(
                200,
                json={
                    "data": [
                        # Mismatched subject_identifier must be ignored
                        {
                            "id": 999,
                            "testcase": "suite.tc-unwaived",
                            "subject_type": DEFAULT_SUBJECT_TYPE,
                            "subject_identifier": "other-build-9.9",
                            "product_version": DEFAULT_PRODUCT_VERSION,
                            "waived": True,
                            "username": "mallory",
                            "timestamp": "2026-04-12T00:00:00",
                            "comment": "wrong build",
                        },
                        # Older waiver + newer waiver on same testcase -> newer wins
                        {
                            "id": 10,
                            "testcase": "suite.tc-waived",
                            "subject_type": DEFAULT_SUBJECT_TYPE,
                            "subject_identifier": DEFAULT_SUBJECT,
                            "product_version": DEFAULT_PRODUCT_VERSION,
                            "waived": True,
                            "username": "old-user",
                            "timestamp": "2026-04-10T10:00:00",
                            "comment": "old",
                        },
                        {
                            "id": 11,
                            "testcase": "suite.tc-waived",
                            "subject_type": DEFAULT_SUBJECT_TYPE,
                            "subject_identifier": DEFAULT_SUBJECT,
                            "product_version": DEFAULT_PRODUCT_VERSION,
                            "waived": True,
                            "username": "alice",
                            "timestamp": "2026-04-10T10:00:00",
                            "comment": "newer id tie-breaker",
                        },
                        # Older waived=True superseded by newer waived=False
                        {
                            "id": 20,
                            "testcase": "suite.tc-un_waived",
                            "subject_type": DEFAULT_SUBJECT_TYPE,
                            "subject_identifier": DEFAULT_SUBJECT,
                            "product_version": DEFAULT_PRODUCT_VERSION,
                            "waived": True,
                            "username": "alice",
                            "timestamp": "2026-04-10T10:00:00",
                            "comment": "initial waive",
                        },
                        {
                            "id": 21,
                            "testcase": "suite.tc-un_waived",
                            "subject_type": DEFAULT_SUBJECT_TYPE,
                            "subject_identifier": DEFAULT_SUBJECT,
                            "product_version": DEFAULT_PRODUCT_VERSION,
                            "waived": False,
                            "username": "bob",
                            "timestamp": "2026-04-10T11:00:00",
                            "comment": "revoked",
                        },
                    ],
                    "next": None,
                },
            )

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(**kwargs)

        with patch("rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory):
            statuses = asyncio.run(exporter.fetch_waiver_status(waiver))

        assert len(seen_urls) == 1
        assert f"{WAIVERDB_URL}/waivers/" in seen_urls[0]
        assert "limit=100" in seen_urls[0]
        assert seen_auth == ["Bearer wdb-token"]
        assert statuses == [
            {
                "testcase": "suite.tc-waived",
                "waived": True,
                "waiver_id": 11,
                "username": "alice",
                "timestamp": "2026-04-10T10:00:00",
                "comment": "newer id tie-breaker",
            },
            {
                "testcase": "suite.tc-unwaived",
                "waived": False,
                "waiver_id": None,
                "username": None,
                "timestamp": None,
                "comment": None,
            },
            {
                "testcase": "suite.tc-un_waived",
                "waived": False,
                "waiver_id": None,
                "username": None,
                "timestamp": None,
                "comment": None,
            },
        ]

    def test_follows_same_origin_pagination_up_to_5_pages_and_ignores_cross_origin(
        self,
    ):
        exporter = self._make_exporter()
        waiver = _make_waiver(testcases=["suite.tc-p2", "suite.tc-p6"])
        requested: list[str] = []
        real_client = httpx.AsyncClient

        # Test 1: same-origin pagination capped at 5 pages
        def multi_page_handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            page_num = len(requested)
            data = []
            if page_num == 2:
                data.append(
                    {
                        "id": 202,
                        "testcase": "suite.tc-p2",
                        "subject_identifier": DEFAULT_SUBJECT,
                        "waived": True,
                        "username": "alice",
                        "timestamp": "2026-04-10T12:00:00",
                        "comment": "on page 2",
                    }
                )
            if page_num == 6:
                data.append(
                    {
                        "id": 606,
                        "testcase": "suite.tc-p6",
                        "subject_identifier": DEFAULT_SUBJECT,
                        "waived": True,
                        "username": "bob",
                        "timestamp": "2026-04-10T12:00:00",
                        "comment": "should not be reached",
                    }
                )
            return httpx.Response(
                200,
                json={
                    "data": data,
                    "next": f"{WAIVERDB_URL}/waivers/?page={page_num + 1}&limit=100",
                },
            )

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(multi_page_handler)
            return real_client(**kwargs)

        with patch("rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory):
            statuses = asyncio.run(exporter.fetch_waiver_status(waiver))

        assert len(requested) == 5
        assert statuses[0]["waived"] is True
        assert statuses[0]["waiver_id"] == 202
        assert statuses[1]["waived"] is False

        # Test 2: cross-origin `next` URL is NOT followed (SSRF protection)
        requested.clear()

        def cross_origin_handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "next": "https://evil.example.org/api/v1.0/waivers/?page=2",
                },
            )

        def factory_cross(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(cross_origin_handler)
            return real_client(**kwargs)

        with patch(
            "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory_cross
        ):
            statuses_cross = asyncio.run(exporter.fetch_waiver_status(waiver))

        assert len(requested) == 1
        assert all(not item["waived"] for item in statuses_cross)

    def test_waiverdb_http_and_transport_errors_raise_sanitized_runtime_error(self):
        exporter = self._make_exporter()
        waiver = _make_waiver(testcases=["suite.tc-1"])
        real_client = httpx.AsyncClient

        def http_503(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="secret upstream trace", request=request)

        def factory_503(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(http_503)
            return real_client(**kwargs)

        with (
            patch(
                "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory_503
            ),
            pytest.raises(RuntimeError, match="HTTP 503") as exc_info,
        ):
            asyncio.run(exporter.fetch_waiver_status(waiver))
        assert "secret upstream trace" not in str(exc_info.value)

        leaked_pw = "gw-secret-pass"  # pragma: allowlist secret
        bad_url = "https://" + "user:" + leaked_pw + "@waiverdb.example.com/api"

        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(
                f"connect failed {bad_url}",
                request=request,
            )

        def factory_boom(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(boom)
            return real_client(**kwargs)

        with (
            patch(
                "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory_boom
            ),
            pytest.raises(RuntimeError, match="Failed to query WaiverDB") as exc_info2,
        ):
            asyncio.run(exporter.fetch_waiver_status(waiver))
        assert leaked_pw not in str(exc_info2.value)

    def test_invalid_waiver_metadata_raises_prerequisite_error(self):
        exporter = self._make_exporter()
        with pytest.raises(ExporterPrerequisiteError, match="no waiver metadata"):
            asyncio.run(exporter.fetch_waiver_status({}))
        with pytest.raises(
            ExporterPrerequisiteError, match="waiver metadata is invalid"
        ):
            asyncio.run(exporter.fetch_waiver_status({"subject_type": "koji_build"}))

    def test_is_allowed_waiver_page_url_hardening(self):
        from rootcoz.exporters.greenwave_exporter import _is_allowed_waiver_page_url

        base = "https://waiverdb.example.com/api/v1.0/waivers/"
        assert _is_allowed_waiver_page_url(
            base, "https://waiverdb.example.com/api/v1.0/waivers/?page=2"
        )
        assert _is_allowed_waiver_page_url(
            base, "https://waiverdb.example.com:443/api/v1.0/waivers?page=2"
        )
        for bad in (
            "",
            "https://evil.example.com/api/v1.0/waivers/?page=2",
            "http://waiverdb.example.com/api/v1.0/waivers/?page=2",
            "https://waiverdb.example.com:8443/api/v1.0/waivers/?page=2",
            "https://user:pass@waiverdb.example.com/api/v1.0/waivers/?page=2",  # pragma: allowlist secret
            "https://waiverdb.example.com/sibling-app/secrets?page=2",
            "https://waiverdb.example.com/api/v1.0/waivers/../admin?page=2",
            "https://waiverdb.example.com/api/v1.0/waivers/123",
            "https://waiverdb.example.com/api/v1.0/waivers/?page=2\r\nX: 1",
            " https://waiverdb.example.com/api/v1.0/waivers/?page=2",
            "https://[bad-ipv6/api/v1.0/waivers/?page=2",
            "/api/v1.0/waivers/?page=2",
        ):
            assert not _is_allowed_waiver_page_url(base, bad), f"should reject {bad!r}"

    def test_ignores_same_origin_sibling_path_next_url(self):
        exporter = self._make_exporter()
        waiver = _make_waiver(testcases=["suite.tc-1"])
        requested: list[str] = []
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "next": "https://waiverdb.example.com/sibling-app/internal",
                },
            )

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(**kwargs)

        with patch("rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory):
            statuses = asyncio.run(exporter.fetch_waiver_status(waiver))
        assert len(requested) == 1
        assert statuses[0]["waived"] is False

    def test_rejects_oversized_response_by_header_and_body(self):
        from rootcoz.exporters import greenwave_exporter as gw_mod

        exporter = self._make_exporter()
        waiver = _make_waiver(testcases=["suite.tc-1"])
        real_client = httpx.AsyncClient

        def big_header(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(gw_mod._MAX_WAIVER_STATUS_PAGE_BYTES + 1)
                },
                content=b"{}",
            )

        def factory_hdr(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(big_header)
            return real_client(**kwargs)

        with (
            patch(
                "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory_hdr
            ),
            pytest.raises(RuntimeError, match="maximum allowed size"),
        ):
            asyncio.run(exporter.fetch_waiver_status(waiver))

        def big_body(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b'{"data":[]}' + b" " * 128)

        def factory_body(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(big_body)
            return real_client(**kwargs)

        with (
            patch.object(gw_mod, "_MAX_WAIVER_STATUS_PAGE_BYTES", 64),
            patch(
                "rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory_body
            ),
            pytest.raises(RuntimeError, match="maximum allowed size"),
        ):
            asyncio.run(exporter.fetch_waiver_status(waiver))

    def test_requires_subject_identifier_keeps_product_version_leniency_and_sanitizes_fields(
        self,
    ):
        exporter = self._make_exporter()
        waiver = _make_waiver(testcases=["suite.tc-missing-subj", "suite.tc-ok"])
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": [
                        # Missing subject_identifier MUST NOT match
                        {
                            "id": 10,
                            "testcase": "suite.tc-missing-subj",
                            "subject_type": DEFAULT_SUBJECT_TYPE,
                            "product_version": DEFAULT_PRODUCT_VERSION,
                            "waived": True,
                            "username": "mallory",
                            "timestamp": "2026-04-10T10:00:00",
                            "comment": "missing subject_identifier",
                        },
                        # None subject_identifier MUST NOT match
                        {
                            "id": 11,
                            "testcase": "suite.tc-missing-subj",
                            "subject_type": DEFAULT_SUBJECT_TYPE,
                            "subject_identifier": None,
                            "product_version": DEFAULT_PRODUCT_VERSION,
                            "waived": True,
                            "username": "mallory",
                            "timestamp": "2026-04-10T11:00:00",
                            "comment": "none subject_identifier",
                        },
                        # Absent product_version IS leniently accepted; upstream fields sanitized
                        {
                            "id": True,  # bool is NOT a valid waiver_id -> None
                            "testcase": "suite.tc-ok",
                            "subject_type": DEFAULT_SUBJECT_TYPE,
                            "subject_identifier": DEFAULT_SUBJECT,
                            "waived": True,
                            "username": "\x1b[31malice\x1b[0m\n",
                            "timestamp": " 2026-04-10T12:00:00\r\n",
                            "comment": "Line1\nSee https://u:pw@host.example/x\x1b[31m!",  # pragma: allowlist secret
                        },
                    ],
                    "next": None,
                },
            )

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(**kwargs)

        with patch("rootcoz.exporters.greenwave_exporter.httpx.AsyncClient", factory):
            statuses = asyncio.run(exporter.fetch_waiver_status(waiver))

        assert statuses == [
            {
                "testcase": "suite.tc-missing-subj",
                "waived": False,
                "waiver_id": None,
                "username": None,
                "timestamp": None,
                "comment": None,
            },
            {
                "testcase": "suite.tc-ok",
                "waived": True,
                "waiver_id": None,
                "username": "alice",
                "timestamp": "2026-04-10T12:00:00",
                "comment": "Line1\nSee https://host.example/x!",
            },
        ]
