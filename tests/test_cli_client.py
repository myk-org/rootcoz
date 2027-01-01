"""Tests for the rootcoz CLI HTTP client."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import stat
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest

from rootcoz.cli import client as client_mod
from rootcoz.cli.client import RootCozClient, RootCozError
from tests.conftest import CLI_TEST_BASE_URL as BASE_URL
from tests.conftest import make_test_client as _make_client

#: Tracker-credential keys no CLI request body may carry (server reads account token).
_CREDENTIAL_KEYS = {
    "github_token",
    "gitlab_token",
    "jira_token",
    "jira_email",
    "jira_sa_token",
}
_SAME = object()
_OK: dict[str, Any] = {"ok": True}
_TEST_KEY = "not-a-real-key"  # pragma: allowlist secret


def _c(
    method: str,
    http: str,
    path: str,
    args: tuple[Any, ...] = (),
    kw: dict[str, Any] | None = None,
    *,
    q: list[tuple[str, str]] | None = None,
    body: dict[str, Any] | None = None,
    status: int = 200,
    resp: Any = _OK,
    ret: Any = _SAME,
) -> tuple[Any, ...]:
    """Build one row for the parametrized HTTP endpoint contract table."""
    return (method, args, kw or {}, http, path, q, body, status, resp, ret)


def _opt(
    method: str,
    path: str,
    kw: dict[str, Any] | None = None,
    args: tuple[Any, ...] = (),
    *,
    q: list[tuple[str, str]] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[Any, ...]:
    """Build one row for optional-field omission and repeatable-param contracts."""
    return (method, args, kw or {}, path, q or [], body)


# ---------------------------------------------------------------------------
# Client configuration, auth headers, transport & error handling
# ---------------------------------------------------------------------------


class TestClientConfigAndTransport:
    @pytest.mark.parametrize(
        ("status_code", "detail", "subs"),
        [
            (404, "Job not found", ("404", "Job not found")),
            (500, "", ("500",)),
            (0, "timed out", ("Connection error", "timed out")),
        ],
    )
    def test_rootcoz_error_formatting(
        self, status_code: int, detail: str, subs: tuple[str, ...]
    ) -> None:
        err = RootCozError(status_code=status_code, detail=detail)
        assert (err.status_code, err.detail) == (status_code, detail)
        for sub in subs:
            assert sub in str(err)

    @pytest.mark.parametrize(
        ("kwargs", "verify", "timeout"),
        [
            ({}, True, 30.0),
            ({"verify_ssl": False, "timeout": 12.5}, False, 12.5),
            ({"verify_ssl": True}, True, 30.0),
        ],
    )
    def test_client_init_ssl_timeout_and_base_url(
        self, kwargs: dict[str, Any], verify: bool, timeout: float
    ) -> None:
        with patch("rootcoz.cli.client.httpx.Client") as mock_httpx:
            client = RootCozClient(server_url=f"{BASE_URL}/", **kwargs)
            assert client.server_url == BASE_URL
            _, ck = mock_httpx.call_args
            assert (ck["base_url"], ck["verify"], ck["timeout"]) == (
                BASE_URL,
                verify,
                timeout,
            )

    @pytest.mark.parametrize(
        ("username", "api_key", "auth", "cookie"),
        [
            ("", _TEST_KEY, f"Bearer {_TEST_KEY}", None),
            ("", "", "", None),
            ("testuser", "", "", "rootcoz_username=testuser"),
            ("alice", _TEST_KEY, f"Bearer {_TEST_KEY}", "rootcoz_username=alice"),
        ],
    )
    def test_auth_headers_and_username_cookie(
        self, username: str, api_key: str, auth: str, cookie: str | None
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers.get("authorization", "") == auth
            got_cookie = request.headers.get("cookie", "")
            assert (cookie in got_cookie) if cookie else (not got_cookie)
            return httpx.Response(200, json={"status": "ok"})

        _make_client(handler, username=username, api_key=api_key).auth_me()

    @pytest.mark.parametrize(
        ("status", "resp_kw", "detail_sub"),
        [
            (400, {"json": {"detail": "Bad input"}}, "Bad input"),
            (401, {"json": {"detail": "Invalid credentials"}}, "Invalid credentials"),
            (
                403,
                {"json": {"detail": "Admin access required"}},
                "Admin access required",
            ),
            (404, {"json": {"detail": "Job not found"}}, "Job not found"),
            (500, {"json": {"detail": "storage exploded"}}, "storage exploded"),
            (502, {"json": {"error": "upstream"}}, "upstream"),
            (503, {"text": "plain gateway error"}, "plain gateway error"),
        ],
    )
    def test_http_error_status_and_detail_extraction(
        self, status: int, resp_kw: dict[str, Any], detail_sub: str
    ) -> None:
        client = _make_client(lambda _: httpx.Response(status, **resp_kw))
        with pytest.raises(RootCozError) as exc_info:
            client.get_result("job-1")
        assert exc_info.value.status_code == status
        assert detail_sub in exc_info.value.detail

    def test_non_json_200_sanitizes_control_chars_and_bounds_preview(self) -> None:
        raw = "\x1b" + ("x" * 600) + "\x07"
        with pytest.raises(RootCozError) as exc_info:
            _make_client(lambda _: httpx.Response(200, text=raw)).version()
        err = exc_info.value
        assert err.status_code == 200
        assert "\x1b" not in err.detail and "\x07" not in err.detail
        assert "... (600 chars total)" in err.detail

    @pytest.mark.parametrize(
        ("exc_factory", "expected_sub"),
        [
            (lambda req: httpx.ConnectError("refused", request=req), "cannot connect"),
            (lambda req: httpx.ReadTimeout("slow", request=req), "timed out"),
        ],
    )
    def test_transport_errors_wrap_as_rootcoz_error(
        self, exc_factory: Any, expected_sub: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise exc_factory(request)

        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).health()
        assert exc_info.value.status_code == 0
        assert expected_sub in exc_info.value.detail.lower()

    def test_malformed_url_raises_rootcoz_error(self) -> None:
        with pytest.raises(RootCozError) as exc_info:
            RootCozClient(server_url="not-a-valid-url").health()
        assert exc_info.value.status_code == 0

    @pytest.mark.parametrize(
        ("api_status", "fallback_body", "expected_paths", "expected_ret"),
        [
            (200, None, ["/api/health"], {"status": "healthy"}),
            (503, None, ["/api/health"], {"status": "unhealthy"}),
            (
                404,
                {"status": "legacy"},
                ["/api/health", "/health"],
                {"status": "legacy"},
            ),
        ],
    )
    def test_health_accepts_200_503_and_falls_back_on_404(
        self,
        api_status: int,
        fallback_body: dict[str, Any] | None,
        expected_paths: list[str],
        expected_ret: dict[str, Any],
    ) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            seen.append(request.url.path)
            if request.url.path == "/api/health":
                if api_status == 404:
                    return httpx.Response(404, json={"detail": "Not Found"})
                return httpx.Response(api_status, json=expected_ret)
            return httpx.Response(200, json=fallback_body)

        assert _make_client(handler).health() == expected_ret
        assert seen == expected_paths

    @pytest.mark.parametrize(
        ("method", "expected_path"),
        [
            ("get_result", "/results/queued-job"),
            ("get_full_result", "/api/results/queued-job/full"),
        ],
    )
    def test_in_progress_202_accepted_for_results(
        self, method: str, expected_path: str
    ) -> None:
        sample = {"job_id": "queued-job", "status": "running"}

        def handler(request: httpx.Request) -> httpx.Response:
            assert (request.method, request.url.path) == ("GET", expected_path)
            return httpx.Response(202, json=sample)

        assert getattr(_make_client(handler), method)("queued-job") == sample


# ---------------------------------------------------------------------------
# Parametrized HTTP contract tables (all thin RootCozClient endpoints)
# ---------------------------------------------------------------------------

_ENDPOINT_CONTRACTS: list[tuple[Any, ...]] = [
    # -- Health, version, capabilities, releases, misc --
    _c("version", "GET", "/api/version", resp={"version": "4.5.0"}),
    _c("capabilities", "GET", "/api/capabilities"),
    _c("get_latest_release", "GET", "/api/releases/latest"),
    _c("get_default_server_settings", "GET", "/api/default-server-settings"),
    _c("list_exporters", "GET", "/api/exporters", resp=[{"name": "reportportal"}]),
    _c("get_active_count", "GET", "/api/dashboard/active-count"),
    _c("get_filter_facets", "GET", "/api/filters/facets"),
    # -- Auth & SSO --
    _c("register", "POST", "/api/auth/register", ("u1",), body={"username": "u1"}),
    _c(
        "login",
        "POST",
        "/api/auth/login",
        ("admin", _TEST_KEY),
        body={"username": "admin", "api_key": _TEST_KEY},
    ),
    _c("rotate_key", "POST", "/api/auth/rotate-key"),
    _c("logout", "POST", "/api/auth/logout"),
    _c("auth_me", "GET", "/api/auth/me"),
    _c("user_identities", "GET", "/api/user/identities"),
    _c("delete_user_identity", "DELETE", "/api/user/identities/github", ("github",)),
    _c("admin_user_identities", "GET", "/api/admin/users/alice/identities", ("alice",)),
    _c(
        "admin_delete_user_identity",
        "DELETE",
        "/api/admin/users/alice/identities/google",
        ("alice", "google"),
    ),
    _c("sso_providers", "GET", "/api/auth/sso/providers"),
    _c("sso_device_start", "POST", "/api/auth/sso/device/start", body={}),
    _c(
        "sso_device_start",
        "POST",
        "/api/auth/sso/device/start",
        kw={"provider": "google", "client_name": "laptop"},
        body={"provider": "google", "client_name": "laptop"},
    ),
    _c(
        "sso_device_poll",
        "POST",
        "/api/auth/sso/device/poll",
        ("dc",),
        body={"device_code": "dc"},
    ),
    _c(
        "sso_device_approve_info",
        "POST",
        "/api/auth/sso/device/approve/lookup",
        ("ABCD-EFGH",),
        body={"user_code": "ABCD-EFGH"},
    ),
    _c(
        "sso_device_approve",
        "POST",
        "/api/auth/sso/device/approve",
        ("ABCD-EFGH",),
        body={"user_code": "ABCD-EFGH"},
    ),
    # -- AI credentials & models --
    _c("list_ai_credentials", "GET", "/api/user/ai-credentials"),
    _c(
        "set_ai_credential",
        "PUT",
        "/api/user/ai-credentials/openai",
        ("openai", _TEST_KEY, "gpt-5"),
        body={"api_key": _TEST_KEY, "model": "gpt-5"},
    ),
    _c(
        "delete_ai_credential", "DELETE", "/api/user/ai-credentials/openai", ("openai",)
    ),
    _c("list_ai_models", "GET", "/api/ai-models"),
    _c(
        "list_ai_models",
        "GET",
        "/api/ai-models",
        kw={"provider": "claude"},
        q=[("provider", "claude")],
    ),
    _c("refresh_ai_models", "POST", "/api/admin/ai-models/refresh"),
    # -- Admin users, server providers, free models --
    _c("admin_list_users", "GET", "/api/admin/users"),
    _c(
        "admin_create_user",
        "POST",
        "/api/admin/users/create",
        ("u1", "admin"),
        body={
            "username": "u1",
            "role": "admin",
            "can_view_reports": False,
            "can_use_server_providers": False,
        },
    ),
    _c(
        "admin_create_user",
        "POST",
        "/api/admin/users/create",
        ("u2", "reviewer"),
        {"can_view_reports": True, "can_use_server_providers": True},
        body={
            "username": "u2",
            "role": "reviewer",
            "can_view_reports": True,
            "can_use_server_providers": True,
        },
    ),
    _c(
        "admin_set_can_view_reports",
        "PUT",
        "/api/admin/users/alice/can-view-reports",
        ("alice", True),
        body={"can_view_reports": True},
    ),
    _c(
        "admin_set_can_use_server_providers",
        "PUT",
        "/api/admin/users/alice/can-use-server-providers",
        ("alice", True),
        body={"can_use_server_providers": True},
    ),
    _c("admin_delete_user", "DELETE", "/api/admin/users/old", ("old",)),
    _c("admin_rotate_key", "POST", "/api/admin/users/u1/rotate-key", ("u1",)),
    _c("admin_unlock_user", "POST", "/api/admin/users/u1/unlock", ("u1",)),
    _c(
        "admin_set_user_disabled",
        "PUT",
        "/api/admin/users/u1/disabled",
        ("u1", True),
        body={"disabled": True},
    ),
    _c(
        "admin_change_role",
        "PUT",
        "/api/admin/users/u1/role",
        ("u1", "admin"),
        body={"role": "admin"},
    ),
    _c("approve_user", "POST", "/api/admin/users/alice/approve", ("alice",)),
    _c(
        "approve_user",
        "POST",
        "/api/admin/users/alice/approve",
        ("alice", True),
        body={"can_use_server_providers": True},
    ),
    _c("reject_user", "POST", "/api/admin/users/alice/reject", ("alice",)),
    _c("list_pending_users", "GET", "/api/admin/users/pending"),
    _c("admin_component_versions", "GET", "/api/admin/component-versions"),
    _c("server_status", "GET", "/api/admin/server-status"),
    _c("admin_list_free_models", "GET", "/api/admin/free-models"),
    _c(
        "admin_set_free_models",
        "PUT",
        "/api/admin/free-models",
        ([{"provider": "p", "model": "m"}],),
        body={"models": [{"provider": "p", "model": "m"}]},
    ),
    _c(
        "admin_set_free_models",
        "PUT",
        "/api/admin/free-models",
        ([{"provider": "p", "model": "m"}], "v1"),
        body={"models": [{"provider": "p", "model": "m"}], "expected_version": "v1"},
    ),
    _c("admin_list_server_providers", "GET", "/api/admin/server-providers"),
    _c(
        "admin_add_server_provider",
        "POST",
        "/api/admin/server-providers",
        ("google", _TEST_KEY, "m1"),
        body={"provider": "google", "api_key": _TEST_KEY, "verification_model": "m1"},
    ),
    _c(
        "admin_store_deployment_server_provider_key",
        "POST",
        "/api/admin/server-providers/EnMaaS/store-deployment-key",
        ("EnMaaS", "glm"),
        body={"verification_model": "glm"},
    ),
    _c(
        "admin_rotate_server_provider_key",
        "POST",
        "/api/admin/server-providers/google/rotate-key",
        ("google", _TEST_KEY, "m1"),
        body={"provider": "google", "api_key": _TEST_KEY, "verification_model": "m1"},
    ),
    _c(
        "admin_refresh_server_provider_models",
        "POST",
        "/api/admin/server-providers/google/refresh-models",
        ("google",),
    ),
    _c(
        "admin_set_server_provider_models",
        "PUT",
        "/api/admin/server-providers/google/models",
        ("google", [{"id": "m", "included": True, "free": False}]),
        body={"models": [{"id": "m", "included": True, "free": False}]},
    ),
    _c(
        "admin_delete_server_provider",
        "DELETE",
        "/api/admin/server-providers/google",
        ("google",),
    ),
    # -- Admin settings, audit, transcripts --
    _c("admin_list_settings", "GET", "/api/admin/settings", resp=[]),
    _c(
        "admin_list_settings",
        "GET",
        "/api/admin/settings",
        kw={"reveal": True},
        q=[("reveal_key", "__all__")],
        resp=[],
    ),
    _c(
        "admin_set_setting",
        "PUT",
        "/api/admin/settings",
        ("k", "v"),
        body={"settings": {"k": "v"}},
    ),
    _c("admin_reset_setting", "DELETE", "/api/admin/settings/k", ("k",)),
    _c("admin_persist_setting", "POST", "/api/admin/settings/k/persist", ("k",)),
    _c(
        "admin_settings_history",
        "GET",
        "/api/admin/settings/history",
        kw={"key": "k", "limit": 25},
        q=[("limit", "25"), ("key", "k")],
        resp=[],
    ),
    _c("admin_export_settings", "GET", "/api/admin/settings/export"),
    _c(
        "admin_export_settings",
        "GET",
        "/api/admin/settings/export",
        kw={"include_sensitive": True},
        q=[("include_sensitive", "true")],
    ),
    _c(
        "admin_import_settings",
        "POST",
        "/api/admin/settings/import",
        ({"version": 1, "settings": {"a": "b"}},),
        {"dry_run": True},
        body={"version": 1, "settings": {"a": "b"}, "dry_run": True},
    ),
    _c("test_integration", "POST", "/api/admin/settings/test/jenkins", ("jenkins",)),
    _c("test_integration", "POST", "/api/admin/settings/test/gitlab", ("gitlab",)),
    _c(
        "admin_set_tag_facets",
        "PUT",
        "/api/admin/settings",
        ([{"id": "p", "name": "P", "options": []}],),
        body={"settings": {"tag_facets": '[{"id":"p","name":"P","options":[]}]'}},
    ),
    _c("admin_reset_tag_facets", "DELETE", "/api/admin/settings/tag_facets"),
    _c("admin_audit_actions", "GET", "/api/admin/audit/actions"),
    _c("admin_verify_audit", "GET", "/api/admin/audit/verify"),
    _c(
        "admin_verify_audit",
        "GET",
        "/api/admin/audit/verify",
        kw={"limit": 5},
        q=[("limit", "5")],
    ),
    _c("admin_list_transcripts", "GET", "/api/admin/transcripts"),
    _c(
        "admin_list_transcripts",
        "GET",
        "/api/admin/transcripts",
        kw={"job_id": "j1"},
        q=[("job_id", "j1")],
    ),
    # -- Results & dashboard --
    _c(
        "list_results",
        "GET",
        "/results",
        kw={"limit": 50},
        q=[("limit", "50")],
        resp=[],
    ),
    _c(
        "list_results",
        "GET",
        "/results",
        kw={"limit": 10, "analysis_state": "submitted"},
        q=[("limit", "10"), ("analysis_state", "submitted")],
        resp=[],
    ),
    _c("dashboard", "GET", "/api/dashboard", resp=[]),
    _c(
        "dashboard",
        "GET",
        "/api/dashboard",
        kw={"limit": 25},
        q=[("limit", "25")],
        resp=[],
    ),
    _c(
        "dashboard_submitters",
        "GET",
        "/api/dashboard/submitters",
        resp={"submitters": ["Yuli", "myakove"]},
        ret=["Yuli", "myakove"],
    ),
    _c(
        "failed_test_names",
        "GET",
        "/api/dashboard/test-names",
        kw={"q": "login", "limit": 5},
        q=[("limit", "5"), ("q", "login")],
        resp={"test_names": [{"test_name": "t", "failure_count": 3}]},
        ret=[{"test_name": "t", "failure_count": 3}],
    ),
    _c("get_result", "GET", "/results/abc", ("abc",)),
    _c(
        "get_result",
        "GET",
        "/results/abc",
        ("abc",),
        {"fields": "status,result.summary"},
        q=[("fields", "status,result.summary")],
    ),
    _c("list_result_fields", "GET", "/api/results/fields"),
    _c("list_incomplete_analyses", "GET", "/api/results/incomplete", resp=[]),
    _c(
        "list_incomplete_analyses",
        "GET",
        "/api/results/incomplete",
        kw={"limit": 25},
        q=[("limit", "25")],
        resp=[],
    ),
    _c(
        "set_tracked_in",
        "PUT",
        "/results/j1/tracked-in",
        ("j1", "t1", "https://jira/1", "jira"),
        {"child_job_name": "c", "child_build_number": 7},
        body={
            "test_name": "t1",
            "url": "https://jira/1",
            "type": "jira",
            "child_job_name": "c",
            "child_build_number": 7,
        },
    ),
    _c("get_tracked_in", "GET", "/results/j1/tracked-in", ("j1",)),
    _c("delete_tracked_in", "DELETE", "/results/j1/tracked-in/3", ("j1", 3)),
    _c("delete_job", "DELETE", "/results/abc", ("abc",)),
    _c("abort_job", "POST", "/results/j1/abort", ("j1",)),
    _c(
        "delete_jobs_bulk",
        "DELETE",
        "/api/results/bulk",
        (["a", "b"],),
        body={"job_ids": ["a", "b"]},
    ),
    _c(
        "get_test_entries",
        "GET",
        "/api/results/abc/tests",
        ("abc",),
        {
            "status": ["passed"],
            "child_job_name": "c",
            "child_build_number": 7,
            "offset": 10,
            "limit": 25,
        },
        q=[
            ("offset", "10"),
            ("limit", "25"),
            ("status", "passed"),
            ("child_job_name", "c"),
            ("child_build_number", "7"),
        ],
    ),
    _c(
        "get_full_result",
        "GET",
        "/api/results/abc/full",
        ("abc",),
        {
            "status": ["failed"],
            "child_job_name": "r",
            "child_build_number": 7,
            "offset": 10,
            "limit": 25,
        },
        q=[
            ("offset", "10"),
            ("limit", "25"),
            ("status", "failed"),
            ("child_job_name", "r"),
            ("child_build_number", "7"),
        ],
    ),
    _c(
        "get_full_results",
        "GET",
        "/api/results/full",
        (["a", "b"],),
        q=[("job_ids", "a"), ("job_ids", "b")],
    ),
    _c("re_analyze", "POST", "/re-analyze/old-1", ("old-1",), body={}, status=202),
    _c(
        "analyze_submitted", "POST", "/results/j1/analyze", ("j1",), body={}, status=202
    ),
    # -- History & classifications --
    _c("get_test_history", "GET", "/history/test/t1", ("t1",), q=[("limit", "20")]),
    _c(
        "search_by_signature",
        "GET",
        "/history/search",
        ("sig",),
        q=[("signature", "sig")],
    ),
    _c("get_job_stats", "GET", "/history/stats/ocp", ("ocp",)),
    _c(
        "get_all_failures",
        "GET",
        "/history/failures",
        q=[("limit", "50"), ("offset", "0")],
    ),
    _c(
        "classify_test",
        "POST",
        "/history/classify",
        ("t1", "FLAKY", "j1"),
        {"reason": "dns"},
        body={
            "test_name": "t1",
            "classification": "FLAKY",
            "job_id": "j1",
            "reason": "dns",
            "job_name": "",
            "references": "",
            "child_build_number": 0,
        },
        status=201,
    ),
    _c("get_classifications", "GET", "/history/classifications"),
    # -- Comments, reviews, overrides, failures, comment intent --
    _c("get_comments", "GET", "/results/j1/comments", ("j1",)),
    _c(
        "add_comment",
        "POST",
        "/results/j1/comments",
        ("j1", "t1", "hi"),
        {"child_job_name": "c", "child_build_number": 5},
        body={
            "test_name": "t1",
            "comment": "hi",
            "child_job_name": "c",
            "child_build_number": 5,
        },
        status=201,
    ),
    _c("delete_comment", "DELETE", "/results/j1/comments/42", ("j1", 42)),
    _c("get_review_status", "GET", "/results/j1/review-status", ("j1",)),
    _c(
        "set_reviewed",
        "PUT",
        "/results/j1/reviewed",
        ("j1", "t1", True),
        body={"test_name": "t1", "reviewed": True},
    ),
    _c(
        "set_reviewed",
        "PUT",
        "/results/j1/reviewed",
        ("j1", "t1", False),
        {"child_job_name": "c", "child_build_number": 5},
        body={
            "test_name": "t1",
            "reviewed": False,
            "child_job_name": "c",
            "child_build_number": 5,
        },
    ),
    _c("enrich_comments", "GET", "/results/j1/enrich-comments", ("j1",)),
    _c(
        "override_classification",
        "PUT",
        "/results/j1/override-classification",
        ("j1", "t1", "PRODUCT BUG"),
        body={"test_name": "t1", "classification": "PRODUCT BUG"},
    ),
    _c(
        "override_pattern",
        "PUT",
        "/results/j1/override-pattern",
        ("j1", "t1", "REGRESSION"),
        body={"test_name": "t1", "pattern": "REGRESSION"},
    ),
    _c("get_failure", "GET", "/api/failures/u1", ("u1",)),
    _c(
        "re_analyze_failure",
        "POST",
        "/api/failures/u1/re-analyze",
        ("u1",),
        body={},
        status=202,
    ),
    _c(
        "analyze_comment_intent",
        "POST",
        "/api/analyze-comment-intent",
        ("hi",),
        body={"comment": "hi"},
    ),
    _c(
        "analyze_comment_intent",
        "POST",
        "/api/analyze-comment-intent",
        ("hi",),
        {"job_id": "j1", "ai_provider": "claude", "ai_model": "sonnet"},
        body={
            "comment": "hi",
            "job_id": "j1",
            "ai_provider": "claude",
            "ai_model": "sonnet",
        },
    ),
    # -- Issue creation & chat issue --
    _c("get_issue_prompt", "GET", "/results/j1/issue-prompt", ("j1",)),
    _c(
        "preview_github_issue",
        "POST",
        "/results/j1/preview-github-issue",
        ("j1", "t1"),
        body={"test_name": "t1"},
    ),
    _c(
        "preview_github_issue",
        "POST",
        "/results/j1/preview-github-issue",
        ("j1", "t1"),
        {
            "child_job_name": "c",
            "child_build_number": 5,
            "ai_provider": "claude",
            "ai_model": "opus",
            "issue_prompt": "v",
        },
        body={
            "test_name": "t1",
            "ai_provider": "claude",
            "ai_model": "opus",
            "issue_prompt": "v",
            "child_job_name": "c",
            "child_build_number": 5,
        },
    ),
    _c(
        "preview_gitlab_issue",
        "POST",
        "/results/j1/preview-gitlab-issue",
        ("j1", "t1"),
        body={"test_name": "t1"},
    ),
    _c(
        "preview_gitlab_issue",
        "POST",
        "/results/j1/preview-gitlab-issue",
        ("j1", "t1"),
        {
            "child_job_name": "c",
            "child_build_number": 5,
            "ai_provider": "claude",
            "ai_model": "opus",
            "gitlab_repo_url": "https://gitlab.example.com/group/repo",
            "issue_prompt": "v",
        },
        body={
            "test_name": "t1",
            "ai_provider": "claude",
            "ai_model": "opus",
            "gitlab_repo_url": "https://gitlab.example.com/group/repo",
            "issue_prompt": "v",
            "child_job_name": "c",
            "child_build_number": 5,
        },
    ),
    _c(
        "preview_jira_bug",
        "POST",
        "/results/j1/preview-jira-bug",
        ("j1", "t1"),
        {"ai_provider": "gemini", "ai_model": "pro", "issue_prompt": "ocp"},
        body={
            "test_name": "t1",
            "ai_provider": "gemini",
            "ai_model": "pro",
            "issue_prompt": "ocp",
        },
    ),
    _c(
        "create_github_issue",
        "POST",
        "/results/j1/create-github-issue",
        ("j1", "t1", "Bug", "Body"),
        body={"test_name": "t1", "title": "Bug", "body": "Body"},
        status=201,
    ),
    _c(
        "create_gitlab_issue",
        "POST",
        "/results/j1/create-gitlab-issue",
        ("j1", "t1", "Bug", "Body"),
        {"gitlab_repo_url": "https://gitlab.example.com/group/repo"},
        body={
            "test_name": "t1",
            "title": "Bug",
            "body": "Body",
            "gitlab_repo_url": "https://gitlab.example.com/group/repo",
        },
        status=201,
    ),
    _c(
        "create_jira_bug",
        "POST",
        "/results/j1/create-jira-bug",
        ("j1", "t1", "Bug", "Body"),
        {"jira_security_level": "Restricted", "jira_issue_type": "Task"},
        body={
            "test_name": "t1",
            "title": "Bug",
            "body": "Body",
            "jira_security_level": "Restricted",
            "jira_issue_type": "Task",
        },
        status=201,
    ),
    _c(
        "propose_chat_issue",
        "POST",
        "/api/chat-issue/propose",
        ("github", "T", "B"),
        {"repo": "org/r", "job_id": "j1"},
        body={
            "target": "github",
            "title": "T",
            "body": "B",
            "repo": "org/r",
            "job_id": "j1",
        },
        status=201,
    ),
    _c(
        "create_chat_issue",
        "POST",
        "/api/chat-issue",
        ("jira", "T", "B", "d1", "CODE"),
        {"jira_project_key": "P"},
        body={
            "target": "jira",
            "title": "T",
            "body": "B",
            "confirmation_id": "d1",
            "confirmation_code": "CODE",
            "jira_project_key": "P",
        },
        status=201,
    ),
    _c(
        "create_chat_issue",
        "POST",
        "/api/chat-issue",
        ("github", "T", "B", "d1", "CODE"),
        {"repo": "org/r", "job_id": "j1"},
        body={
            "target": "github",
            "title": "T",
            "body": "B",
            "confirmation_id": "d1",
            "confirmation_code": "CODE",
            "repo": "org/r",
            "job_id": "j1",
        },
        status=201,
    ),
    # -- User tokens, validation, Jira metadata, exporters --
    _c("get_user_tokens", "GET", "/api/user/tokens"),
    _c("test_user_token", "POST", "/api/user/tokens/test/github", ("github",)),
    _c("test_user_token", "POST", "/api/user/tokens/test/gitlab", ("gitlab",)),
    _c("test_user_token", "POST", "/api/user/tokens/test/jira", ("jira",)),
    _c(
        "validate_token",
        "POST",
        "/api/validate-token",
        ("github", "tok"),
        body={"token_type": "github", "token": "tok"},
    ),
    _c(
        "validate_token",
        "POST",
        "/api/validate-token",
        ("gitlab", "tok"),
        body={"token_type": "gitlab", "token": "tok"},
    ),
    _c(
        "validate_token",
        "POST",
        "/api/validate-token",
        ("jira", "tok", "u@e.com"),
        body={"token_type": "jira", "token": "tok", "email": "u@e.com"},
    ),
    _c(
        "jira_projects",
        "POST",
        "/api/jira-projects",
        kw={"query": "PRO"},
        body={"query": "PRO"},
        resp=[],
    ),
    _c(
        "jira_security_levels",
        "POST",
        "/api/jira-security-levels",
        ("PROJ",),
        body={"project_key": "PROJ"},
        resp=[],
    ),
    _c("push_reportportal", "POST", "/results/j1/push-reportportal", ("j1",)),
    _c(
        "push_reportportal",
        "POST",
        "/results/j1/push-reportportal",
        ("j1",),
        {"child_job_name": "c", "child_build_number": 42},
        q=[("child_job_name", "c"), ("child_build_number", "42")],
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/j1/push/rp",
        ("j1", "rp"),
        {"child_job_name": "c", "child_build_number": 42},
        q=[("child_job_name", "c"), ("child_build_number", "42")],
    ),
    # -- Greenwave WaiverDB push (#183) --
    _c(
        "push_reportportal",
        "POST",
        "/results/j1/push-reportportal",
        ("j1",),
        {"child_job_name": ""},
        q=[("child_job_name", "")],
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-123/push/greenwave",
        ("job-123", "greenwave"),
        {"waiver_comment": "known flake", "testcase": "suite.tc-1"},
        q=[("waiver_comment", "known flake"), ("testcase", "suite.tc-1")],
        resp={
            "pushed": 1,
            "skipped": 0,
            "waived": 1,
            "errors": [],
            "message": "Submitted waiver to Greenwave",
        },
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-123/push/greenwave",
        ("job-123", "greenwave"),
        resp={"pushed": 0, "errors": []},
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-1/push/greenwave",
        ("job-1", "greenwave"),
        {"child_job_name": ""},
        q=[("child_job_name", "")],
        resp={"pushed": 0, "errors": []},
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-123/push/greenwave",
        ("job-123", "greenwave"),
        {
            "testcase": "ci-team.product-build.fresh-install.tier-2.test-pytest-net-gating",
            "waiver_comment": "override comment",
        },
        q=[
            (
                "testcase",
                "ci-team.product-build.fresh-install.tier-2.test-pytest-net-gating",
            ),
            ("waiver_comment", "override comment"),
        ],
        resp={"pushed": 1, "waived": 1, "errors": []},
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-123/push/greenwave",
        ("job-123", "greenwave"),
        {
            "testcase": "\n ci-team.product-build.fresh-install.tier-2.test-pytest-net-gating ",
            "waiver_comment": "  trimmed comment\t ",
        },
        q=[
            (
                "testcase",
                "ci-team.product-build.fresh-install.tier-2.test-pytest-net-gating",
            ),
            ("waiver_comment", "trimmed comment"),
        ],
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-123/push/greenwave",
        ("job-123", "greenwave"),
        {"testcase": [" tc-a ", "tc-b"]},
        q=[("testcase", "tc-a"), ("testcase", "tc-b")],
        resp={"pushed": 2, "waived": 2, "errors": []},
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-123/push/greenwave",
        ("job-123", "greenwave"),
        {"testcase": ["tc-a", "   "]},
        q=[("testcase", "tc-a"), ("testcase", "")],
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-123/push/greenwave",
        ("job-123", "greenwave"),
        {"testcase": []},
        q=[("testcase", "")],
    ),
    _c(
        "push_to_exporter",
        "POST",
        "/results/job-123/push/greenwave",
        ("job-123", "greenwave"),
        {"testcase": "   ", "waiver_comment": "   "},
        q=[("testcase", ""), ("waiver_comment", "")],
    ),
    # -- Token usage --
    _c("get_token_usage", "GET", "/api/admin/token-usage"),
    _c(
        "get_token_usage",
        "GET",
        "/api/admin/token-usage",
        kw={
            "start_date": "2026-01-01",
            "ai_provider": "claude",
            "group_by": "model",
            "credential_source": "server",
            "username": "alice",
            "search": "opus",
            "limit": 5,
        },
        q=[
            ("start_date", "2026-01-01"),
            ("ai_provider", "claude"),
            ("group_by", "model"),
            ("credential_source", "server"),
            ("username", "alice"),
            ("search", "opus"),
            ("limit", "5"),
        ],
    ),
    _c(
        "get_token_usage_summary",
        "GET",
        "/api/admin/token-usage/summary",
        kw={"credential_source": "server"},
        q=[("credential_source", "server")],
    ),
    _c(
        "get_token_usage_for_job",
        "GET",
        "/api/admin/token-usage/j1",
        ("j1",),
        {"credential_source": "user", "username": "alice"},
        q=[("credential_source", "user"), ("username", "alice")],
    ),
    _c(
        "get_user_token_usage",
        "GET",
        "/api/user/token-usage",
        kw={"search": "sonnet", "group_by": "model"},
        q=[("group_by", "model"), ("search", "sonnet")],
    ),
    _c("get_user_token_usage_for_job", "GET", "/api/user/token-usage/j2", ("j2",)),
    # -- Mentions & filter presets --
    _c("get_mentionable_users", "GET", "/api/users/mentionable"),
    _c(
        "get_mentions",
        "GET",
        "/api/users/mentions",
        kw={"limit": 50},
        q=[("limit", "50"), ("offset", "0")],
    ),
    _c(
        "get_mentions",
        "GET",
        "/api/users/mentions",
        kw={"unread_only": True},
        q=[("limit", "50"), ("offset", "0"), ("unread_only", "true")],
    ),
    _c(
        "mark_mentions_read",
        "POST",
        "/api/users/mentions/read",
        ([10, 20],),
        body={"comment_ids": [10, 20]},
    ),
    _c("mark_all_mentions_read", "POST", "/api/users/mentions/read-all"),
    _c(
        "list_filter_presets",
        "GET",
        "/api/user/filter-presets",
        ("dashboard",),
        q=[("page", "dashboard")],
        resp=[],
    ),
    _c(
        "create_filter_preset",
        "POST",
        "/api/user/filter-presets",
        ("P", "dashboard", {"team": ["s"]}),
        {"scope": "server"},
        body={
            "name": "P",
            "page": "dashboard",
            "scope": "server",
            "filters": {"team": ["s"]},
        },
        status=201,
    ),
    _c(
        "update_filter_preset",
        "PUT",
        "/api/user/filter-presets/7",
        (7,),
        {"name": "Renamed"},
        body={"name": "Renamed"},
    ),
    _c(
        "delete_filter_preset",
        "DELETE",
        "/api/user/filter-presets/7",
        (7,),
        status=204,
        resp=None,
        ret=None,
    ),
    # -- Job metadata --
    _c(
        "list_jobs_metadata",
        "GET",
        "/api/jobs/metadata",
        kw={"team": "t", "labels": ["a", "b"]},
        q=[("team", "t"), ("label", "a"), ("label", "b")],
        resp=[],
    ),
    _c("get_job_metadata", "GET", "/api/jobs/j1/metadata", ("j1",)),
    _c(
        "set_job_metadata",
        "PUT",
        "/api/jobs/j1/metadata",
        ("j1",),
        {"team": "t", "labels": ["a"]},
        body={"team": "t", "labels": ["a"]},
    ),
    _c("delete_job_metadata", "DELETE", "/api/jobs/j1/metadata", ("j1",)),
    _c(
        "bulk_set_metadata",
        "PUT",
        "/api/jobs/metadata/bulk",
        ([{"job_name": "j"}],),
        body={"items": [{"job_name": "j"}]},
    ),
    _c("list_metadata_rules", "GET", "/api/jobs/metadata/rules"),
    _c(
        "preview_metadata_rules",
        "POST",
        "/api/jobs/metadata/rules/preview",
        ("j1",),
        body={"job_name": "j1"},
    ),
    # -- Chat, admin chat, support chat --
    _c(
        "init_chat",
        "POST",
        "/api/chat/j1/init",
        ("j1", "openai", "m"),
        body={"ai_provider": "openai", "ai_model": "m"},
        status=202,
    ),
    _c(
        "get_chat_history",
        "GET",
        "/api/chat/j1",
        ("j1",),
        {"limit": 100, "offset": 50},
        q=[("limit", "100"), ("offset", "50")],
    ),
    _c(
        "send_chat_message",
        "POST",
        "/api/chat/j1",
        ("j1", "hi"),
        body={"message": "hi"},
        status=202,
    ),
    _c(
        "send_chat_message",
        "POST",
        "/api/chat/j1",
        ("j1", "hi"),
        {"ai_provider": "claude", "ai_model": "opus"},
        body={"message": "hi", "ai_provider": "claude", "ai_model": "opus"},
        status=202,
    ),
    _c("abort_chat", "POST", "/api/chat/j1/abort", ("j1",)),
    _c("close_chat", "POST", "/api/chat/j1/close", ("j1",)),
    _c(
        "init_admin_chat",
        "POST",
        "/api/admin/chat/init",
        ("openai", "m"),
        body={"ai_provider": "openai", "ai_model": "m"},
    ),
    _c(
        "get_admin_chat_history",
        "GET",
        "/api/admin/chat",
        kw={"limit": 100, "offset": 50},
        q=[("limit", "100"), ("offset", "50")],
    ),
    _c(
        "send_admin_chat_message",
        "POST",
        "/api/admin/chat",
        ("hi",),
        body={"message": "hi"},
        status=202,
    ),
    _c(
        "send_admin_chat_message",
        "POST",
        "/api/admin/chat",
        ("hi",),
        {"ai_provider": "claude", "ai_model": "opus"},
        body={"message": "hi", "ai_provider": "claude", "ai_model": "opus"},
        status=202,
    ),
    _c("abort_admin_chat", "POST", "/api/admin/chat/abort"),
    _c("close_admin_chat", "POST", "/api/admin/chat/close"),
    _c(
        "save_admin_chat_artifact",
        "POST",
        "/api/admin-chat/artifacts",
        ("<html/>", "r.html"),
        body={"html_content": "<html/>", "filename": "r.html"},
    ),
    _c("get_support_chat_config", "GET", "/api/admin/support-chat/config"),
    _c("init_support_chat", "POST", "/api/admin/support-chat/init"),
    _c(
        "get_support_chat_history",
        "GET",
        "/api/admin/support-chat",
        kw={"limit": 50, "offset": 10},
        q=[("limit", "50"), ("offset", "10")],
    ),
    _c(
        "send_support_chat_message",
        "POST",
        "/api/admin/support-chat",
        ("hello",),
        body={"message": "hello"},
        status=202,
    ),
    _c("abort_support_chat", "POST", "/api/admin/support-chat/abort"),
    _c(
        "list_support_chat_proposals",
        "GET",
        "/api/admin/support-chat/proposals",
        kw={"session_version": "v1"},
        q=[("session_version", "v1")],
    ),
    _c(
        "apply_support_chat_proposal",
        "POST",
        "/api/admin/support-chat/proposals/p1/apply",
        ("p1",),
    ),
    _c(
        "cancel_support_chat_proposal",
        "POST",
        "/api/admin/support-chat/proposals/p1/cancel",
        ("p1",),
    ),
    # -- Reports --
    _c("report_totals", "GET", "/api/reports/totals"),
    _c(
        "report_classification_overrides",
        "GET",
        "/api/reports/classification-overrides",
    ),
    _c("report_issues_created", "GET", "/api/reports/issues-created"),
]

_OPTIONAL_FIELD_CONTRACTS: list[tuple[Any, ...]] = [
    # Dashboard filtered repeatable & omission rules
    _opt(
        "dashboard_filtered",
        "/api/dashboard/filtered",
        {"submitted_by": ["Yuli", "mya"]},
        q=[("submitted_by", "Yuli"), ("submitted_by", "mya")],
    ),
    _opt(
        "dashboard_filtered",
        "/api/dashboard/filtered",
        {"submitted_by": [], "test_result": "all"},
    ),
    _opt("dashboard_filtered", "/api/dashboard/filtered", {"test_result": ""}),
    _opt(
        "dashboard_filtered",
        "/api/dashboard/filtered",
        {"test_result": "has_failures"},
        q=[("test_result", "has_failures")],
    ),
    _opt(
        "dashboard_filtered",
        "/api/dashboard/filtered",
        {"review_status": "partially_reviewed"},
        q=[("review_status", "partially_reviewed")],
    ),
    _opt(
        "dashboard_filtered",
        "/api/dashboard/filtered",
        {"review_status": "has_unreviewed"},
        q=[("review_status", "has_unreviewed")],
    ),
    _opt(
        "dashboard_filtered",
        "/api/dashboard/filtered",
        {"review_status": "fully_reviewed"},
        q=[("review_status", "fully_reviewed")],
    ),
    # Admin users paging/query & audit filters/event_id/repeatable actions
    _opt(
        "admin_list_users",
        "/api/admin/users",
        {"limit": 2, "offset": 2, "q": "ali"},
        q=[("limit", "2"), ("offset", "2"), ("q", "ali")],
    ),
    _opt(
        "admin_list_audit",
        "/api/admin/audit",
        {
            "actor": "alice",
            "target_type": "job",
            "target_id": "j1",
            "outcome": "denied",
            "q": "clean",
            "since": "2026-01-01",
            "until": "2026-02-01",
            "event_id": 42,
            "limit": 5,
            "offset": 10,
        },
        q=[
            ("actor", "alice"),
            ("target_type", "job"),
            ("target_id", "j1"),
            ("outcome", "denied"),
            ("q", "clean"),
            ("since", "2026-01-01"),
            ("until", "2026-02-01"),
            ("id", "42"),
            ("limit", "5"),
            ("offset", "10"),
        ],
    ),
    _opt(
        "admin_list_audit",
        "/api/admin/audit",
        {"action": ["auth.login", "job.delete"]},
        q=[("action", "auth.login"), ("action", "job.delete")],
    ),
    # Retention preview: omitted vs explicit 0
    _opt("admin_results_retention_preview", "/api/admin/results-retention"),
    _opt(
        "admin_results_retention_preview",
        "/api/admin/results-retention",
        {"retention_days": 30},
        q=[("retention_days", "30")],
    ),
    _opt(
        "admin_results_retention_preview",
        "/api/admin/results-retention",
        {"retention_days": 0, "max_rows": 2},
        q=[("retention_days", "0"), ("max_rows", "2")],
    ),
    # History exclude_job_id, classifications parent_job_name, empty provider
    _opt(
        "get_test_history",
        "/history/test/t",
        {"exclude_job_id": "j9"},
        ("t",),
        q=[("limit", "20"), ("exclude_job_id", "j9")],
    ),
    _opt(
        "search_by_signature",
        "/history/search",
        {"exclude_job_id": "j9"},
        ("s",),
        q=[("signature", "s"), ("exclude_job_id", "j9")],
    ),
    _opt(
        "get_job_stats",
        "/history/stats/j",
        {"exclude_job_id": "j9"},
        ("j",),
        q=[("exclude_job_id", "j9")],
    ),
    _opt(
        "get_classifications",
        "/history/classifications",
        {"parent_job_name": "p"},
        q=[("parent_job_name", "p")],
    ),
    _opt("list_ai_models", "/api/ai-models", {"provider": ""}),
    # save_user_tokens SA sentinel: None omits, "" clears, non-empty sets
    _opt(
        "save_user_tokens",
        "/api/user/tokens",
        {"jira_token": "tok"},
        body={"jira_token": "tok"},
    ),
    _opt(
        "save_user_tokens",
        "/api/user/tokens",
        {"jira_sa_token": ""},
        body={"jira_sa_token": ""},
    ),
    _opt(
        "save_user_tokens",
        "/api/user/tokens",
        {"jira_sa_token": "ATST-tok"},
        body={"jira_sa_token": "ATST-tok"},
    ),
    # save_user_tokens gitlab_token sentinel: None omits, "" clears, non-empty sets
    _opt(
        "save_user_tokens",
        "/api/user/tokens",
        {"gitlab_token": None},
        body={},
    ),
    _opt(
        "save_user_tokens",
        "/api/user/tokens",
        {"gitlab_token": ""},
        body={"gitlab_token": ""},
    ),
    _opt(
        "save_user_tokens",
        "/api/user/tokens",
        {"gitlab_token": "glpat-tok"},  # pragma: allowlist secret
        body={"gitlab_token": "glpat-tok"},  # pragma: allowlist secret
    ),
    # Reports filter forwarding & omission (tags/exclude_tags CSV, test_name_mode, test_result)
    _opt(
        "report_totals",
        "/api/reports/totals",
        {
            "team": "a",
            "tier": "1",
            "version": "v1",
            "date_from": "2025-01-01",
            "date_to": "2025-06-01",
            "status": "completed",
            "tags": ["nightly", "smoke"],
            "exclude_tags": ["flaky", "wip"],
            "review_status": "partially_reviewed",
            "test_name": "needle",
            "test_name_mode": "exact",
            "test_result": "passed",
        },
        q=[
            ("team", "a"),
            ("tier", "1"),
            ("version", "v1"),
            ("date_from", "2025-01-01"),
            ("date_to", "2025-06-01"),
            ("test_result", "passed"),
            ("status", "completed"),
            ("tags", "nightly,smoke"),
            ("exclude_tags", "flaky,wip"),
            ("review_status", "partially_reviewed"),
            ("test_name", "needle"),
            ("test_name_mode", "exact"),
        ],
    ),
    _opt(
        "report_totals",
        "/api/reports/totals",
        {"test_name": "needle", "test_result": "all"},
        q=[("test_name", "needle")],
    ),
    _opt(
        "report_classification_overrides",
        "/api/reports/classification-overrides",
        {"test_result": "has_failures", "review_status": "has_unreviewed"},
        q=[("test_result", "has_failures"), ("review_status", "has_unreviewed")],
    ),
    _opt(
        "report_issues_created",
        "/api/reports/issues-created",
        {"test_result": "no_failures", "review_status": "fully_reviewed"},
        q=[("test_result", "no_failures"), ("review_status", "fully_reviewed")],
    ),
]


def _query_groups(items: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Group query pairs by key, preserving value order within each key."""
    grouped: dict[str, list[str]] = {}
    for key, val in items:
        grouped.setdefault(key, []).append(val)
    return grouped


class TestHttpEndpointContracts:
    @pytest.mark.parametrize(
        (
            "method_name",
            "args",
            "kwargs",
            "http_method",
            "path",
            "query",
            "body",
            "status",
            "resp_json",
            "expected_ret",
        ),
        _ENDPOINT_CONTRACTS,
        ids=[f"{r[0]}-{i}" for i, r in enumerate(_ENDPOINT_CONTRACTS)],
    )
    def test_endpoint_http_contract(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        http_method: str,
        path: str,
        query: list[tuple[str, str]] | None,
        body: dict[str, Any] | None,
        status: int,
        resp_json: Any,
        expected_ret: Any,
    ) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            assert (request.method, request.url.path) == (http_method, path)
            assert _query_groups(request.url.params.multi_items()) == _query_groups(
                query or []
            )
            if body is None:
                assert not request.content
            else:
                assert json.loads(request.content) == body
            return (
                httpx.Response(204)
                if status == 204
                else httpx.Response(status, json=resp_json)
            )

        result = getattr(_make_client(handler), method_name)(*args, **kwargs)
        assert calls == 1
        assert result == (resp_json if expected_ret is _SAME else expected_ret)

    @pytest.mark.parametrize(
        ("method_name", "args", "kwargs", "path", "query", "body"),
        _OPTIONAL_FIELD_CONTRACTS,
        ids=[f"{r[0]}-{i}" for i, r in enumerate(_OPTIONAL_FIELD_CONTRACTS)],
    )
    def test_optional_field_omission_and_repeatable_params(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        path: str,
        query: list[tuple[str, str]],
        body: dict[str, Any] | None,
    ) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            assert request.url.path == path
            assert _query_groups(request.url.params.multi_items()) == _query_groups(
                query
            )
            if body is not None:
                assert json.loads(request.content) == body
            return httpx.Response(200, json={})

        getattr(_make_client(handler), method_name)(*args, **kwargs)
        assert calls == 1

    @pytest.mark.parametrize(
        ("method_name", "args", "path", "version"),
        [
            ("clear_chat", ("job-1",), "/api/chat/job-1", "opaque-job"),
            ("clear_admin_chat", (), "/api/admin/chat", "opaque-admin"),
            ("clear_support_chat", (), "/api/admin/support-chat", "ver-1"),
        ],
    )
    def test_clear_chat_sends_if_match_from_history(
        self, method_name: str, args: tuple[Any, ...], path: str, version: str
    ) -> None:
        calls: list[tuple[str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == path
            calls.append((request.method, request.headers.get("if-match")))
            if request.method == "GET":
                return httpx.Response(200, json={"active_session_version": version})
            return httpx.Response(200, json={"deleted": 1})

        assert getattr(_make_client(handler), method_name)(*args) == {"deleted": 1}
        assert calls == [("GET", None), ("DELETE", version)]

    @pytest.mark.parametrize(
        ("provider", "username"),
        [
            ("google?x", "alice"),
            ("google#frag", "bob"),
            ("acpx/a", "carol"),
            ("github", "al?ice"),
            ("github", "al#ice"),
            ("github", "al/ice"),
        ],
    )
    def test_path_segments_are_percent_encoded(
        self, provider: str, username: str
    ) -> None:
        raw_paths: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            raw_paths.append(request.url.raw_path)
            return httpx.Response(200, json={"ok": True, "identities": []})

        client = _make_client(handler)
        qp, qu = quote(provider, safe=""), quote(username, safe="")
        client.delete_user_identity(provider)
        client.admin_user_identities(username)
        client.admin_delete_user_identity(username, provider)
        client.set_ai_credential(provider, _TEST_KEY, "m1")
        client.delete_ai_credential(provider)
        assert raw_paths == [
            f"/api/user/identities/{qp}".encode(),
            f"/api/admin/users/{qu}/identities".encode(),
            f"/api/admin/users/{qu}/identities/{qp}".encode(),
            f"/api/user/ai-credentials/{qp}".encode(),
            f"/api/user/ai-credentials/{qp}".encode(),
        ]


# ---------------------------------------------------------------------------
# Analyze / submit payload construction & client-side validation
# ---------------------------------------------------------------------------

_JENKINS_EXTRAS: dict[str, Any] = {
    "labels": ["Nightly", "CNV"],
    "team": "storage-platform",
    "tier": "2",
    "version": "5.1",
    "analysis_repos": [{"name": "infra", "url": "https://github.com/o/i"}],
    "wait_for_completion": False,
    "poll_interval_minutes": 5,
    "max_wait_minutes": 30,
    "peer_ai_configs": [{"ai_provider": "cursor", "ai_model": "gpt-5"}],
    "peer_analysis_max_rounds": 5,
    "ai_provider": "claude",
    "ai_model": "opus",
    "jenkins_ssl_verify": False,
    "enable_jira": True,
    "raw_prompt": "extra",
}
_FILE_META: dict[str, Any] = {
    "name": "suite-8.3.3-ga",
    "job_name": "suite",
    "build_number": 310,
    "build_url": "https://ci.example.com/job/suite/310/",
    "tags": ["REPOSITORY=ga"],
    "labels": ["CNV"],
    "team": "platform",
    "tier": "tier1",
    "version": "8.3.3",
}
_PROW_EXTRAS: dict[str, Any] = {
    "type": "prow",
    "prow_job_name": "job",
    "build_id": "123",
    "name": "my-prow",
    "tags": ["nightly"],
    "prow_url": "https://prow.custom.org",
    "gcs_bucket": "custom-bucket",
    "ai_provider": "claude",
}


class TestAnalyzeAndSubmitPayloads:
    @pytest.mark.parametrize(
        ("method_name", "args", "kwargs", "path", "expected_body"),
        [
            (
                "analyze",
                ("my-job", 42),
                {},
                "/analyze",
                {"type": "jenkins", "job_name": "my-job", "build_number": 42},
            ),
            (
                "analyze",
                ("my-job", 1),
                _JENKINS_EXTRAS,
                "/analyze",
                {
                    "type": "jenkins",
                    "job_name": "my-job",
                    "build_number": 1,
                    **_JENKINS_EXTRAS,
                },
            ),
            (
                "submit",
                ("my-job", 42),
                {"team": "t", "tier": "2", "version": "5.1"},
                "/submit",
                {
                    "type": "jenkins",
                    "job_name": "my-job",
                    "build_number": 42,
                    "team": "t",
                    "tier": "2",
                    "version": "5.1",
                },
            ),
            (
                "analyze_file",
                ("<testsuites/>",),
                {},
                "/analyze",
                {"type": "file", "raw_xml": "<testsuites/>"},
            ),
            (
                "submit_file",
                ("<testsuites/>",),
                _FILE_META,
                "/submit",
                {"type": "file", "raw_xml": "<testsuites/>", **_FILE_META},
            ),
            (
                "analyze",
                (),
                {
                    "job_name": "raw-suite",
                    "build_number": 42,
                    "name": "raw",
                    "build_url": "https://ci/42",
                    "type": "raw",
                    "failures": [{"test_name": "t1"}],
                },
                "/analyze",
                {
                    "type": "raw",
                    "job_name": "raw-suite",
                    "build_number": 42,
                    "name": "raw",
                    "build_url": "https://ci/42",
                    "failures": [{"test_name": "t1"}],
                },
            ),
            (
                "analyze",
                (),
                {"type": "raw", "failures": [{"test_name": "t1"}]},
                "/analyze",
                {"type": "raw", "failures": [{"test_name": "t1"}]},
            ),
            (
                "analyze",
                (),
                {"job_name": "", "type": "raw", "failures": [{"test_name": "t1"}]},
                "/analyze",
                {"type": "raw", "job_name": "", "failures": [{"test_name": "t1"}]},
            ),
            (
                "submit",
                (),
                {
                    "job_name": "raw-job",
                    "type": "raw",
                    "failures": [{"test_name": "t1"}],
                },
                "/submit",
                {
                    "type": "raw",
                    "job_name": "raw-job",
                    "failures": [{"test_name": "t1"}],
                },
            ),
            (
                "analyze",
                (),
                {"type": "prow", "prow_job_name": "j", "build_id": "42"},
                "/analyze",
                {"type": "prow", "prow_job_name": "j", "build_id": "42"},
            ),
            ("analyze", (), _PROW_EXTRAS, "/analyze", _PROW_EXTRAS),
        ],
    )
    def test_analyze_and_submit_payloads(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        path: str,
        expected_body: dict[str, Any],
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert (request.method, request.url.path) == ("POST", path)
            body = json.loads(request.content)
            assert body == expected_body
            assert "sync" not in body
            return httpx.Response(202, json={"status": "queued", "job_id": "j-1"})

        assert getattr(_make_client(handler), method_name)(*args, **kwargs) == {
            "status": "queued",
            "job_id": "j-1",
        }

    @pytest.mark.parametrize(
        ("method_name", "args", "kwargs", "match"),
        [
            ("analyze", ("", 1), {}, "job_name is required"),
            ("analyze", ("job", None), {}, "build_number must be positive"),
            (
                "analyze_file",
                ("<t/>",),
                {"build_number": 0},
                "build_number must be positive",
            ),
            (
                "analyze_file",
                ("<t/>",),
                {"build_number": True},
                "build_number must be positive",
            ),
            (
                "analyze_file",
                ("<t/>",),
                {"build_number": 2**53},
                "build_number must be at most",
            ),
            (
                "analyze",
                (),
                {"type": "raw", "build_number": 0, "failures": []},
                "build_number must be positive",
            ),
            (
                "analyze",
                (),
                {"type": "raw", "build_number": False, "failures": []},
                "build_number must be positive",
            ),
            (
                "analyze",
                (),
                {"type": "raw", "build_number": -5, "failures": []},
                "build_number must be positive",
            ),
        ],
    )
    def test_analyze_client_side_validation(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        match: str,
    ) -> None:
        client = _make_client(lambda _: pytest.fail("HTTP must not be sent"))
        with pytest.raises(ValueError, match=match):
            getattr(client, method_name)(*args, **kwargs)

    @pytest.mark.parametrize("document", [[], None, "not an object"])
    def test_admin_import_settings_rejects_non_object(self, document: Any) -> None:
        client = _make_client(lambda _: pytest.fail("HTTP must not be sent"))
        with pytest.raises(RootCozError, match="import document must be a JSON object"):
            client.admin_import_settings(document)


# ---------------------------------------------------------------------------
# Tracker credential & feedback wire contracts
# ---------------------------------------------------------------------------


class TestTrackerSecurityInvariants:
    def test_tracker_bodies_never_carry_credentials(self) -> None:
        bodies: list[dict[str, Any]] = []
        created_suffixes = (
            "/create-github-issue",
            "/create-gitlab-issue",
            "/create-jira-bug",
            "/api/chat-issue/propose",
            "/api/chat-issue",
            "/api/feedback/create",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            if request.url.path in ("/api/jira-projects", "/api/jira-security-levels"):
                return httpx.Response(200, json=[])
            status = 201 if request.url.path.endswith(created_suffixes) else 200
            return httpx.Response(status, json={"url": "https://example.com/1"})

        client = _make_client(handler)
        client.preview_github_issue(
            "j1", "t1", github_repo_url="https://github.com/o/r"
        )
        client.create_github_issue(
            "j1", "t1", "Bug", "D", github_repo_url="https://github.com/o/r"
        )
        client.preview_gitlab_issue(
            "j1", "t1", gitlab_repo_url="https://gitlab.example.com/g/r"
        )
        client.create_gitlab_issue(
            "j1", "t1", "Bug", "D", gitlab_repo_url="https://gitlab.example.com/g/r"
        )
        client.preview_jira_bug(
            "j1", "t1", jira_project_key="P", jira_security_level="R"
        )
        client.create_jira_bug(
            "j1", "t1", "Bug", "D", jira_project_key="P", jira_security_level="R"
        )
        client.jira_projects(query="PRO")
        client.jira_security_levels("PROJ")
        client.propose_chat_issue("jira", "T", "B", jira_project_key="P")
        client.create_chat_issue("jira", "T", "B", "d1", "CODE12", jira_project_key="P")
        client.feedback_create("T", "B")

        assert len(bodies) == 11
        for body in bodies:
            assert _CREDENTIAL_KEYS.isdisjoint(body), body
        assert bodies[0]["github_repo_url"] == "https://github.com/o/r"
        assert bodies[1]["github_repo_url"] == "https://github.com/o/r"
        assert bodies[2]["gitlab_repo_url"] == "https://gitlab.example.com/g/r"
        assert bodies[3]["gitlab_repo_url"] == "https://gitlab.example.com/g/r"
        assert bodies[4]["jira_project_key"] == "P"
        assert bodies[5]["jira_security_level"] == "R"
        assert bodies[6]["query"] == "PRO"
        assert bodies[7]["project_key"] == "PROJ"

    def test_feedback_create_direct_and_signed_preview_body_shape(self) -> None:
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert (request.method, request.url.path) == (
                "POST",
                "/api/feedback/create",
            )
            seen.append(json.loads(request.content))
            return httpx.Response(201, json={"issue_number": 505})

        client = _make_client(handler)
        client.feedback_create("Direct title", "Plain user feedback", labels=["bug"])
        preview = "Formatted body\n<!--rootcoz-ai:signed-token-->"
        client.feedback_create("Preview title", preview)
        assert seen == [
            {"title": "Direct title", "body": "Plain user feedback", "labels": ["bug"]},
            {"title": "Preview title", "body": preview, "labels": []},
        ]


# ---------------------------------------------------------------------------
# Streaming downloads, atomic file replacement & symlink protection
# ---------------------------------------------------------------------------


class TestDownloadsAndStreaming:
    @pytest.mark.parametrize(
        ("method_name", "arg", "raw_path", "content", "expected_ret"),
        [
            (
                "admin_download_transcript",
                "s-1",
                b"/api/admin/transcripts/s-1",
                b'{"t":1}\n',
                '{"t":1}\n',
            ),
            (
                "download_admin_chat_artifact",
                "a-1",
                b"/api/admin-chat/artifacts/a-1",
                b"<html/>",
                b"<html/>",
            ),
        ],
    )
    def test_raw_downloads_and_error_handling(
        self,
        method_name: str,
        arg: str,
        raw_path: bytes,
        content: bytes,
        expected_ret: Any,
    ) -> None:
        def ok_handler(request: httpx.Request) -> httpx.Response:
            assert (request.method, request.url.raw_path) == ("GET", raw_path)
            return httpx.Response(200, content=content)

        assert getattr(_make_client(ok_handler), method_name)(arg) == expected_ret
        err_client = _make_client(
            lambda _: httpx.Response(404, json={"detail": "Not found"})
        )
        with pytest.raises(RootCozError, match="Not found") as exc_info:
            getattr(err_client, method_name)(arg)
        assert exc_info.value.status_code == 404

    def test_admin_export_audit_streams_and_replaces_atomically(
        self, tmp_path: Any
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert (request.method, request.url.path) == (
                "GET",
                "/api/admin/audit/export",
            )
            assert request.url.params.get("format") == "csv"
            assert request.url.params.get("actor") == "alice"
            assert request.url.params.get_list("action") == ["auth.login"]
            assert "limit" not in request.url.params
            return httpx.Response(200, content=b"id,action\n1,auth.login\n")

        target = tmp_path / "audit.csv"
        target.write_text("stale")
        written = _make_client(handler).admin_export_audit(
            fmt="csv", output=str(target), actor="alice", action=["auth.login"]
        )
        assert written == len(target.read_bytes())
        assert target.read_text() == "id,action\n1,auth.login\n"
        assert list(tmp_path.iterdir()) == [target]

        denied = _make_client(
            lambda _: httpx.Response(403, json={"detail": "Admin required"})
        )
        with pytest.raises(RootCozError) as exc_info:
            denied.admin_export_audit(output=str(tmp_path / "denied.json"))
        assert exc_info.value.status_code == 403

    def test_download_transcript_to_file_streams_stdout_and_errors(
        self, tmp_path: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session, chunk = (
            "00000000-0000-0000-0000-000000000003",
            '{"type": "turn"}\n' * 100,
        )
        seen_chunks: list[int] = []

        def stream_handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == f"/api/admin/transcripts/{session}"

            def chunks():
                for i in range(5):
                    seen_chunks.append(i)
                    yield chunk.encode()

            return httpx.Response(200, content=chunks())

        target = tmp_path / "out.jsonl"
        written = _make_client(stream_handler).admin_download_transcript_to_file(
            session, str(target)
        )
        assert seen_chunks == [0, 1, 2, 3, 4]
        assert written == len(chunk.encode()) * 5 and target.read_text() == chunk * 5

        stdout_client = _make_client(lambda _: httpx.Response(200, content=b"line\n"))
        assert stdout_client.admin_download_transcript_to_file(session, "-") == 5
        assert capsys.readouterr().out == "line\n"

        with pytest.raises(RootCozError, match="Cannot write"):
            stdout_client.admin_download_transcript_to_file(
                session, str(tmp_path / "missing-dir" / "out.jsonl")
            )
        not_found = _make_client(
            lambda _: httpx.Response(404, json={"detail": "Transcript not found"})
        )
        with pytest.raises(RootCozError, match="Transcript not found"):
            not_found.admin_download_transcript_to_file(session, str(tmp_path / "x"))

    def test_stream_to_file_cleanup_on_drop_and_symlink_refusal(
        self, tmp_path: Any, capsysbinary: pytest.CaptureFixture[bytes]
    ) -> None:
        binary = b"\x00\x89PNG\r\n\x1a\n\xff"

        def ok_handler(request: httpx.Request) -> httpx.Response:
            assert (request.method, request.url.raw_path) == (
                "GET",
                b"/api/issue-attachments/att%2Fid",
            )
            return httpx.Response(200, content=binary)

        dest = tmp_path / "evidence.bin"
        client = _make_client(ok_handler)
        assert client.download_issue_attachment("att/id", str(dest)) == len(binary)
        assert dest.read_bytes() == binary and list(tmp_path.glob("*.part")) == []

        assert client.download_issue_attachment("att/id", "-") == len(binary)
        captured = capsysbinary.readouterr()
        assert captured.out == binary and captured.err == b""

        existing = tmp_path / "keep.bin"
        existing.write_bytes(b"original")

        def drop_handler(_: httpx.Request) -> httpx.Response:
            def broken_chunks():
                yield b"partial"
                raise httpx.ReadError("dropped")

            return httpx.Response(200, content=broken_chunks())

        with pytest.raises(RootCozError):
            _make_client(drop_handler).download_issue_attachment("att-1", str(existing))
        assert (
            existing.read_bytes() == b"original" and list(tmp_path.glob("*.part")) == []
        )

        audit_target = tmp_path / "audit-drop.csv"
        with pytest.raises(RootCozError):
            _make_client(drop_handler).admin_export_audit(output=str(audit_target))
        assert not audit_target.exists() and list(tmp_path.glob("*.part")) == []

        # Symlink destination is refused safely; unique O_EXCL .part staging
        # ignores any pre-planted predictable .part symlink without touching its target.
        sentinel = tmp_path / "sentinel.txt"
        sentinel.write_bytes(b"keep-safe")
        link_dest = tmp_path / "link-dest.bin"
        link_dest.symlink_to(sentinel)
        with pytest.raises(RootCozError, match="Cannot write"):
            client.download_issue_attachment("att/id", str(link_dest))
        assert sentinel.read_bytes() == b"keep-safe"
        assert list(tmp_path.glob("*.part")) == []

        real_dest = tmp_path / "real-dest.bin"
        planted_part = tmp_path / "real-dest.bin.part"
        planted_part.symlink_to(sentinel)
        assert client.download_issue_attachment("att/id", str(real_dest)) == len(binary)
        assert real_dest.read_bytes() == binary
        assert planted_part.is_symlink() and sentinel.read_bytes() == b"keep-safe"
        assert list(tmp_path.glob("*.part")) == [planted_part]


# ---------------------------------------------------------------------------
# Issue attachments encoding, local validation, timeout & duplicate warning
# ---------------------------------------------------------------------------

_ATTACHMENT_METHODS = [
    (
        "create_github_issue",
        ("job-1", "test_case", "Title", "Body"),
        "/results/job-1/create-github-issue",
        True,
    ),
    (
        "create_gitlab_issue",
        ("job-1", "test_case", "Title", "Body"),
        "/results/job-1/create-gitlab-issue",
        True,
    ),
    (
        "create_jira_bug",
        ("job-1", "test_case", "Title", "Body"),
        "/results/job-1/create-jira-bug",
        True,
    ),
    (
        "propose_chat_issue",
        ("github", "Title", "Body"),
        "/api/chat-issue/propose",
        False,
    ),
    (
        "create_chat_issue",
        ("github", "Title", "Body", "draft-1", "CODE12"),
        "/api/chat-issue",
        True,
    ),
    ("feedback_create", ("Title", "Body"), "/api/feedback/create", True),
]


class TestIssueAttachmentsClient:
    @pytest.mark.parametrize(
        ("method", "args", "path", "_creates"), _ATTACHMENT_METHODS
    )
    def test_attachment_payload_uses_basename_and_base64_in_order(
        self,
        tmp_path: Any,
        method: str,
        args: tuple[Any, ...],
        path: str,
        _creates: bool,
    ) -> None:
        nested = tmp_path / "nested"
        nested.mkdir()
        first, second = nested / "evidence.log", nested / "shot.png"
        first.write_bytes(b"evidence")
        second.write_bytes(b"\x89PNG\r\n\x1a\n")

        def handler(request: httpx.Request) -> httpx.Response:
            assert (request.method, request.url.path) == ("POST", path)
            payload = json.loads(request.content)
            assert _CREDENTIAL_KEYS.isdisjoint(payload)
            assert payload["attachments"] == [
                {"filename": "evidence.log", "data_b64": "ZXZpZGVuY2U="},
                {"filename": "shot.png", "data_b64": "iVBORw0KGgo="},
            ]
            return httpx.Response(201, json={"url": "https://example.com/1"})

        getattr(_make_client(handler), method)(
            *args, attachments=[str(first), str(second)]
        )

    @pytest.mark.parametrize(
        ("method", "args", "_path", "_creates"), _ATTACHMENT_METHODS
    )
    def test_no_attachments_omits_attachments_key(
        self, method: str, args: tuple[Any, ...], _path: str, _creates: bool
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert "attachments" not in json.loads(request.content)
            return httpx.Response(201, json={"url": "https://example.com/1"})

        client = _make_client(handler)
        getattr(client, method)(*args)
        getattr(client, method)(*args, attachments=[])

    @pytest.mark.parametrize(
        "kind", ["missing", "symlink", "directory", "empty", "too_large", "fifo"]
    )
    def test_local_file_errors_name_path_never_send_http_or_leak_bytes(
        self, tmp_path: Any, kind: str
    ) -> None:
        path = tmp_path / "offending-evidence.log"
        if kind == "symlink":
            target = tmp_path / "secret-target.log"
            target.write_bytes(b"SUPER_SECRET_SENTINEL_BYTES_505")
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

        with pytest.raises(RootCozError) as exc_info:
            _make_client(
                lambda _: pytest.fail("HTTP must not be sent")
            ).propose_chat_issue("github", "t", "b", attachments=[str(path)])
        assert "offending-evidence.log" in str(exc_info.value)
        assert "SUPER_SECRET_SENTINEL_BYTES_505" not in str(exc_info.value)

    def test_unreadable_file_names_path_and_sends_no_http(self, tmp_path: Any) -> None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root bypasses 0000 mode check")
        path = tmp_path / "unreadable.log"
        path.write_text("cannot read me")
        path.chmod(0)
        try:
            with pytest.raises(RootCozError, match="unreadable.log"):
                _make_client(
                    lambda _: pytest.fail("HTTP must not be sent")
                ).feedback_create("t", "b", attachments=[str(path)])
        finally:
            path.chmod(0o600)

    def test_count_and_total_limits_name_exact_offending_path(
        self, tmp_path: Any
    ) -> None:
        files = []
        for idx in range(4):
            item = tmp_path / f"item-{idx}.log"
            item.write_bytes(b"ok")
            files.append(str(item))

        with pytest.raises(RootCozError) as count_exc:
            _make_client(
                lambda _: pytest.fail("HTTP must not be sent")
            ).create_github_issue("job-1", "test_a", "t", "b", attachments=files)
        assert "item-3.log" in str(count_exc.value) and "maximum 3" in str(
            count_exc.value
        )

        chunk_5m = b"z" * (5 * 1024 * 1024)
        f1, f2, f3 = (
            tmp_path / "first-5m.log",
            tmp_path / "second-5m.log",
            tmp_path / "third-overflow.log",
        )
        f1.write_bytes(chunk_5m)
        f2.write_bytes(chunk_5m)
        f3.write_bytes(b"!")

        seen_lengths: list[int] = []

        def ok_handler(request: httpx.Request) -> httpx.Response:
            seen_lengths.append(len(json.loads(request.content)["attachments"]))
            return httpx.Response(201, json={"url": "https://example.com/1"})

        _make_client(ok_handler).create_jira_bug(
            "job-1", "test_a", "t", "b", attachments=[str(f1), str(f2)]
        )
        assert seen_lengths == [2]

        with pytest.raises(RootCozError) as total_exc:
            _make_client(
                lambda _: pytest.fail("HTTP must not be sent")
            ).create_jira_bug(
                "job-1", "test_a", "t", "b", attachments=[str(f1), str(f2), str(f3)]
            )
        assert "third-overflow.log" in str(total_exc.value) and "10 MiB" in str(
            total_exc.value
        )

    def test_create_chat_issue_rereads_file_bytes_and_never_auto_reproposes(
        self, tmp_path: Any
    ) -> None:
        path = tmp_path / "trace.log"
        path.write_bytes(b"v1")
        requests_seen: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            requests_seen.append(
                (request.url.path, payload["attachments"][0]["data_b64"])
            )
            if request.url.path == "/api/chat-issue/propose":
                return httpx.Response(
                    201,
                    json={"confirmation_id": "cid-1", "confirmation_code": "ABCDEF"},
                )
            return httpx.Response(
                400, json={"detail": "attachments do not match draft."}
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

    def test_attachment_encoding_escapes_terminal_controls_and_never_logs_secrets(
        self, tmp_path: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        valid = tmp_path / "sensitive-name.log"
        valid.write_bytes(b"SECRET_PAYLOAD_VALUE")
        with caplog.at_level(logging.DEBUG, logger="rootcoz.cli.client"):
            _make_client(
                lambda _: httpx.Response(201, json={"url": "https://example.com/1"})
            ).feedback_create("t", "b", attachments=[str(valid)])

        log_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "Encoded 1 issue attachment(s)" in log_text
        for forbidden in (
            "sensitive-name.log",
            "SECRET_PAYLOAD_VALUE",
            "U0VDUkVUX1BBWUxPQURfVkFMVUU=",
        ):
            assert forbidden not in log_text

        evil_path = str(tmp_path / "bad\x1b]52;c;evil\x07name.log")
        with pytest.raises(RootCozError) as exc_info:
            _make_client(
                lambda _: pytest.fail("HTTP must not be sent")
            ).feedback_create("t", "b", attachments=[evil_path])
        assert "\x1b" not in exc_info.value.detail and "\\x1b" in exc_info.value.detail

    def test_delete_and_download_issue_attachment_reject_empty_id(self) -> None:
        seen: list[tuple[str, bytes]] = []

        def del_handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, request.url.raw_path))
            return httpx.Response(200, json={"status": "deleted", "freed_bytes": 4096})

        client = _make_client(del_handler)
        assert client.delete_issue_attachment("  att/id  ")["freed_bytes"] == 4096
        assert seen == [("DELETE", b"/api/issue-attachments/att%2Fid")]

        with pytest.raises(RootCozError, match="must not be empty"):
            client.delete_issue_attachment("   ")
        with pytest.raises(RootCozError, match="must not be empty"):
            client.download_issue_attachment("   ", "-")
        assert len(seen) == 1

    @pytest.mark.parametrize(
        ("method", "args", "_path", "_creates"), _ATTACHMENT_METHODS
    )
    def test_attachment_calls_enforce_150s_min_timeout_and_preserve_larger(
        self,
        tmp_path: Any,
        method: str,
        args: tuple[Any, ...],
        _path: str,
        _creates: bool,
    ) -> None:
        att_file = tmp_path / "evidence.log"
        att_file.write_bytes(b"timeout-check\n")
        seen_timeouts: list[dict[str, float | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_timeouts.append(dict(request.extensions.get("timeout") or {}))
            return httpx.Response(201, json={"url": "https://example.com/1"})

        def _client_with_timeout(timeout_s: float) -> RootCozClient:
            client = RootCozClient(BASE_URL, timeout=timeout_s)
            client._client.close()
            client._client = httpx.Client(
                transport=httpx.MockTransport(handler),
                base_url=BASE_URL,
                timeout=timeout_s,
            )
            return client

        default_client = _client_with_timeout(30.0)
        getattr(default_client, method)(*args)
        getattr(default_client, method)(*args, attachments=[])
        getattr(default_client, method)(*args, attachments=[str(att_file)])
        getattr(_client_with_timeout(15.0), method)(*args, attachments=[str(att_file)])
        getattr(_client_with_timeout(180.0), method)(*args, attachments=[str(att_file)])

        assert [t["read"] for t in seen_timeouts] == [30.0, 30.0, 150.0, 150.0, 180.0]
        assert all(
            seen_timeouts[idx][phase] == expected
            for idx, expected in ((2, 150.0), (3, 150.0), (4, 180.0))
            for phase in ("connect", "read", "write", "pool")
        )

    @pytest.mark.parametrize(
        ("method", "args", "_path", "creates_issue"), _ATTACHMENT_METHODS
    )
    def test_attachment_timeout_warns_duplicate_for_creates_only(
        self,
        tmp_path: Any,
        method: str,
        args: tuple[Any, ...],
        _path: str,
        creates_issue: bool,
    ) -> None:
        att_file = tmp_path / "evidence.log"
        att_file.write_bytes(b"timeout-duplicate-check\n")

        def raise_timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("Read timed out", request=request)

        with pytest.raises(RootCozError) as exc_info:
            getattr(_make_client(raise_timeout), method)(
                *args, attachments=[str(att_file)]
            )

        detail_lower = exc_info.value.detail.lower()
        assert exc_info.value.status_code == 0 and "timed out" in detail_lower
        if creates_issue:
            assert "may already have been filed" in detail_lower
            assert "check the tracker before retrying" in detail_lower
            assert "duplicate" in detail_lower
        else:
            assert "filed" not in detail_lower and "duplicate" not in detail_lower


class TestRootCozClientDbBackup:
    """Tests for RootCozClient.admin_download_db_backup and SHA-256 stream verification."""

    @pytest.mark.parametrize("uppercase_hex", [False, True])
    def test_download_db_backup_atomic_and_verifies_sha256(
        self, tmp_path, uppercase_hex: bool
    ):
        payload = b"\x1f\x8b\x08\x00" + b"compressed-db-bytes" * 64
        digest = hashlib.sha256(payload).hexdigest()
        header_digest = digest.upper() if uppercase_hex else digest

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/admin/db-backup"
            return httpx.Response(
                200,
                content=payload,
                headers={
                    "Content-Type": "application/gzip",
                    "X-Backup-SHA256": header_digest,
                },
            )

        target = tmp_path / "backup.db.gz"
        written = _make_client(handler).admin_download_db_backup(str(target))
        assert written == len(payload)
        assert target.read_bytes() == payload
        assert list(tmp_path.glob("*.part")) == []

    def test_download_db_backup_sha256_mismatch_removes_part_and_preserves_target(
        self, tmp_path
    ):
        payload = b"corrupted-in-transit"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=payload,
                headers={"X-Backup-SHA256": "0" * 64},
            )

        # New destination must not be created and .part must be removed.
        fresh_target = tmp_path / "fresh.db.gz"
        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).admin_download_db_backup(str(fresh_target))
        assert exc_info.value.status_code == 0
        assert "checksum mismatch" in exc_info.value.detail.lower()
        assert not fresh_target.exists()
        assert list(tmp_path.glob("*.part")) == []

        # Existing destination must not be overwritten on mismatch.
        existing_target = tmp_path / "existing.db.gz"
        existing_target.write_bytes(b"original-good-backup")
        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).admin_download_db_backup(str(existing_target))
        assert "checksum mismatch" in exc_info.value.detail.lower()
        assert existing_target.read_bytes() == b"original-good-backup"
        assert list(tmp_path.glob("*.part")) == []

    @pytest.mark.parametrize(
        "header_value",
        [None, "", "   ", "not-a-sha256", "a" * 63, "g" * 64],
    )
    def test_download_db_backup_missing_or_invalid_sha256_header_fails_closed(
        self, tmp_path, capsysbinary, header_value: str | None
    ):
        payload = b"unverified-backup-bytes"

        def handler(request: httpx.Request) -> httpx.Response:
            headers = {"Content-Type": "application/gzip"}
            if header_value is not None:
                headers["X-Backup-SHA256"] = header_value
            return httpx.Response(200, content=payload, headers=headers)

        # Fresh file target must not be created and no .part file may be staged.
        fresh_target = tmp_path / "fresh.db.gz"
        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).admin_download_db_backup(str(fresh_target))
        assert exc_info.value.status_code == 0
        assert "x-backup-sha256" in exc_info.value.detail.lower()
        assert not fresh_target.exists()
        assert list(tmp_path.glob("*.part")) == []

        # Existing destination must not be overwritten.
        existing_target = tmp_path / "existing.db.gz"
        existing_target.write_bytes(b"original-good-backup")
        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).admin_download_db_backup(str(existing_target))
        assert exc_info.value.status_code == 0
        assert "x-backup-sha256" in exc_info.value.detail.lower()
        assert existing_target.read_bytes() == b"original-good-backup"
        assert list(tmp_path.glob("*.part")) == []

        # Stdout target must fail before emitting any bytes.
        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).admin_download_db_backup("-")
        assert exc_info.value.status_code == 0
        assert "x-backup-sha256" in exc_info.value.detail.lower()
        captured = capsysbinary.readouterr()
        assert captured.out == b""

    def test_download_db_backup_stdout_verifies_sha256(self, capsys):
        payload = b"streamed-gzip-payload\n"
        digest = hashlib.sha256(payload).hexdigest()

        def ok_handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/admin/db-backup"
            return httpx.Response(
                200,
                content=payload,
                headers={"X-Backup-SHA256": digest},
            )

        written = _make_client(ok_handler).admin_download_db_backup("-")
        assert written == len(payload)
        assert capsys.readouterr().out.encode() == payload

        def bad_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=payload,
                headers={"X-Backup-SHA256": "f" * 64},
            )

        with pytest.raises(RootCozError) as exc_info:
            _make_client(bad_handler).admin_download_db_backup("-")
        assert "checksum mismatch" in exc_info.value.detail.lower()
        capsys.readouterr()

    @pytest.mark.parametrize(
        ("status_code", "detail"),
        [
            (409, "A database backup is already in progress. Try again shortly."),
            (403, "Admin privileges required"),
        ],
    )
    def test_download_db_backup_http_errors_raise_with_detail(
        self, tmp_path, status_code: int, detail: str
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, json={"detail": detail})

        target = tmp_path / "denied.db.gz"
        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).admin_download_db_backup(str(target))
        assert exc_info.value.status_code == status_code
        assert detail in exc_info.value.detail
        assert not target.exists()
        assert list(tmp_path.glob("*.part")) == []

    def test_download_db_backup_long_250_byte_basename_succeeds(self, tmp_path):
        payload = b"\x1f\x8b\x08\x00" + b"long-filename-backup" * 16
        digest = hashlib.sha256(payload).hexdigest()

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/admin/db-backup"
            return httpx.Response(
                200,
                content=payload,
                headers={
                    "Content-Type": "application/gzip",
                    "X-Backup-SHA256": digest,
                },
            )

        long_name = "a" * 244 + ".db.gz"
        assert len(long_name.encode()) == 250
        target = tmp_path / long_name
        written = _make_client(handler).admin_download_db_backup(str(target))
        assert written == len(payload)
        assert target.read_bytes() == payload
        assert list(tmp_path.glob("*.part")) == []

    def test_download_db_backup_rejects_directory_destination_before_request(
        self, tmp_path, monkeypatch
    ):
        client = _make_client(lambda _request: httpx.Response(200))

        def _fail_stream(*_args, **_kwargs):
            raise AssertionError("server must not be called")

        monkeypatch.setattr(client._client, "stream", _fail_stream)

        with pytest.raises(RootCozError) as exc_info:
            client.admin_download_db_backup(str(tmp_path))
        assert exc_info.value.status_code == 0
        assert "directory" in exc_info.value.detail.lower()

    def test_download_db_backup_publishes_pinned_stage_payload_across_staging_dir_swap(
        self, tmp_path, monkeypatch
    ):
        if not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")

        real_payload = b"\x1f\x8b\x08\x00" + b"verified-backup-payload" * 32
        digest = hashlib.sha256(real_payload).hexdigest()

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/admin/db-backup"
            return httpx.Response(
                200,
                content=real_payload,
                headers={
                    "Content-Type": "application/gzip",
                    "X-Backup-SHA256": digest,
                },
            )

        moved_stage = tmp_path / "moved-stage"
        attacker_stage = None
        real_verify = client_mod._verify_stream_sha256

        def _verify_then_swap_stage(hasher, expected_hex: str) -> None:
            nonlocal attacker_stage
            real_verify(hasher, expected_hex)
            stage_dirs = list(tmp_path.glob(".rootcoz-dl-*"))
            assert len(stage_dirs) == 1
            orig_stage = stage_dirs[0]
            orig_stage.rename(moved_stage)
            orig_stage.mkdir()
            (orig_stage / "payload.part").write_bytes(b"ATTACKER-UNVERIFIED-DATA")
            attacker_stage = orig_stage

        monkeypatch.setattr(
            client_mod, "_verify_stream_sha256", _verify_then_swap_stage
        )

        dest = tmp_path / "backup.db.gz"
        client = _make_client(handler)
        written = client.admin_download_db_backup(str(dest))

        assert written == len(real_payload)
        assert dest.read_bytes() == real_payload
        assert attacker_stage is not None
        assert attacker_stage.is_dir()
        assert (attacker_stage / "payload.part").read_bytes() == (
            b"ATTACKER-UNVERIFIED-DATA"
        )
        assert moved_stage.is_dir()
        assert not (moved_stage / "payload.part").exists()

    def test_download_db_backup_symlinked_parent_dir_and_no_leaked_stage_dirs(
        self, tmp_path
    ):
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        link_dir = tmp_path / "link"
        link_dir.symlink_to(real_dir)

        payload = b"\x1f\x8b\x08\x00" + b"symlink-parent-backup" * 16
        digest = hashlib.sha256(payload).hexdigest()

        def ok_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=payload,
                headers={
                    "Content-Type": "application/gzip",
                    "X-Backup-SHA256": digest,
                },
            )

        written = _make_client(ok_handler).admin_download_db_backup(
            str(link_dir / "ok.db.gz")
        )
        assert written == len(payload)
        assert (real_dir / "ok.db.gz").read_bytes() == payload
        assert list(real_dir.glob(".rootcoz-dl-*")) == []

        def bad_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=payload,
                headers={
                    "Content-Type": "application/gzip",
                    "X-Backup-SHA256": "0" * 64,
                },
            )

        with pytest.raises(RootCozError) as exc_info:
            _make_client(bad_handler).admin_download_db_backup(
                str(link_dir / "bad.db.gz")
            )
        assert exc_info.value.status_code == 0
        assert "checksum mismatch" in exc_info.value.detail.lower()
        assert not (real_dir / "bad.db.gz").exists()
        assert list(real_dir.glob(".rootcoz-dl-*")) == []

    def test_download_db_backup_rejects_stage_dir_owner_mismatch(
        self, tmp_path, monkeypatch
    ):
        if not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")

        payload = b"\x1f\x8b\x08\x00" + b"owner-mismatch-backup" * 16
        digest = hashlib.sha256(payload).hexdigest()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=payload,
                headers={
                    "Content-Type": "application/gzip",
                    "X-Backup-SHA256": digest,
                },
            )

        fake_uid = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: fake_uid)

        dest = tmp_path / "backup.db.gz"
        with pytest.raises(RootCozError) as exc_info:
            _make_client(handler).admin_download_db_backup(str(dest))

        assert exc_info.value.status_code == 0
        assert isinstance(exc_info.value.__cause__, PermissionError)
        assert exc_info.value.__cause__.errno == errno.EACCES
        assert not dest.exists()
        assert list(tmp_path.rglob("payload.part")) == []

    def test_download_db_backup_succeeds_in_dropoff_dir_without_read_permission(
        self, tmp_path
    ):
        if not (hasattr(os, "O_PATH") or hasattr(os, "O_SEARCH")) or os.geteuid() == 0:
            pytest.skip("Requires O_PATH or O_SEARCH and non-root effective UID")

        payload = b"\x1f\x8b\x08\x00" + b"dropoff-backup-payload" * 16
        digest = hashlib.sha256(payload).hexdigest()

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/admin/db-backup"
            return httpx.Response(
                200,
                content=payload,
                headers={
                    "Content-Type": "application/gzip",
                    "X-Backup-SHA256": digest,
                },
            )

        dropoff = tmp_path / "dropoff"
        dropoff.mkdir(mode=0o700)
        os.chmod(dropoff, 0o300)
        try:
            with pytest.raises(PermissionError):
                os.listdir(dropoff)

            client = _make_client(handler)
            written = client.admin_download_db_backup(str(dropoff / "backup.db.gz"))
            os.chmod(dropoff, 0o700)

            assert written == len(payload)
            assert (dropoff / "backup.db.gz").read_bytes() == payload
            assert list(dropoff.glob(".rootcoz-dl-*")) == []
        finally:
            os.chmod(dropoff, 0o700)

    @staticmethod
    def _is_stage_dir_name(path: object) -> bool:
        return (
            isinstance(path, str)
            and path.startswith(".rootcoz-dl-")
            and not path.startswith(".rootcoz-dl-staging-")
        )

    @classmethod
    def _patch_stage_open_emfile(
        cls,
        monkeypatch: pytest.MonkeyPatch,
        *,
        on_stage_open: Any | None = None,
    ) -> None:
        real_open = os.open

        def _fail_stage_open(path, flags, *args, **kwargs):
            if kwargs.get("dir_fd") is not None and cls._is_stage_dir_name(path):
                if on_stage_open is not None:
                    on_stage_open()
                raise OSError(errno.EMFILE, "Too many open files")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", _fail_stage_open)

    @staticmethod
    def _spy_rmdir(monkeypatch: pytest.MonkeyPatch) -> list[str]:
        rmdir_calls: list[str] = []
        real_rmdir = os.rmdir

        def _record_rmdir(path, *args, **kwargs):
            rmdir_calls.append(os.fspath(path))
            return real_rmdir(path, *args, **kwargs)

        monkeypatch.setattr(os, "rmdir", _record_rmdir)
        return rmdir_calls

    @staticmethod
    def _make_failing_stream_response(on_chunk: Any) -> httpx.Response:
        class _FailingStream(httpx.SyncByteStream):
            def __iter__(self):
                yield b"partial-backup"
                on_chunk()
                raise OSError(errno.EIO, "stream interrupted")

        return httpx.Response(200, stream=_FailingStream())

    @pytest.mark.parametrize("parent_mode", [0o700, 0o770])
    def test_write_stream_atomic_dir_fd_emfile_cleans_stage_dir_in_rename_safe_parent(
        self, tmp_path, monkeypatch, parent_mode: int
    ):
        if not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")

        parent = tmp_path / "dest"
        parent.mkdir()
        os.chmod(parent, parent_mode)
        self._patch_stage_open_emfile(monkeypatch)
        rmdir_calls = self._spy_rmdir(monkeypatch)

        response = httpx.Response(200, content=b"backup-payload")
        with pytest.raises(OSError) as exc_info:
            client_mod._write_stream_atomic_dir_fd(
                response,
                str(parent / "backup.db.gz"),
                hasher=None,
                expected_sha256="",
            )

        assert exc_info.value.errno == errno.EMFILE
        assert len(rmdir_calls) == 1
        staging_root = (
            parent
            if parent_mode == 0o700
            else parent / f".rootcoz-dl-staging-{os.geteuid()}"
        )
        assert staging_root.is_dir()
        assert list(staging_root.glob(".rootcoz-dl-*")) == []
        if parent_mode == 0o770:
            assert stat.S_IMODE(staging_root.stat().st_mode) == 0o700

    def test_write_stream_atomic_dir_fd_rejects_non_private_staging_container(
        self, tmp_path
    ):
        if not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")

        shared = tmp_path / "shared"
        shared.mkdir()
        os.chmod(shared, 0o770)

        container = shared / f".rootcoz-dl-staging-{os.geteuid()}"
        container.mkdir()
        os.chmod(container, 0o755)
        sentinel = container / "keep.txt"
        sentinel.write_bytes(b"preserve-this-sentinel")

        dest = shared / "backup.db.gz"
        response = httpx.Response(200, content=b"backup-payload")
        with pytest.raises(PermissionError) as exc_info:
            client_mod._write_stream_atomic_dir_fd(
                response,
                str(dest),
                hasher=None,
                expected_sha256="",
            )

        assert exc_info.value.errno == errno.EACCES
        assert not dest.exists()
        assert stat.S_IMODE(container.stat().st_mode) == 0o755
        assert sentinel.read_bytes() == b"preserve-this-sentinel"
        assert list(container.iterdir()) == [sentinel]

    def test_write_stream_atomic_dir_fd_cleanup_skips_rmdir_on_swapped_stage_dir(
        self, tmp_path, monkeypatch
    ):
        if not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")

        parent = tmp_path / "dest"
        parent.mkdir()
        os.chmod(parent, 0o700)
        moved_stage = tmp_path / "moved-stage"

        opened_stage: dict[str, Any] = {"name": None, "fd": None, "id": None}
        real_open = os.open

        def _capture_stage_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if kwargs.get("dir_fd") is not None and self._is_stage_dir_name(path):
                st = os.fstat(fd)
                opened_stage.update(name=path, fd=fd, id=(st.st_dev, st.st_ino))
            return fd

        real_lstat = os.lstat
        lstat_checks: list[tuple[bool, bool]] = []

        def _spy_lstat(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if (
                opened_stage["name"] is not None
                and path == opened_stage["name"]
                and kwargs.get("dir_fd") is not None
            ):
                fd_st = os.fstat(opened_stage["fd"])
                lstat_checks.append(
                    (
                        (fd_st.st_dev, fd_st.st_ino) == opened_stage["id"],
                        (st.st_dev, st.st_ino) != opened_stage["id"],
                    )
                )
            return st

        def _swap_stage_dir() -> None:
            orig_stage = parent / opened_stage["name"]
            orig_stage.rename(moved_stage)
            orig_stage.mkdir(mode=0o700)

        monkeypatch.setattr(os, "open", _capture_stage_open)
        monkeypatch.setattr(os, "lstat", _spy_lstat)
        rmdir_calls = self._spy_rmdir(monkeypatch)

        response = self._make_failing_stream_response(_swap_stage_dir)
        with pytest.raises(OSError) as exc_info:
            client_mod._write_stream_atomic_dir_fd(
                response,
                str(parent / "backup.db.gz"),
                hasher=None,
                expected_sha256="",
            )

        assert exc_info.value.errno == errno.EIO
        assert lstat_checks == [(True, True)]
        assert rmdir_calls == []
        assert (parent / opened_stage["name"]).is_dir()
        assert not (moved_stage / "payload.part").exists()

    @pytest.mark.parametrize(
        ("with_stage_id", "expected_errno"),
        [(False, errno.EMFILE), (True, errno.EIO)],
    )
    def test_write_stream_atomic_dir_fd_skips_rmdir_for_non_rename_safe_staging_parent(
        self, tmp_path, monkeypatch, with_stage_id: bool, expected_errno: int
    ):
        if not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")

        parent = tmp_path / "dest"
        parent.mkdir()
        os.chmod(parent, 0o700)
        rmdir_calls = self._spy_rmdir(monkeypatch)

        def _make_parent_shared() -> None:
            os.chmod(parent, 0o770)

        if with_stage_id:
            response = self._make_failing_stream_response(_make_parent_shared)
        else:
            self._patch_stage_open_emfile(
                monkeypatch, on_stage_open=_make_parent_shared
            )
            response = httpx.Response(200, content=b"backup-payload")

        with pytest.raises(OSError) as exc_info:
            client_mod._write_stream_atomic_dir_fd(
                response,
                str(parent / "backup.db.gz"),
                hasher=None,
                expected_sha256="",
            )

        assert exc_info.value.errno == expected_errno
        assert stat.S_IMODE(parent.stat().st_mode) == 0o770
        assert rmdir_calls == []
        leftover = list(parent.glob(".rootcoz-dl-*"))
        assert len(leftover) == 1
        assert leftover[0].is_dir()
        assert list(leftover[0].iterdir()) == []

    @staticmethod
    def _backup_handler(
        payload: bytes,
        *,
        stream: httpx.SyncByteStream | None = None,
    ) -> Any:
        digest = hashlib.sha256(payload).hexdigest()

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/admin/db-backup"
            headers = {
                "Content-Type": "application/gzip",
                "X-Backup-SHA256": digest,
            }
            if stream is not None:
                return httpx.Response(200, stream=stream, headers=headers)
            return httpx.Response(200, content=payload, headers=headers)

        return handler

    @pytest.mark.parametrize(
        ("use_dir_fd", "dir_fsync_errno", "expect_error"),
        [
            (True, None, False),
            (False, None, False),
            (True, errno.EINVAL, False),
            (True, errno.EIO, True),
            (False, errno.EIO, True),
        ],
    )
    def test_download_fsync_staged_file_and_parent_dir(
        self,
        tmp_path,
        monkeypatch,
        use_dir_fd: bool,
        dir_fsync_errno: int | None,
        expect_error: bool,
    ):
        if os.name == "nt" or not hasattr(os, "O_DIRECTORY"):
            pytest.skip("POSIX directory fsync unavailable")
        if use_dir_fd and not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")
        if not use_dir_fd:
            monkeypatch.setattr(client_mod, "_supports_dir_fd_staging", lambda: False)

        parent = tmp_path / "dest"
        parent.mkdir()
        os.chmod(parent, 0o700)
        payload = b"\x1f\x8b\x08\x00" + b"fsync-durability-payload" * 16
        target = parent / "backup.db.gz"
        target.write_bytes(b"previous-backup")

        real_fsync = os.fsync
        fsynced: list[tuple[str, tuple[int, int]]] = []

        def _spy_fsync(fd: int) -> None:
            st = os.fstat(fd)
            kind = "dir" if stat.S_ISDIR(st.st_mode) else "file"
            fsynced.append((kind, (st.st_dev, st.st_ino)))
            if kind == "dir" and dir_fsync_errno is not None:
                raise OSError(dir_fsync_errno, "Input/output error")
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", _spy_fsync)
        client = _make_client(self._backup_handler(payload))

        if expect_error:
            with pytest.raises(RootCozError) as exc_info:
                client.admin_download_db_backup(str(target))
            assert exc_info.value.status_code == 0
            assert isinstance(exc_info.value.__cause__, OSError)
            assert exc_info.value.__cause__.errno == dir_fsync_errno
            assert "Replaced" in exc_info.value.detail
            assert "crash durability" in exc_info.value.detail
            assert "Cannot write" not in exc_info.value.detail
            assert "Input/output error" in exc_info.value.detail
        else:
            written = client.admin_download_db_backup(str(target))
            assert written == len(payload)

        assert target.read_bytes() == payload
        assert [kind for kind, _ in fsynced] == ["file", "dir"]
        target_st = os.stat(target)
        parent_st = os.stat(parent)
        assert fsynced[0][1] == (target_st.st_dev, target_st.st_ino)
        assert fsynced[1][1] == (parent_st.st_dev, parent_st.st_ino)
        assert list(parent.glob(".rootcoz-dl-*")) == []

    @pytest.mark.parametrize("use_dir_fd", [True, False])
    def test_download_staged_file_fsync_failure_preserves_existing_backup(
        self, tmp_path, monkeypatch, use_dir_fd: bool
    ):
        if use_dir_fd and not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")
        if not use_dir_fd:
            monkeypatch.setattr(client_mod, "_supports_dir_fd_staging", lambda: False)

        parent = tmp_path / "dest"
        parent.mkdir()
        os.chmod(parent, 0o700)
        sentinel = b"existing-good-backup-sentinel"
        target = parent / "backup.db.gz"
        target.write_bytes(sentinel)

        payload = b"\x1f\x8b\x08\x00" + b"new-backup-payload" * 16
        real_fsync = os.fsync
        file_fsync_calls = 0

        def _fail_file_fsync(fd: int) -> None:
            nonlocal file_fsync_calls
            if stat.S_ISREG(os.fstat(fd).st_mode):
                file_fsync_calls += 1
                raise OSError(errno.EIO, "disk failure")
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", _fail_file_fsync)

        with pytest.raises(RootCozError) as exc_info:
            _make_client(self._backup_handler(payload)).admin_download_db_backup(
                str(target)
            )

        assert exc_info.value.status_code == 0
        assert isinstance(exc_info.value.__cause__, OSError)
        assert exc_info.value.__cause__.errno == errno.EIO
        assert file_fsync_calls == 1
        assert target.read_bytes() == sentinel
        assert list(parent.glob(".rootcoz-dl-*")) == []

    def test_download_rejects_retargeted_parent_symlink_mid_transfer(self, tmp_path):
        if not client_mod._supports_dir_fd_staging():
            pytest.skip("POSIX dir_fd staging operations unavailable")

        dir_a = tmp_path / "dir_a"
        dir_b = tmp_path / "dir_b"
        dir_a.mkdir()
        dir_b.mkdir()
        os.chmod(dir_a, 0o700)
        os.chmod(dir_b, 0o700)

        dest_link = tmp_path / "dest_link"
        dest_link.symlink_to(dir_a)

        chunk1 = b"\x1f\x8b\x08\x00" + b"first-half-" * 16
        chunk2 = b"second-half-" * 16
        payload = chunk1 + chunk2
        retargeted = False

        class _RetargetingStream(httpx.SyncByteStream):
            def __iter__(self):
                nonlocal retargeted
                yield chunk1
                tmp_link = tmp_path / ".dest_link.new"
                tmp_link.symlink_to(dir_b)
                os.replace(tmp_link, dest_link)
                retargeted = True
                yield chunk2

        with pytest.raises(RootCozError) as exc_info:
            _make_client(
                self._backup_handler(payload, stream=_RetargetingStream())
            ).admin_download_db_backup(str(dest_link / "backup.db.gz"))

        assert retargeted is True
        assert exc_info.value.status_code == 0
        assert isinstance(exc_info.value.__cause__, OSError)
        assert exc_info.value.__cause__.errno == getattr(errno, "ESTALE", errno.ENOENT)
        assert not (dir_a / "backup.db.gz").exists()
        assert not (dir_b / "backup.db.gz").exists()
        assert list(dir_a.glob(".rootcoz-dl-*")) == []
        assert list(dir_b.glob(".rootcoz-dl-*")) == []


class TestRootCozClientGreenwaveStatus:
    def test_get_greenwave_status_with_encoding(self):
        requests: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
            requests.append((request.method, raw_path))
            return httpx.Response(
                200,
                json={
                    "job_id": "job-123",
                    "subject_type": "koji_build",
                    "subject_identifier": "pkg-2.0-1.el9",
                    "product_version": "rhel-9",
                    "testcases": [
                        {
                            "testcase": "suite.tc-1",
                            "waived": True,
                            "waiver_id": 42,
                            "username": "alice",
                            "timestamp": "2026-04-10T12:00:00",
                            "comment": "Known flake",
                        },
                        {
                            "testcase": "suite.tc-2",
                            "waived": False,
                            "waiver_id": None,
                            "username": None,
                            "timestamp": None,
                            "comment": None,
                        },
                    ],
                },
            )

        client = _make_client(handler)
        encoded = client.get_greenwave_status("job/with space")
        normal = client.get_greenwave_status("job-123")
        assert encoded["subject_type"] == "koji_build"
        assert normal["testcases"][0]["waived"] is True
        assert normal["testcases"][1]["waived"] is False
        assert requests == [
            ("GET", "/api/results/job%2Fwith%20space/greenwave-status"),
            ("GET", "/api/results/job-123/greenwave-status"),
        ]

    def test_analyze_and_submit_include_waiver_when_provided(self):
        sent: list[tuple[str, dict[str, object]]] = []
        waiver = {
            "subject_type": "koji_build",
            "subject_identifier": "pkg-2.0-1.el9",
            "product_version": "rhel-9",
            "testcases": ["suite.tc-1", "suite.tc-2"],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append((request.url.path, json.loads(request.content.decode())))
            return httpx.Response(202, json={"job_id": "job-1", "status": "queued"})

        client = _make_client(handler)
        client.analyze("my-job", 10, waiver=waiver)
        client.submit("my-job", 11, waiver=waiver)
        client.analyze_file("<testsuite/>", waiver=waiver)
        client.submit_file("<testsuite/>", waiver=waiver)
        client.analyze("my-job", 12)

        assert sent[0][0] == "/analyze" and sent[0][1]["waiver"] == waiver
        assert sent[1][0] == "/submit" and sent[1][1]["waiver"] == waiver
        assert sent[2][0] == "/analyze" and sent[2][1]["waiver"] == waiver
        assert sent[3][0] == "/submit" and sent[3][1]["waiver"] == waiver
        assert sent[4][0] == "/analyze" and "waiver" not in sent[4][1]


class TestAdminScheduledDbBackupClient:
    """Client methods for scheduled DB backup management endpoints (#817)."""

    def test_scheduled_db_backup_endpoints(self, tmp_path):
        seen: list[tuple[str, str]] = []
        payload = b"\x1f\x8b\x08\x00stored-backup"

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, request.url.path))
            if request.url.path == "/api/admin/db-backup/destinations":
                return httpx.Response(200, json=[{"name": "local", "configured": True}])
            if request.url.path == "/api/admin/db-backup/status":
                return httpx.Response(
                    200, json={"enabled": True, "destination": "local"}
                )
            if request.url.path == "/api/admin/db-backup/test-destination":
                return httpx.Response(200, json={"ok": True, "destination": "local"})
            if request.url.path == "/api/admin/db-backup/run":
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "filename": "rootcoz-results-20260417T020000Z.db.gz",
                    },
                )
            if request.url.path == "/api/admin/db-backup/files":
                return httpx.Response(200, json={"configured": True, "backups": []})
            if (
                request.url.path
                == "/api/admin/db-backup/files/rootcoz-results-20260417T020000Z.db.gz"
            ):
                if request.method == "GET":
                    return httpx.Response(200, content=payload)
                return httpx.Response(200, json={"deleted": True})
            return httpx.Response(404)

        client = _make_client(handler)
        assert client.admin_list_db_backup_destinations()[0]["name"] == "local"
        assert client.admin_get_db_backup_status()["enabled"] is True
        assert (
            client.admin_test_db_backup_destination(
                destination="local", db_backup_dir="/backups"
            )["ok"]
            is True
        )
        assert client.admin_run_db_backup()["status"] == "success"
        assert client.admin_list_stored_db_backups()["configured"] is True
        dest = tmp_path / "dl.db.gz"
        assert client.admin_download_stored_db_backup(
            "rootcoz-results-20260417T020000Z.db.gz", str(dest)
        ) == len(payload)
        assert dest.read_bytes() == payload
        assert (
            client.admin_delete_stored_db_backup(
                "rootcoz-results-20260417T020000Z.db.gz"
            )["deleted"]
            is True
        )
        assert seen == [
            ("GET", "/api/admin/db-backup/destinations"),
            ("GET", "/api/admin/db-backup/status"),
            ("POST", "/api/admin/db-backup/test-destination"),
            ("POST", "/api/admin/db-backup/run"),
            ("GET", "/api/admin/db-backup/files"),
            (
                "GET",
                "/api/admin/db-backup/files/rootcoz-results-20260417T020000Z.db.gz",
            ),
            (
                "DELETE",
                "/api/admin/db-backup/files/rootcoz-results-20260417T020000Z.db.gz",
            ),
        ]


class TestChatPrAndGitLabClient:
    """CLI client methods for PR prompt, chat-pr propose/create, GitLab chat-issue, and repo overrides."""

    def test_get_pr_prompt_and_chat_pr_endpoints(self) -> None:
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode()) if request.content else None
            calls.append((request.method, request.url.path, body))
            if request.url.path == "/results/job-42/pr-prompt":
                return httpx.Response(200, json={"prompt": "PR guidelines"})
            if request.url.path == "/api/chat-pr/propose":
                return httpx.Response(
                    201,
                    json={
                        "confirmation_id": "pr-draft-1",
                        "confirmation_code": "XYZ789",
                        "unified_diff": "--- a/a.py\n+++ b/a.py\n",
                    },
                )
            if request.url.path == "/api/chat-pr/drafts/pr-draft-1":
                return httpx.Response(
                    200,
                    json={
                        "confirmation_id": "pr-draft-1",
                        "confirmation_code": "XYZ789",
                        "status": "pending",
                        "target": "github",
                        "unified_diff": "--- a/a.py\n+++ b/a.py\n",
                    },
                )
            if request.url.path == "/api/chat-pr":
                return httpx.Response(
                    201,
                    json={
                        "url": "https://github.com/org/repo/pull/77",
                        "number": 77,
                        "title": "Fix timeout",
                    },
                )
            if request.url.path == "/api/chat-issue/propose":
                return httpx.Response(
                    201,
                    json={"confirmation_id": "iss-1", "confirmation_code": "ABC123"},
                )
            if request.url.path == "/api/chat-issue":
                return httpx.Response(
                    201,
                    json={
                        "url": "https://gitlab.example.com/org/repo/-/issues/5",
                        "number": 5,
                    },
                )
            return httpx.Response(404)

        client = _make_client(handler)
        assert client.get_pr_prompt("job-42") == {"prompt": "PR guidelines"}

        changes = [
            {
                "path": "a.py",
                "action": "modify",
                "hunks": [{"old_text": "x = 1", "new_text": "x = 2"}],
            }
        ]
        proposed = client.propose_chat_pr(
            target="github",
            head_branch="fix/timeout",
            title="Fix timeout",
            body="Details",
            changes=changes,
            repo="org/repo",
            base_branch="main",
            commit_message="fix: timeout",
            draft=False,
            use_fork=True,
            fork_repo="https://github.com/alice/repo",
            job_id="job-42",
        )
        assert proposed["confirmation_id"] == "pr-draft-1"

        fetched = client.get_chat_pr_draft("pr-draft-1")
        assert fetched["status"] == "pending"
        assert fetched["confirmation_id"] == "pr-draft-1"

        created = client.create_chat_pr(
            target="github",
            head_branch="fix/timeout",
            title="Fix timeout",
            body="Details",
            confirmation_id="pr-draft-1",
            confirmation_code="XYZ789",
            repo="org/repo",
            base_branch="main",
            commit_message="fix: timeout",
            draft=False,
            use_fork=True,
            fork_repo="https://github.com/alice/repo",
            job_id="job-42",
        )
        assert created["number"] == 77

        client.propose_chat_issue(
            target="gitlab",
            title="GL Bug",
            body="Body",
            repo="org/repo",
            job_id="job-42",
        )
        client.create_chat_issue(
            target="gitlab",
            title="GL Bug",
            body="Body",
            confirmation_id="iss-1",
            confirmation_code="ABC123",
            repo="org/repo",
            job_id="job-42",
        )

        assert calls[0] == ("GET", "/results/job-42/pr-prompt", None)
        assert calls[1][1] == "/api/chat-pr/propose"
        assert calls[1][2] == {
            "target": "github",
            "head_branch": "fix/timeout",
            "title": "Fix timeout",
            "body": "Details",
            "changes": changes,
            "repo": "org/repo",
            "base_branch": "main",
            "commit_message": "fix: timeout",
            "draft": False,
            "use_fork": True,
            "fork_repo_url": "https://github.com/alice/repo",
            "job_id": "job-42",
        }
        assert calls[2] == ("GET", "/api/chat-pr/drafts/pr-draft-1", None)
        assert calls[3][1] == "/api/chat-pr"
        assert calls[3][2]["confirmation_id"] == "pr-draft-1"
        assert calls[3][2]["fork_repo_url"] == "https://github.com/alice/repo"
        assert calls[4][2]["target"] == "gitlab"
        assert calls[5][2]["target"] == "gitlab"

    def test_analyze_and_submit_forward_pr_prompt_and_repo_fields(self) -> None:
        sent: list[tuple[str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append((request.url.path, json.loads(request.content.decode())))
            return httpx.Response(202, json={"job_id": "job-9", "status": "queued"})

        client = _make_client(handler)
        opts: dict[str, Any] = {
            "issue_prompt": "Custom issue prompt",
            "pr_prompt": "Custom PR prompt",
            "issue_repo_url": "https://gitlab.example.com/org/issues",
            "analysis_repos": [
                {"name": "infra", "url": "https://github.com/org/infra"}
            ],
            "fix_target_repos": [
                {"name": "product", "url": "https://gitlab.example.com/org/product"}
            ],
            "fix_target_include_analysis_repos": True,
        }
        client.analyze("my-job", 1, **opts)
        client.submit("my-job", 2, **opts)
        client.analyze_file("<testsuite/>", **opts)
        client.submit_file("<testsuite/>", **opts)
        # Legacy additional_repos kwarg normalizes to wire field analysis_repos,
        # and explicit False for fix_target_include_analysis_repos is forwarded.
        client.analyze(
            "my-job",
            3,
            additional_repos=[
                {"name": "legacy", "url": "https://github.com/org/legacy"}
            ],
            fix_target_include_analysis_repos=False,
        )
        # Canonical analysis_repos wins when both kwargs are passed
        client.analyze(
            "my-job",
            4,
            analysis_repos=[{"name": "canon", "url": "https://github.com/org/canon"}],
            additional_repos=[
                {"name": "legacy", "url": "https://github.com/org/legacy"}
            ],
        )
        client.analyze("my-job", 5)

        for idx, expected_path in enumerate(
            ("/analyze", "/submit", "/analyze", "/submit")
        ):
            assert sent[idx][0] == expected_path
            for k, v in opts.items():
                assert sent[idx][1][k] == v
            assert "pr_repo_url" not in sent[idx][1]
            assert "pr_repos" not in sent[idx][1]
        assert sent[4][1]["analysis_repos"] == [
            {"name": "legacy", "url": "https://github.com/org/legacy"}
        ]
        assert sent[4][1]["fix_target_include_analysis_repos"] is False
        assert "additional_repos" not in sent[4][1]
        assert sent[5][1]["analysis_repos"] == [
            {"name": "canon", "url": "https://github.com/org/canon"}
        ]
        assert "additional_repos" not in sent[5][1]
        for k in opts:
            assert k not in sent[6][1]
