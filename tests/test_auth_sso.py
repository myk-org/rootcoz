"""Tests for first-party SSO: provider verification, browser flows, linking, logout, and CLI device flow.

The IdP is never contacted — HTTP calls use ``httpx.MockTransport`` and ID-token
verification runs for real against a module-scoped RSA-2048 keypair.

Core security invariant: a **name is never used to find an account**. First login
asks the user to create or link with credentials; only ``(provider, subject)``
resolves a returning login automatically.
"""

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import httpx
import pytest
from joserfc import jwt as jose_jwt
from joserfc.jwk import KeySet, RSAKey
from pydantic import SecretStr, ValidationError

from rootcoz import storage
from rootcoz.auth import identity as auth_identity
from rootcoz.auth import password as auth_password
from rootcoz.auth.approval import (
    default_eligibility_check as _default_eligibility_check,
)
from rootcoz.auth.sso import (
    PROVIDER_BY_NAME,
    AuthError,
    ClaimSet,
    configured_providers,
    get_provider,
)
from rootcoz.auth.sso import flows as sso_flows
from rootcoz.auth.sso import oidc as oidc_module
from rootcoz.auth.sso import openshift as openshift_module
from rootcoz.auth.sso import state as sso_state
from rootcoz.auth.sso.base import (
    OAuthTokenBundle,
    decrypt_oauth_tokens,
    encrypt_oauth_tokens,
)
from rootcoz.auth.sso.github import GitHubProvider
from rootcoz.auth.sso.google import GoogleProvider
from rootcoz.auth.sso.http import request_json
from rootcoz.auth.sso.oidc import OIDCProvider
from rootcoz.auth.sso.openshift import OpenShiftProvider
from rootcoz.auth.sso.redhat import RedHatSSOProvider
from rootcoz.auth.sso.tokens import TOKEN_REFRESH_MARGIN_SECONDS
from rootcoz.config import (
    Settings,
    clear_settings_cache,
    get_settings,
    normalize_domain_list,
    update_db_settings_cache,
)
from rootcoz.encryption import encrypt_value
from rootcoz.sso_providers import SSO_PROVIDERS
from rootcoz.url_utils import is_safe_navigation_url
from tests.conftest import admin_login, build_test_env, make_app_client
from tests.test_auth import _assert_spa_page

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_SAME_ORIGIN = {"sec-fetch-site": "same-origin"}
_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth?state=xyz"

_SSO_ENV = {
    "SSO_GOOGLE_CLIENT_ID": "test-client-id",
    "SSO_GOOGLE_CLIENT_SECRET": "test-client-secret",  # pragma: allowlist secret
    "PUBLIC_BASE_URL": "https://rootcoz.example",
}
_GITHUB_ENV = {
    "SSO_GITHUB_CLIENT_ID": "test-github-client-id",
    "SSO_GITHUB_CLIENT_SECRET": "test-github-client-secret",  # pragma: allowlist secret
}
_OPENSHIFT_ENV = {
    "SSO_OPENSHIFT_CLIENT_ID": "test-openshift-client-id",
    "SSO_OPENSHIFT_CLIENT_SECRET": "test-openshift-client-secret",  # pragma: allowlist secret
    "SSO_OPENSHIFT_ISSUER": "https://oauth-openshift.apps.example.com",
    "SSO_OPENSHIFT_API_URL": "https://api.example.com:6443",
    "PUBLIC_BASE_URL": "https://rootcoz.example",
}
_REDHAT_REALM = "https://sso.redhat.com/auth/realms/redhat-external"
_REDHAT_ENV = {
    "SSO_REDHAT_ISSUER": _REDHAT_REALM,
    "SSO_REDHAT_CLIENT_ID": "redhat-client",
    "SSO_REDHAT_CLIENT_SECRET": "redhat-secret",  # pragma: allowlist secret
    "PUBLIC_BASE_URL": "https://rootcoz.example",
}
_BLANK_SSO_ENV = build_test_env(
    PUBLIC_BASE_URL="https://rootcoz.example",
    SSO_GOOGLE_CLIENT_ID=" ",
    SSO_GOOGLE_CLIENT_SECRET="  ",  # pragma: allowlist secret
    SSO_GITHUB_CLIENT_ID="\t",
    SSO_GITHUB_CLIENT_SECRET=" ",  # pragma: allowlist secret
    SSO_OPENSHIFT_CLIENT_ID="  ",
    SSO_OPENSHIFT_CLIENT_SECRET="   ",  # pragma: allowlist secret
    SSO_OPENSHIFT_ISSUER="  ",
    SSO_OPENSHIFT_API_URL="  ",
    SSO_REDHAT_CLIENT_ID=" ",
    SSO_REDHAT_CLIENT_SECRET="  ",  # pragma: allowlist secret
    SSO_REDHAT_ISSUER="  ",
)


@lru_cache(maxsize=2)
def _rsa_keypair(label: str = "primary") -> tuple[RSAKey, KeySet]:
    """Generate and cache an RS256 keypair once per test process."""
    key = RSAKey.generate_key(2048, parameters={"kid": f"k-{label}"})
    return key, KeySet.import_key_set({"keys": [key.as_dict(private=False)]})


def _settings(env: dict[str, str]) -> Settings:
    with patch.dict(os.environ, env, clear=True):
        clear_settings_cache()
        s = get_settings()
    clear_settings_cache()
    return s


def _claims(
    subject: str = "sub-1",
    username_hint: str = "alice",
    email: str | None = "alice@example.com",
    *,
    email_verified: bool | None = True,
    asserts_email_verified: bool = True,
    email_is_authoritative: bool = False,
) -> ClaimSet:
    raw: dict[str, object] = {
        "sub": subject,
        "email": email,
        "preferred_username": username_hint,
    }
    if email_verified is not None:
        raw["email_verified"] = email_verified
    return ClaimSet(
        subject=subject,
        username_hint=username_hint,
        email=email,
        claims=raw,
        asserts_email_verified=asserts_email_verified,
        email_is_authoritative=email_is_authoritative,
    )


def _returning(value: dict):
    async def _call(*_args, **_kwargs):
        return value

    return _call


def _sealed(
    provider: str = "google",
    next_path: str = "/report/1",
    mode: str = sso_state.MODE_LOGIN,
    link_to: str = "",
) -> tuple[str, str]:
    attempt, sealed, _ = sso_state.new_attempt(
        provider=provider,
        next_path=next_path,
        ttl_seconds=600,
        mode=mode,
        link_to=link_to,
    )
    return sealed, attempt.state


@contextlib.contextmanager
def _mock_httpx(transport: httpx.MockTransport):
    real_client = httpx.AsyncClient

    def factory(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return real_client(transport=transport, timeout=5.0)

    with patch("httpx.AsyncClient", factory):
        yield


async def _ticket(
    client=None,
    *,
    provider: str = "google",
    subject: str = "sub-1",
    email: str | None = "alice@example.com",
    suggested: str = "alice",
) -> str:
    binding = sso_state.new_ticket_binding()
    ticket = await storage.create_sso_ticket(
        provider=provider,
        subject=subject,
        email=email,
        suggested_username=suggested,
        binding=binding,
    )
    if client is not None:
        client.cookies.set(sso_state.TICKET_COOKIE, binding)
    return ticket


async def _add_id(
    username: str,
    provider: str = "google",
    subject: str = "sub-1",
    email: str | None = None,
) -> None:
    await storage.add_user_identity(
        username,
        provider,
        subject,
        email=email,
        eligibility_check=_default_eligibility_check,
    )


async def _set_session(
    client,
    username: str,
    *,
    role: str = "reviewer",
    is_admin: bool = False,
    auth_provider: str | None = None,
    clear: bool = True,
) -> str:
    if clear:
        client.cookies.clear()
    token = await storage.create_session(
        username, is_admin=is_admin, role=role, auth_provider=auth_provider
    )
    client.cookies.set("rootcoz_session", token)
    return token


def _google_callback(
    client,
    *,
    claims: ClaimSet | None = None,
    next_path: str = "/report/1",
    mode: str = sso_state.MODE_LOGIN,
    link_to: str = "",
):
    sealed, state = _sealed(next_path=next_path, mode=mode, link_to=link_to)
    client.cookies.set(sso_state.STATE_COOKIE, sealed)
    with patch.object(
        GoogleProvider, "exchange", return_value=claims or _claims(), autospec=True
    ):
        return client.get(
            f"/api/auth/sso/google/callback?code=abc&state={state}",
            follow_redirects=False,
        )


async def _count(query: str, params: tuple = ()) -> int:
    async with storage._connect_db() as db:
        cursor = await db.execute(query, params)
        return int((await cursor.fetchone())["n"])


async def _audit_actions(temp_db_path: Path) -> list[dict]:
    with patch.object(storage, "DB_PATH", temp_db_path):
        return (await storage.list_audit_events(limit=200))["events"]


async def _last_logout_reason(temp_db_path: Path) -> str | None:
    rows = [
        r for r in await _audit_actions(temp_db_path) if r["action"] == "auth.logout"
    ]
    return rows[-1]["details"]["idp_logout"] if rows else None


async def _last_sso_refusal(temp_db_path: Path) -> dict:
    rows = [
        r
        for r in await _audit_actions(temp_db_path)
        if r["action"] == "auth.sso_login_failed"
    ]
    return rows[0] if rows else {}


def _github_transport(*, emails: object, user: dict | None = None):
    seen: list[httpx.Request] = []
    default_user = {"id": 42, "login": "rnetser", "email": "old@example.com"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "gho_token"})
        if request.url.path == "/user/emails":
            return httpx.Response(200, json=emails)
        if request.url.path == "/user":
            return httpx.Response(200, json=user if user is not None else default_user)
        return httpx.Response(404, json={"message": "not found"})

    return httpx.MockTransport(handler), seen


def _openshift_transport(user: dict, identities: dict | None = None):
    seen: list[httpx.Request] = []
    prefix = "/apis/user.openshift.io/v1/identities/"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "sha256~token"})
        if request.url.path == "/apis/user.openshift.io/v1/users/~":
            return httpx.Response(200, json=user)
        if request.url.path.startswith(prefix):
            found = (identities or {}).get(request.url.path[len(prefix) :])
            return (
                httpx.Response(200, json=found)
                if found is not None
                else httpx.Response(404, json={"kind": "Status"})
            )
        return httpx.Response(404, json={"kind": "Status"})

    return httpx.MockTransport(handler), seen


def _openshift_provider() -> OpenShiftProvider:
    return OpenShiftProvider(
        client_id="id",
        client_secret="secret",  # pragma: allowlist secret
        issuer="https://oauth-openshift.apps.example.com",
        api_url="https://api.example.com:6443",
    )


def _signed_id_token(
    *,
    issuer: str = GoogleProvider.issuer,
    audience: object = "test-client-id",
    expires_in: int = 300,
    nonce: str = "attempt-nonce",
    overrides: dict[str, object] | None = None,
    key_label: str = "primary",
) -> tuple[str, KeySet]:
    key, key_set = _rsa_keypair(key_label)
    now = int(time.time())
    claims: dict[str, object] = {
        "iss": issuer,
        "aud": audience,
        "sub": "sub-1",
        "email": "alice@example.com",
        "nonce": nonce,
        "exp": now + expires_in,
        "iat": now,
    }
    for name, value in (overrides or {}).items():
        if value is None:
            claims.pop(name, None)
        else:
            claims[name] = value
    return jose_jwt.encode(
        {"alg": "RS256", "kid": f"k-{key_label}"}, claims, key
    ), key_set


async def _verify(
    token: str,
    key_set: object,
    nonce: str = "attempt-nonce",
    provider: OIDCProvider | None = None,
) -> dict:
    provider = provider or GoogleProvider(
        client_id="test-client-id",
        client_secret="s",  # pragma: allowlist secret
        issuer=GoogleProvider.issuer,
    )
    with patch.object(type(provider), "_jwks_for", return_value=key_set, autospec=True):
        return await provider._verify_id_token(
            {"jwks_uri": f"{provider.issuer}/jwks"}, token, nonce
        )


def _start_device(client, **body: object) -> dict:
    resp = client.post("/api/auth/sso/device/start", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _approve(client, user_code: str, headers: dict[str, str] | None = None):
    return client.post(
        "/api/auth/sso/device/approve",
        json={"user_code": user_code},
        headers=_SAME_ORIGIN if headers is None else headers,
    )


def _poll(client, device_code: str) -> dict:
    return client.post(
        "/api/auth/sso/device/poll", json={"device_code": device_code}
    ).json()


async def _insert_legacy_admin_row() -> None:
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO users (username, api_key_hash, role) VALUES ('admin', NULL, 'operator')"
        )
        await db.commit()


# -- Provider configuration, registry, navigation, and state sealing ----------


def test_provider_registry_metadata_and_route_operations() -> None:
    """Registry, storage, verification flags, and OpenAPI link/login ops agree."""
    from rootcoz.main import app

    assert storage.SSO_PROVIDERS == SSO_PROVIDERS
    assert set(PROVIDER_BY_NAME) == set(SSO_PROVIDERS)
    assert GoogleProvider.issuer == "https://accounts.google.com"
    assert RedHatSSOProvider.name == "redhat"

    for name, asserts in (
        ("google", True),
        ("github", True),
        ("openshift", False),
        ("redhat", True),
    ):
        assert (
            PROVIDER_BY_NAME[name].__dict__.get("asserts_email_verified", asserts)
            is asserts
        )

    assert {
        n
        for n, cls in PROVIDER_BY_NAME.items()
        if getattr(cls, "email_is_authoritative", False)
    } == {"openshift"}

    routes = [
        r
        for r in app.routes
        if getattr(r, "path", "") == "/api/auth/sso/{provider}/login"
    ]
    assert {
        r.operation_id: r.endpoint.__name__
        for r in routes
        if getattr(r, "operation_id", None)
    } == {"ssoLogin": "sso_login", "ssoLinkStart": "sso_link_start"}


def test_provider_configuration_completeness_and_whitespace_stripping() -> None:
    """Half-configured or whitespace-only credentials offer nothing; valid pairs strip cleanly."""
    for env in (build_test_env(), _BLANK_SSO_ENV):
        s = _settings(env)
        assert configured_providers(s) == []
        for name in ("google", "github", "openshift", "redhat", "nope"):
            assert get_provider(name, s) is None

    assert (
        _settings(
            build_test_env(SSO_GOOGLE_CLIENT_SECRET="   ")  # pragma: allowlist secret
        ).sso_google_client_secret
        is None
    )
    real = _settings(
        build_test_env(
            SSO_GOOGLE_CLIENT_SECRET="  s3cret-value  "  # pragma: allowlist secret
        )
    )
    assert isinstance(real.sso_google_client_secret, SecretStr)
    assert real.sso_google_client_secret.get_secret_value() == "s3cret-value"

    full = _settings(
        build_test_env(
            SSO_GITHUB_CLIENT_ID="gh-id",
            SSO_GITHUB_CLIENT_SECRET="gh-secret",  # pragma: allowlist secret
            SSO_OPENSHIFT_CLIENT_ID="ocp-id",
            SSO_OPENSHIFT_CLIENT_SECRET="ocp-secret",  # pragma: allowlist secret
            SSO_OPENSHIFT_ISSUER="https://oauth-openshift.apps.example.com",
            SSO_OPENSHIFT_API_URL="https://api.example.com:6443",
            SSO_REDHAT_CLIENT_ID="rh-id",
            SSO_REDHAT_CLIENT_SECRET="rh-secret",  # pragma: allowlist secret
            SSO_REDHAT_ISSUER=_REDHAT_REALM,
        )
    )
    assert [p.name for p in configured_providers(full)] == [
        "github",
        "openshift",
        "redhat",
    ]
    assert get_provider("openshift", full) is not None
    assert get_provider("redhat", full).issuer == _REDHAT_REALM

    for partial in (
        build_test_env(
            SSO_OPENSHIFT_CLIENT_ID="ocp-id",
            SSO_OPENSHIFT_CLIENT_SECRET="ocp-secret",  # pragma: allowlist secret
            SSO_OPENSHIFT_API_URL="https://api.example.com:6443",
        ),
        build_test_env(
            SSO_OPENSHIFT_CLIENT_ID="ocp-id",
            SSO_OPENSHIFT_CLIENT_SECRET="ocp-secret",  # pragma: allowlist secret
            SSO_OPENSHIFT_ISSUER="https://oauth-openshift.apps.example.com",
        ),
        build_test_env(SSO_GITHUB_CLIENT_ID="gh-id"),
    ):
        s = _settings(partial)
        assert configured_providers(s) == []
        assert OpenShiftProvider.from_settings(s) is None
        assert GitHubProvider.from_settings(s) is None


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, {"providers": [], "browser_login": False}),
        (_BLANK_SSO_ENV, {"providers": [], "browser_login": True}),
        (
            _SSO_ENV,
            {
                "providers": [{"name": "google", "display_name": "Google"}],
                "browser_login": True,
            },
        ),
    ],
)
def test_providers_endpoint_lists_only_usable_providers(
    temp_db_path: Path, env: dict[str, str], expected: dict
) -> None:
    """``/api/auth/sso/providers`` omits unconfigured and whitespace-only providers."""
    for client in make_app_client(temp_db_path, env):
        assert client.get("/api/auth/sso/providers").json() == expected


@pytest.mark.parametrize(
    ("url", "allow_loopback", "expected"),
    [
        ("https://idp.example.com/logout", False, True),
        ("http://idp.example.com/logout", True, False),
        ("http://localhost:8443/logout", True, True),
        ("http://127.0.0.1/logout", True, True),
        ("https://u:p@idp.example.com/logout", True, False),  # pragma: allowlist secret
        ("https://idp.example.com/logout#frag", True, False),
        ("https://idp.example.com/logout\n", True, False),
        ("javascript:alert(1)", True, False),
        ("https://[::1/x", True, False),
        ("", True, False),
    ],
)
def test_navigation_url_predicate(
    url: str, allow_loopback: bool, expected: bool
) -> None:
    assert is_safe_navigation_url(url, allow_loopback_http=allow_loopback) is expected


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sso_openshift_issuer", "oauth-openshift.apps.example.com"),
        ("sso_openshift_issuer", "ftp://example.com"),
        ("sso_openshift_issuer", "http://oauth-openshift.apps.example.com"),
        ("sso_openshift_api_url", "api.example.com:6443"),
        ("sso_openshift_api_url", "ftp://api.example.com:6443"),
        ("sso_openshift_api_url", "http://api.example.com:6443"),
        ("sso_redhat_issuer", "sso.redhat.com/auth/realms/x"),
        ("sso_redhat_issuer", "http://sso.redhat.com/auth/realms/x"),
    ],
)
def test_malformed_issuer_or_api_url_refused_in_settings(
    field: str, value: str
) -> None:
    with pytest.raises(ValidationError, match="http"):
        Settings.model_validate({field: value})


def test_plaintext_origin_disables_openshift_at_runtime_except_loopback() -> None:
    """Bypassed plaintext DB rows are refused at runtime; localhost dev stays allowed."""
    base = get_settings().model_copy(
        update={
            "sso_openshift_client_id": "ocp-id",
            "sso_openshift_client_secret": SecretStr(
                "ocp-secret"  # pragma: allowlist secret
            ),
            "sso_openshift_issuer": "https://oauth-openshift.apps.example.com",
            "sso_openshift_api_url": "https://api.example.com:6443",
        }
    )
    assert (
        OpenShiftProvider.from_settings(
            base.model_copy(
                update={
                    "sso_openshift_issuer": "http://oauth-openshift.apps.example.com"
                }
            )
        )
        is None
    )
    assert (
        OpenShiftProvider.from_settings(
            base.model_copy(
                update={"sso_openshift_api_url": "http://api.example.com:6443"}
            )
        )
        is None
    )
    assert (
        OpenShiftProvider.from_settings(
            base.model_copy(
                update={
                    "sso_openshift_issuer": "http://localhost:8443",
                    "sso_openshift_api_url": "http://localhost:6443",
                }
            )
        )
        is not None
    )


def test_state_cookie_sealing_and_rejection() -> None:
    """Sealed state cookies bind provider, reject plaintext/purpose/expiry/non-ASCII."""
    pack = lambda s: base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")
    sealed, state = _sealed()
    attempt = sso_state.open_attempt(sealed, provider="google")
    assert (attempt.state, attempt.next_path) == (state, "/report/1")
    assert attempt.code_verifier not in sealed and attempt.nonce

    payload = {
        "purpose": "rootcoz.sso.login_attempt",
        "provider": "google",
        "state": "s",
        "verifier": "v",
        "nonce": "n",
        "next": "/",
        "issued_at": int(time.time()),
        "ttl": 600,
    }
    for cookie_val, provider, match in (
        (sealed, "github", "another provider"),
        ("", "google", "missing"),
        (pack(json.dumps(payload)), "google", "not sealed"),
        (
            pack(encrypt_value(json.dumps({**payload, "purpose": "other"}))),
            "google",
            "something else",
        ),
        (
            pack(encrypt_value(json.dumps({**payload, "issued_at": 1, "ttl": 60}))),
            "google",
            "expired",
        ),
    ):
        with pytest.raises(sso_state.StateError, match=match):
            sso_state.open_attempt(cookie_val, provider=provider)

    for bad_unicode in ("héllo", "中文", "abc\u00ff"):
        with pytest.raises(sso_state.StateError, match="unreadable"):
            sso_state._unpack(bad_unicode)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/report/1", "/report/1"),
        ("/report/1?x=1", "/report/1?x=1"),
        ("/settings", "/settings"),
        ("/", "/"),
        ("https://evil.example/x", "/"),
        ("//evil.example", "/"),
        ("/\\evil.example", "/"),
        ("\\\\evil", "/"),
        ("", "/"),
        ("/" + "x" * 600, "/"),
        ("/%09/evil", "/"),
        ("/\t/evil", "/"),
        ("/a\tb", "/"),
        ("/report/\x7f1", "/"),
        ("/a\nb", "/"),
        ("/a\rb", "/"),
        ("/report/1\n", "/"),
        ("\n", "/"),
        ("\r", "/"),
    ],
)
def test_post_login_destination_sanitization(raw: str, expected: str) -> None:
    """Cross-origin, scheme-relative, oversized, and control-char destinations collapse to ``/``."""
    assert sso_state.safe_next(unquote(raw)) == expected


async def test_tabbed_destination_never_reaches_redirect_sink(
    temp_db_path: Path,
) -> None:
    """``?next=/%09/evil`` is stripped to ``/`` when sealed so callback never redirects to ``//evil``."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("ruthn")
        await _add_id("ruthn", "google", "sub-1")
        with patch.object(
            GoogleProvider,
            "authorization_url",
            return_value=_GOOGLE_AUTH_URL,
            autospec=True,
        ):
            started = client.get(
                "/api/auth/sso/google/login?next=/%09/evil", follow_redirects=False
            )
        attempt = sso_state.open_attempt(
            started.cookies.get(sso_state.STATE_COOKIE), provider="google"
        )
        assert attempt.next_path == "/"
        with patch.object(
            GoogleProvider, "exchange", return_value=_claims(), autospec=True
        ):
            resp = client.get(
                f"/api/auth/sso/google/callback?code=abc&state={attempt.state}",
                follow_redirects=False,
            )
        assert (resp.status_code, resp.headers["location"]) == (303, "/")


# -- HTTP helper, GitHub, OpenShift, and Red Hat SSO providers ----------------


async def test_http_helper_checks_status_and_shape() -> None:
    """``request_json`` accepts matching object/array shapes and refuses 500, non-JSON, or wrong shape."""

    async def run(handler, *, expect: str = "object"):
        with _mock_httpx(httpx.MockTransport(handler)):
            return await request_json(
                "GET", "https://api.github.com/x", reason="r", expect=expect
            )

    assert await run(lambda _: httpx.Response(200, json={"a": 1})) == {"a": 1}
    assert await run(lambda _: httpx.Response(200, json=[1, 2]), expect="array") == [
        1,
        2,
    ]
    for handler, expect in (
        (lambda _: httpx.Response(500, json={}), "object"),
        (lambda _: httpx.Response(200, text="not json"), "object"),
        (lambda _: httpx.Response(200, json=[1]), "object"),
        (lambda _: httpx.Response(200, json={"a": 1}), "array"),
    ):
        with pytest.raises(AuthError) as exc:
            await run(handler, expect=expect)
        assert exc.value.reason == "r"


async def test_github_provider_auth_url_email_selection_and_error() -> None:
    """GitHub requests ``user:email``, picks primary verified email regardless of order, and rejects error tokens."""
    provider = GitHubProvider(
        client_id="id",
        client_secret="secret",  # pragma: allowlist secret
    )
    url = await provider.authorization_url(
        redirect_uri="https://x/cb", state="st", code_challenge="", nonce=""
    )
    assert url.startswith(GitHubProvider.authorize_endpoint)
    assert (
        "user%3Aemail" in url
        and "state=st" in url
        and "redirect_uri=https%3A%2F%2Fx%2Fcb" in url
    )

    transport, seen = _github_transport(
        emails=[
            {"email": "old@example.com", "primary": False, "verified": False},
            {"email": "secondary@redhat.com", "primary": False, "verified": True},
            {"email": "primary@redhat.com", "primary": True, "verified": True},
        ]
    )
    with _mock_httpx(transport):
        claims = await provider.exchange(
            code="c", code_verifier="", redirect_uri="https://x/cb", nonce=""
        )
    assert (claims.subject, claims.username_hint, claims.email) == (
        "42",
        "rnetser",
        "primary@redhat.com",
    )
    assert claims.claims["email_verified"] is True
    token_req = next(r for r in seen if r.url.path == "/login/oauth/access_token")
    assert "grant_type" not in token_req.content.decode()
    assert token_req.headers.get("accept") == "application/json"
    assert (
        next(r for r in seen if r.url.path == "/user/emails").headers.get(
            "authorization"
        )
        == "Bearer gho_token"
    )

    unverified_t, _ = _github_transport(
        emails=[{"email": "unverified@example.com", "primary": True, "verified": False}]
    )
    with _mock_httpx(unverified_t):
        unverified = await provider.exchange(
            code="c", code_verifier="", redirect_uri="https://x/cb", nonce=""
        )
    assert unverified.claims["email_verified"] is False and unverified.email is None
    assert unverified.claims["email"] == "old@example.com"

    err_t = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"error": "bad_verification_code"})
    )
    with _mock_httpx(err_t), pytest.raises(AuthError) as exc:
        await provider.exchange(
            code="c", code_verifier="", redirect_uri="https://x/cb", nonce=""
        )
    assert exc.value.reason == "exchange_failed"


async def test_openshift_api_lookup_url_encoding_and_403_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """OpenShift uses OAuth host for token, API host for user/identity, encodes URL segments, and warns on 403."""
    special = "oidc:b#o?b/x"
    transport, seen = _openshift_transport(
        {"metadata": {"uid": "u-1", "name": "alice"}, "identities": [special]},
        {special: {"extra": {"email": ["alice@example.com"]}}},
    )
    with _mock_httpx(transport):
        claims = await _openshift_provider().exchange(
            code="c", code_verifier="", redirect_uri="https://x/cb", nonce=""
        )
    assert (claims.subject, claims.username_hint, claims.email) == (
        "u-1",
        "alice",
        "alice@example.com",
    )
    assert claims.email_is_authoritative is True
    assert (
        next(r for r in seen if r.url.path == "/oauth/token").url.host
        == "oauth-openshift.apps.example.com"
    )
    user_req = next(r for r in seen if r.url.path.endswith("/users/~"))
    assert (user_req.url.host, user_req.url.port) == ("api.example.com", 6443)
    assert user_req.headers["authorization"] == "Bearer sha256~token"
    id_req = next(r for r in seen if "/identities/" in r.url.path)
    assert id_req.url.host == "api.example.com" and id_req.url.raw_path.endswith(
        b"oidc%3Ab%23o%3Fb%2Fx"
    )

    def handler_403(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "sha256~token"})
        if request.url.path.endswith("/users/~"):
            return httpx.Response(
                200,
                json={
                    "metadata": {"uid": "u-403", "name": "forbid"},
                    "identities": ["oidc:forbidden"],
                },
            )
        return httpx.Response(403, json={"kind": "Status", "message": "forbidden"})

    ocp_logger = openshift_module.logger
    old_prop = ocp_logger.propagate
    ocp_logger.propagate = True
    try:
        with (
            _mock_httpx(httpx.MockTransport(handler_403)),
            caplog.at_level(logging.WARNING, logger=ocp_logger.name),
        ):
            c403 = await _openshift_provider().exchange(
                code="c", code_verifier="", redirect_uri="https://x/cb", nonce=""
            )
    finally:
        ocp_logger.propagate = old_prop
    assert c403.subject == "u-403" and c403.email is None
    assert any(
        "identity lookup failed" in r.message and "user:info" in r.message
        for r in caplog.records
        if r.levelno >= logging.WARNING
    )


@pytest.mark.parametrize(
    "user",
    [
        {"metadata": [1]},
        {"metadata": "u-1"},
        {"identities": ["oidc:alice"]},
        {"metadata": {"name": "alice"}},
        {"metadata": {"uid": "", "name": "alice"}},
    ],
)
async def test_openshift_missing_or_malformed_uid_refused(user: dict) -> None:
    transport, _ = _openshift_transport(user)
    with _mock_httpx(transport), pytest.raises(AuthError) as exc:
        await _openshift_provider().exchange(
            code="c", code_verifier="", redirect_uri="https://x/cb", nonce=""
        )
    assert exc.value.reason == "no_subject"


@pytest.mark.parametrize(
    ("user", "identities"),
    [
        ({"metadata": {"uid": "u-1"}}, {}),
        ({"metadata": {"uid": "u-1"}, "identities": "oidc:alice"}, {}),
        ({"metadata": {"uid": "u-1"}, "identities": [None, 7, ""]}, {}),
        ({"metadata": {"uid": "u-1"}, "identities": ["oidc:gone"]}, {}),
        ({"metadata": {"uid": "u-1"}, "identities": ["oidc:a"]}, {"oidc:a": {}}),
        (
            {"metadata": {"uid": "u-1"}, "identities": ["oidc:a"]},
            {"oidc:a": {"email": 1, "extra": [1]}},
        ),
    ],
)
async def test_openshift_malformed_optional_identity_skipped(
    user: dict, identities: dict
) -> None:
    transport, _ = _openshift_transport(user, identities)
    with _mock_httpx(transport):
        claims = await _openshift_provider().exchange(
            code="c", code_verifier="", redirect_uri="https://x/cb", nonce=""
        )
    assert claims.subject == "u-1" and claims.email is None


async def test_recycled_openshift_username_with_new_uid_is_distinct_identity(
    temp_db_path: Path,
) -> None:
    """Identity binding is on immutable ``metadata.uid``, never ``metadata.name``."""
    for client in make_app_client(temp_db_path, _OPENSHIFT_ENV):
        ticket = await _ticket(
            client, provider="openshift", subject="uid-old", suggested="alice"
        )
        assert (
            client.post(
                "/api/auth/sso/create", json={"ticket": ticket, "username": "alice"}
            ).status_code
            == 200
        )
        transport, _ = _openshift_transport(
            {"metadata": {"uid": "uid-new", "name": "alice"}}
        )
        with _mock_httpx(transport):
            claims = await _openshift_provider().exchange(
                code="c", code_verifier="", redirect_uri="https://x/cb", nonce=""
            )
        choice = await auth_identity.resolve("openshift", claims, get_settings())
        assert (
            isinstance(choice, auth_identity.LoginChoice)
            and choice.suggested_username == "alice"
        )


async def test_redhat_sso_login_end_to_end_against_realm(temp_db_path: Path) -> None:
    """Keycloak serves discovery under the realm path and verifies RS256 ID tokens."""
    oidc_module._reset_discovery_cache()
    id_token, key_set = _signed_id_token(
        issuer=_REDHAT_REALM,
        audience="redhat-client",
        nonce="n-1",
        overrides={
            "sub": "rh-1",
            "email": "alice@redhat.com",
            "preferred_username": "alice",
        },
    )
    jwks = key_set.as_dict(private=False)
    doc = {
        "issuer": _REDHAT_REALM,
        "authorization_endpoint": f"{_REDHAT_REALM}/protocol/openid-connect/auth",
        "token_endpoint": f"{_REDHAT_REALM}/protocol/openid-connect/token",
        "jwks_uri": f"{_REDHAT_REALM}/protocol/openid-connect/certs",
    }
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json=doc)
        if request.url.path.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"id_token": id_token})
        if request.url.path.endswith("/protocol/openid-connect/certs"):
            return httpx.Response(200, json=jwks)
        return httpx.Response(404, json={})

    for _client in make_app_client(temp_db_path, _REDHAT_ENV):
        with _mock_httpx(httpx.MockTransport(handler)):
            claims = await get_provider("redhat", get_settings()).exchange(
                code="c",
                code_verifier="v",
                redirect_uri="https://rootcoz.example/api/auth/sso/redhat/callback",
                nonce="n-1",
            )
        assert (claims.subject, claims.email) == ("rh-1", "alice@redhat.com")
        assert isinstance(
            await auth_identity.resolve("redhat", claims, get_settings()),
            auth_identity.LoginChoice,
        )

    assert (
        next(
            r for r in seen if r.url.path.endswith("/.well-known/openid-configuration")
        ).url.path
        == "/auth/realms/redhat-external/.well-known/openid-configuration"
    )
    assert (
        next(
            r for r in seen if r.url.path.endswith("/protocol/openid-connect/token")
        ).url.host
        == "sso.redhat.com"
    )
    oidc_module._reset_discovery_cache()


async def test_unlinked_identity_suggests_safe_name_and_heals_orphan(
    temp_db_path: Path,
) -> None:
    """Unlinked logins create nothing, never suggest reserved names, and heal orphaned links."""
    for _client in make_app_client(temp_db_path, _SSO_ENV):
        choice = await auth_identity.resolve("google", _claims(), get_settings())
        assert isinstance(choice, auth_identity.LoginChoice)
        assert (choice.suggested_username, choice.email) == (
            "alice",
            "alice@example.com",
        )
        assert await _count("SELECT COUNT(*) AS n FROM users") == 0

        for hint in ("admin", "rootcoz-ai", "re-analyze"):
            c = await auth_identity.resolve(
                "google", _claims(username_hint=hint, email=None), get_settings()
            )
            assert (
                isinstance(c, auth_identity.LoginChoice) and c.suggested_username == ""
            )
        assert (
            await auth_identity.resolve(
                "google",
                _claims(username_hint="admin", email="alice@example.com"),
                get_settings(),
            )
        ).suggested_username == "alice"

        await storage.create_user_with_identity(
            "alice",
            provider="google",
            subject="sub-1",
            email="alice@example.com",
            status="active",
            role="reviewer",
            created_via="google",
        )
        async with storage._connect_db() as db:
            await db.execute("DELETE FROM users WHERE username = 'alice'")
            await db.commit()

        assert isinstance(
            await auth_identity.resolve("google", _claims(), get_settings()),
            auth_identity.LoginChoice,
        )
        assert await storage.get_user_identity("google", "sub-1") is None
        assert await _count("SELECT COUNT(*) AS n FROM user_identities") == 0
        await storage.create_user_with_identity(
            "alice",
            provider="google",
            subject="sub-1",
            email="alice@example.com",
            status="active",
            role="reviewer",
            created_via="google",
        )


# -- Domain allow-list (SSO_ALLOWED_DOMAINS) ----------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", frozenset()),
        ("   ", frozenset()),
        ("@RedHat.com", frozenset({"redhat.com"})),
        ("redhat.com.", frozenset({"redhat.com"})),
        ("a.com, B.com ", frozenset({"a.com", "b.com"})),
        ("a.com,,b.com", frozenset({"a.com", "b.com"})),
    ],
)
def test_domain_list_normalization(raw: str, expected: frozenset[str]) -> None:
    assert normalize_domain_list(raw) == expected
    assert (
        Settings.model_validate({"sso_allowed_domains": raw}).sso_allowed_domains_set
        == expected
    )


@pytest.mark.parametrize(
    "raw",
    [
        "*",
        "*.redhat.com",
        "https://redhat.com",
        "redhat.com/x",
        "red hat.com",
        ".redhat.com",
        ",",
        ",,",
        "@",
    ],
)
def test_malformed_domain_list_refused(raw: str) -> None:
    with pytest.raises(ValueError, match="Invalid SSO domain entry"):
        normalize_domain_list(raw)
    with pytest.raises(ValidationError, match="Invalid SSO domain entry"):
        Settings.model_validate({"sso_allowed_domains": raw})


async def test_domain_allow_list_matching_and_verification(temp_db_path: Path) -> None:
    """Domain allow-list checks exact/subdomain match plus verified or authoritative email."""
    cases = [
        ("google", "redhat.com", "alice@redhat.com", True, True, False, None),
        ("google", "redhat.com", "alice@eng.redhat.com", True, True, False, None),
        ("google", "redhat.com", "alice@REDHAT.com", True, True, False, None),
        ("google", "@redhat.com", "alice@redhat.com", True, True, False, None),
        ("google", "", "alice@anything.example", True, True, False, None),
        (
            "google",
            "redhat.com",
            "alice@notredhat.com",
            True,
            True,
            False,
            "domain_not_allowed",
        ),
        (
            "google",
            "redhat.com",
            "alice@redhat.com.evil.io",
            True,
            True,
            False,
            "domain_not_allowed",
        ),
        (
            "google",
            "redhat.com",
            "alice@redhat.co",
            True,
            True,
            False,
            "domain_not_allowed",
        ),
        (
            "google",
            "redhat.com",
            "alice@gmail.com",
            True,
            True,
            False,
            "domain_not_allowed",
        ),
        (
            "google",
            "redhat.com",
            "alice@redhat.com",
            False,
            True,
            False,
            "email_not_verified",
        ),
        (
            "google",
            "redhat.com",
            "alice@redhat.com",
            None,
            True,
            False,
            "email_not_verified",
        ),
        ("google", "redhat.com", None, True, True, False, "domain_not_allowed"),
        ("google", "redhat.com", None, True, True, True, "domain_not_allowed"),
        ("openshift", "redhat.com", "alice@redhat.com", None, False, True, None),
        (
            "openshift",
            "redhat.com",
            "alice@gmail.com",
            None,
            False,
            True,
            "domain_not_allowed",
        ),
        (
            "openshift",
            "redhat.com",
            "alice@redhat.com",
            None,
            False,
            False,
            "email_not_verified",
        ),
    ]
    for _client in make_app_client(temp_db_path, _SSO_ENV):
        for provider, allowed, email, ev, asserts, auth, expected_err in cases:
            settings = get_settings().model_copy(
                update={"sso_allowed_domains": allowed}
            )
            claims = _claims(
                email=email,
                email_verified=ev,
                asserts_email_verified=asserts,
                email_is_authoritative=auth,
            )
            if expected_err is None:
                assert isinstance(
                    await auth_identity.resolve(provider, claims, settings),
                    auth_identity.LoginChoice,
                )
            else:
                with pytest.raises(AuthError) as exc:
                    await auth_identity.resolve(provider, claims, settings)
                assert exc.value.reason == expected_err


async def test_unlisted_domain_callback_refused_and_audited_without_pii(
    temp_db_path: Path,
) -> None:
    """Unlisted domain creates no account and logs provider + reason without email/domain PII."""
    for client in make_app_client(
        temp_db_path, dict(_SSO_ENV, SSO_ALLOWED_DOMAINS="redhat.com")
    ):
        resp = _google_callback(client, claims=_claims(email="alice@gmail.com"))
        assert (resp.status_code, resp.headers["location"]) == (
            303,
            "/login?sso_error=domain_not_allowed",
        )
        assert await _count("SELECT COUNT(*) AS n FROM users") == 0

    rows = [
        r
        for r in await _audit_actions(temp_db_path)
        if r["action"] == "auth.sso_login_failed"
    ]
    assert len(rows) == 1 and rows[0]["outcome"] == "denied"
    assert rows[0]["details"] == {"provider": "google", "reason": "domain_not_allowed"}
    assert "alice@gmail.com" not in json.dumps(rows) and "gmail.com" not in json.dumps(
        rows
    )


async def test_revoking_domain_cuts_off_linked_account_and_in_flight_ticket(
    temp_db_path: Path,
) -> None:
    """Domain revocation cuts off both already-linked accounts and in-flight tickets."""
    for client in make_app_client(
        temp_db_path, dict(_SSO_ENV, SSO_ALLOWED_DOMAINS="redhat.com")
    ):
        # Already-linked account works while domain is allowed.
        await storage.create_user("linked-u")
        await _add_id("linked-u", "google", "sub-linked", email="linked@redhat.com")
        assert isinstance(
            await auth_identity.resolve(
                "google",
                _claims(subject="sub-linked", email="linked@redhat.com"),
                get_settings(),
            ),
            auth_identity.IdentityResolution,
        )
        # In-flight ticket minted before revocation.
        ticket = await _ticket(client, subject="sub-new", email="alice@redhat.com")

        # Admin tightens SSO_ALLOWED_DOMAINS live (no restart).
        assert (
            client.put(
                "/api/admin/settings",
                json={"settings": {"sso_allowed_domains": "example.org"}},
                headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
            ).status_code
            == 200
        )

        # In-flight ticket refused and creates no user; linked account also cut off.
        assert (
            client.post(
                "/api/auth/sso/create", json={"ticket": ticket, "username": "alice"}
            ).status_code
            == 403
        )
        assert await storage.get_user_by_username("alice") is None
        with pytest.raises(AuthError) as exc:
            await auth_identity.resolve(
                "google",
                _claims(subject="sub-linked", email="linked@redhat.com"),
                get_settings(),
            )
        assert exc.value.reason == "domain_not_allowed"


async def test_domain_policy_does_not_affect_key_logins(temp_db_path: Path) -> None:
    """API-key and bootstrap admin logins bypass ``SSO_ALLOWED_DOMAINS``."""
    for client in make_app_client(
        temp_db_path, dict(_SSO_ENV, SSO_ALLOWED_DOMAINS="redhat.com")
    ):
        _, raw_key = await storage.create_user("alice")
        assert (
            client.post(
                "/api/auth/login", json={"username": "alice", "api_key": raw_key}
            ).status_code
            == 200
        )
        assert client.get("/api/auth/me").status_code == 200
        admin = client.post(
            "/api/auth/login", json={"username": "admin", "api_key": _ADMIN_KEY}
        )
        assert admin.status_code == 200 and admin.json()["is_admin"] is True


# -- OIDC discovery, JWKS, and ID-token verification --------------------------


def test_discovery_reset_clears_metadata_and_jwks_caches() -> None:
    oidc_module._METADATA_CACHE["https://idp.example"] = (0.0, {})
    oidc_module._JWKS_CACHE["https://idp.example"] = (0.0, {})
    oidc_module._reset_discovery_cache()
    assert not oidc_module._METADATA_CACHE and not oidc_module._JWKS_CACHE


async def test_oidc_discovery_accepts_and_caches_valid_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matching issuer (including trailing slash) caches; Google's multi-host endpoints pass."""
    oidc_module._reset_discovery_cache()
    rh_doc = {
        "issuer": "https://idp.example/",
        "authorization_endpoint": "https://idp.example/auth",
        "token_endpoint": "https://idp.example/token",
        "jwks_uri": "https://idp.example/jwks",
    }
    fetches = 0

    async def counted(*_a: object, **_kw: object) -> dict:
        nonlocal fetches
        fetches += 1
        return rh_doc

    monkeypatch.setattr(oidc_module, "request_json", counted)
    rh = RedHatSSOProvider(
        client_id="cid",
        client_secret="secret",  # pragma: allowlist secret
        issuer="https://idp.example",
    )
    assert (
        await rh.metadata() is rh_doc and await rh.metadata() is rh_doc and fetches == 1
    )

    oidc_module._reset_discovery_cache()
    g_doc = {
        "issuer": "https://accounts.google.com",
        "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_endpoint": "https://oauth2.googleapis.com/token",
        "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
    }
    monkeypatch.setattr(oidc_module, "request_json", _returning(g_doc))
    google = GoogleProvider(
        client_id="cid",
        client_secret="secret",  # pragma: allowlist secret
        issuer="https://accounts.google.com",
    )
    assert await google.metadata() is g_doc


@pytest.mark.parametrize(
    ("provider_cls", "issuer", "overrides", "msg_substr"),
    [
        (
            RedHatSSOProvider,
            "https://idp.example",
            {"issuer": "https://evil.example"},
            "",
        ),
        (RedHatSSOProvider, "https://idp.example", {"issuer": None}, "issuer"),
        (
            RedHatSSOProvider,
            "https://idp.example",
            {"token_endpoint": "http://idp.example/token"},
            "",
        ),
        (
            RedHatSSOProvider,
            "https://idp.example",
            {"token_endpoint": "https://169.254.169.254/latest"},
            "",
        ),
        (
            RedHatSSOProvider,
            "https://idp.example",
            {"jwks_uri": "http://127.0.0.1:9100/sessions"},
            "",
        ),
        (
            RedHatSSOProvider,
            "https://idp.example",
            {"token_endpoint": "https://evil.example/token"},
            "",
        ),
        (
            GoogleProvider,
            "https://accounts.google.com",
            {"token_endpoint": "https://127.0.0.1/token"},
            "",
        ),
        (
            GoogleProvider,
            "https://accounts.google.com",
            {"jwks_uri": "https://evil.example/jwks"},
            "",
        ),
    ],
)
async def test_oidc_discovery_refuses_bad_issuer_or_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    provider_cls: type[OIDCProvider],
    issuer: str,
    overrides: dict[str, object],
    msg_substr: str,
) -> None:
    """Discovery rejects missing/mismatched issuer, plaintext, loopback, and cross-origin endpoints without caching."""
    oidc_module._reset_discovery_cache()
    doc: dict[str, object] = (
        {
            "issuer": "https://accounts.google.com",
            "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_endpoint": "https://oauth2.googleapis.com/token",
            "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
        }
        if provider_cls is GoogleProvider
        else {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/auth",
            "token_endpoint": f"{issuer}/token",
            "jwks_uri": f"{issuer}/jwks",
        }
    )
    for k, v in overrides.items():
        doc.pop(k, None) if v is None else doc.__setitem__(k, v)

    monkeypatch.setattr(oidc_module, "request_json", _returning(doc))
    provider = provider_cls(
        client_id="cid",
        client_secret="secret",  # pragma: allowlist secret
        issuer=issuer,
    )
    with pytest.raises(AuthError) as exc:
        await provider.metadata()
    assert exc.value.reason == "discovery_failed"
    if msg_substr:
        assert msg_substr in str(exc.value)
    assert provider.issuer not in oidc_module._METADATA_CACHE


@pytest.mark.parametrize(
    ("broken_doc", "msg_substr"), [({}, "key list"), ({"keys": [{"kty": "nope"}]}, "")]
)
async def test_oidc_jwks_broken_documents_refused_and_never_cached(
    monkeypatch: pytest.MonkeyPatch, broken_doc: dict, msg_substr: str
) -> None:
    """Broken JWKS documents fail with ``jwks_failed`` and are never cached."""
    oidc_module._reset_discovery_cache()
    jwks_uri = "https://idp.example/jwks"
    fetches = 0

    async def counting(*_a: object, **_kw: object) -> dict:
        nonlocal fetches
        fetches += 1
        return broken_doc

    monkeypatch.setattr(oidc_module, "request_json", counting)
    provider = RedHatSSOProvider(
        client_id="cid",
        client_secret="secret",  # pragma: allowlist secret
        issuer="https://idp.example",
    )
    for _ in range(2):
        with pytest.raises(AuthError) as exc:
            await provider._jwks_for(jwks_uri)
        assert exc.value.reason == "jwks_failed"
        if msg_substr:
            assert msg_substr in str(exc.value)
    assert fetches == 2 and jwks_uri not in oidc_module._JWKS_CACHE


async def test_oidc_jwks_valid_cache_and_callback_audit_on_failure(
    temp_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid JWKS verifies and caches (1 fetch); callback with empty JWKS redirects and audits ``jwks_failed``."""
    oidc_module._reset_discovery_cache()
    jwks_uri = "https://idp.example/jwks"
    token, key_set = _signed_id_token(
        issuer="https://idp.example", audience="cid", nonce="n1"
    )
    doc = key_set.as_dict(private=False)
    fetches = 0

    async def counting(*_a: object, **_kw: object) -> dict:
        nonlocal fetches
        fetches += 1
        return doc

    monkeypatch.setattr(oidc_module, "request_json", counting)
    provider = RedHatSSOProvider(
        client_id="cid",
        client_secret="secret",  # pragma: allowlist secret
        issuer="https://idp.example",
    )
    for _ in range(2):
        assert (await provider._verify_id_token({"jwks_uri": jwks_uri}, token, "n1"))[
            "sub"
        ] == "sub-1"
    assert fetches == 1

    monkeypatch.undo()
    oidc_module._reset_discovery_cache()
    g_token, _ = _signed_id_token()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://accounts.google.com",
                    "authorization_endpoint": "https://accounts.google.com/auth",
                    "token_endpoint": "https://accounts.google.com/token",
                    "jwks_uri": "https://accounts.google.com/jwks",
                },
            )
        if request.url.path == "/token":
            return httpx.Response(
                200, json={"id_token": g_token, "token_type": "Bearer"}
            )
        return httpx.Response(200, json={})

    for client in make_app_client(temp_db_path, _SSO_ENV):
        sealed, state = _sealed()
        client.cookies.set(sso_state.STATE_COOKIE, sealed)
        with _mock_httpx(httpx.MockTransport(handler)):
            resp = client.get(
                f"/api/auth/sso/google/callback?code=abc&state={state}",
                follow_redirects=False,
            )
        assert resp.status_code == 303 and resp.headers["location"].startswith(
            "/login?sso_error="
        )
        assert resp.cookies.get("rootcoz_session") is None
        assert (await _last_sso_refusal(temp_db_path))["details"][
            "reason"
        ] == "jwks_failed"


async def test_oidc_missing_id_token_refused_without_userinfo_and_audited(
    temp_db_path: Path,
) -> None:
    """Missing ``id_token`` never downgrades to ``/userinfo`` and is refused & audited."""
    oidc_module._reset_discovery_cache()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://accounts.google.com",
                    "authorization_endpoint": "https://accounts.google.com/auth",
                    "token_endpoint": "https://accounts.google.com/token",
                    "jwks_uri": "https://accounts.google.com/jwks",
                    "userinfo_endpoint": "https://accounts.google.com/userinfo",
                },
            )
        if request.url.path == "/token":
            return httpx.Response(
                200, json={"access_token": "at", "token_type": "Bearer"}
            )
        return httpx.Response(200, json={"sub": "sub-1"})

    for client in make_app_client(temp_db_path, _SSO_ENV):
        sealed, state = _sealed()
        client.cookies.set(sso_state.STATE_COOKIE, sealed)
        with _mock_httpx(httpx.MockTransport(handler)):
            resp = client.get(
                f"/api/auth/sso/google/callback?code=abc&state={state}",
                follow_redirects=False,
            )
        assert (resp.status_code, resp.headers["location"]) == (
            303,
            "/login?sso_error=no_id_token",
        )
        assert resp.cookies.get("rootcoz_session") is None
        assert (await _last_sso_refusal(temp_db_path))["details"][
            "reason"
        ] == "no_id_token"
        assert (
            "/userinfo" not in seen
            and await _count("SELECT COUNT(*) AS n FROM users") == 0
        )


@pytest.mark.parametrize(
    ("issuer", "overrides"),
    [
        ("https://accounts.google.com", None),
        ("https://accounts.google.com/", None),
        ("accounts.google.com", None),
        ("https://accounts.google.com", lambda now: {"iat": now - 60}),
        ("https://accounts.google.com", lambda now: {"nbf": now - 5}),
        ("https://accounts.google.com", {"exp": 10**400}),
    ],
    ids=[
        "https",
        "trailing-slash",
        "bare-host",
        "clock-skew-iat",
        "valid-nbf",
        "huge-pos-exp",
    ],
)
async def test_oidc_id_token_valid_claims(issuer: str, overrides: object) -> None:
    """Valid Google issuer forms, clock-skewed iat, past nbf, and huge positive exp pass."""
    resolved = overrides(int(time.time())) if callable(overrides) else overrides
    token, key_set = _signed_id_token(issuer=issuer, overrides=resolved)
    claims = await _verify(token, key_set)
    assert (claims["sub"], claims["email"]) == ("sub-1", "alice@example.com")


@pytest.mark.parametrize(
    ("kwargs", "provider", "use_foreign_key", "msg_substr"),
    [
        ({"issuer": "https://evil.example"}, None, False, "issuer"),
        ({"issuer": "https://evil.example/"}, None, False, "issuer"),
        ({"issuer": "accounts.evil.example"}, None, False, "issuer"),
        (
            {"issuer": "sso.example.com/auth/realms/x"},
            RedHatSSOProvider(
                client_id="test-client-id",
                client_secret="s",  # pragma: allowlist secret
                issuer="https://sso.example.com/auth/realms/x",
            ),
            False,
            "issuer",
        ),
        ({"audience": "another-client"}, None, False, "audience"),
        (
            {"audience": ["test-client-id", "sibling-client"]},
            None,
            False,
            "another party",
        ),
        (
            {"audience": ["test-client-id"], "overrides": {"azp": "another-client"}},
            None,
            False,
            "another party",
        ),
        ({"expires_in": -60}, None, False, ""),
        ({"nonce": "the-other-attempt"}, None, False, ""),
        ({"overrides": {"exp": None}}, None, False, "exp"),
        ({"overrides": {"iat": None}}, None, False, "iat"),
        ({"overrides": {"iat": "yesterday"}}, None, False, "iat"),
        (lambda now: {"overrides": {"nbf": now + 300}}, None, False, ""),
        (lambda now: {"overrides": {"iat": now + 300}}, None, False, ""),
        ({"overrides": {"exp": -(10**400)}}, None, False, "expired"),
        ({}, None, True, ""),
        *[
            ({"overrides": {claim: bad}}, None, False, claim)
            for claim in ("exp", "nbf", "iat")
            for bad in (float("nan"), float("inf"), float("-inf"), True)
        ],
    ],
)
async def test_oidc_id_token_refused_claims(
    kwargs: object,
    provider: OIDCProvider | None,
    use_foreign_key: bool,
    msg_substr: str,
) -> None:
    """Forged keys, bad iss/aud/azp/nonce, expired/future/missing/NaN/inf/bool/negative-overflow dates fail."""
    resolved_kwargs = kwargs(int(time.time())) if callable(kwargs) else kwargs
    token, key_set = _signed_id_token(**resolved_kwargs)
    verify_keys = _rsa_keypair("foreign")[1] if use_foreign_key else key_set
    with pytest.raises(AuthError) as exc:
        await _verify(token, verify_keys, provider=provider)
    assert exc.value.reason == "id_token_invalid"
    if msg_substr:
        assert msg_substr in str(exc.value).lower()


# -- Browser login, first-login tickets, account create/link, approval gate ---


async def test_browser_login_start_and_callback_error_paths(temp_db_path: Path) -> None:
    """Start & callback enforce PUBLIC_BASE_URL, known provider/mode, CSRF state, and IdP errors."""
    no_origin = {
        "SSO_GOOGLE_CLIENT_ID": "test-client-id",
        "SSO_GOOGLE_CLIENT_SECRET": "test-client-secret",  # pragma: allowlist secret
    }
    for client in make_app_client(temp_db_path, no_origin):
        with patch.object(GoogleProvider, "authorization_url", autospec=True) as start:
            resp = client.get("/api/auth/sso/google/login", follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"].startswith(
            "/login?sso_error="
        )
        assert start.call_count == 0

    for client in make_app_client(temp_db_path, _SSO_ENV):
        with patch.object(
            GoogleProvider,
            "authorization_url",
            return_value=_GOOGLE_AUTH_URL,
            autospec=True,
        ):
            ok = client.get(
                "/api/auth/sso/google/login?next=/report/1", follow_redirects=False
            )
        assert ok.status_code == 303 and ok.headers["location"].startswith(
            "https://accounts.google.com/"
        )
        assert (
            sso_state.open_attempt(
                ok.cookies.get(sso_state.STATE_COOKIE), provider="google"
            ).next_path
            == "/report/1"
        )

        assert (
            client.get("/api/auth/sso/github/login", follow_redirects=False).headers[
                "location"
            ]
            == "/login?sso_error=unknown_provider"
        )
        assert (
            client.get("/api/auth/sso/github/callback", follow_redirects=False).headers[
                "location"
            ]
            == "/login?sso_error=unknown_provider"
        )
        assert (await _last_sso_refusal(temp_db_path))["details"][
            "reason"
        ] == "unknown_provider"
        assert (
            client.get(
                "/api/auth/sso/google/login?mode=attach", follow_redirects=False
            ).headers["location"]
            == "/login?sso_error=unknown_mode"
        )

        with patch.object(
            GoogleProvider,
            "authorization_url",
            side_effect=AuthError("login_start_failed", "boom"),
            autospec=True,
        ):
            assert (
                client.get(
                    "/api/auth/sso/google/login", follow_redirects=False
                ).status_code
                == 303
            )
        assert (await _last_sso_refusal(temp_db_path))["details"][
            "reason"
        ] == "login_start_failed"

        client.cookies.clear()
        assert (
            client.get(
                "/api/auth/sso/google/callback?code=abc&state=x", follow_redirects=False
            ).headers["location"]
            == "/login?sso_error=state_invalid"
        )

        sealed, state = _sealed()
        client.cookies.set(sso_state.STATE_COOKIE, sealed)
        for bad_state in ("not-the-state", "%C3%A9"):
            assert (
                client.get(
                    f"/api/auth/sso/google/callback?code=abc&state={bad_state}",
                    follow_redirects=False,
                ).headers["location"]
                == "/login?sso_error=state_mismatch"
            )

        with patch.object(GoogleProvider, "exchange", autospec=True) as ex:
            err = client.get(
                f"/api/auth/sso/google/callback?error=access_denied&state={state}",
                follow_redirects=False,
            )
        assert (
            err.headers["location"] == "/login?sso_error=provider_error"
            and ex.call_count == 0
        )

        with patch.object(
            GoogleProvider,
            "exchange",
            side_effect=AuthError("exchange_failed", "boom"),
            autospec=True,
        ):
            failed = client.get(
                f"/api/auth/sso/google/callback?code=abc&state={state}",
                follow_redirects=False,
            )
        assert failed.headers["location"] == "/login?sso_error=exchange_failed"
        assert failed.cookies.get("rootcoz_session") is None


async def test_first_login_callback_ticket_binding_privacy_and_probe(
    temp_db_path: Path,
) -> None:
    """First-login callback mints non-derivable binding cookie, audits choice, hides email, and gates probes."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        resp = _google_callback(client)
        assert resp.status_code == 303 and resp.headers["location"].startswith(
            "/login#sso_ticket="
        )
        ticket = resp.headers["location"].partition("#sso_ticket=")[2]
        binding = resp.cookies.get(sso_state.TICKET_COOKIE)
        assert (
            binding
            and binding != ticket
            and binding != hashlib.sha256(ticket.encode()).hexdigest()
        )
        assert await storage.sso_ticket_binding_hash(
            ticket
        ) == sso_state.ticket_binding_hash(binding)

        choice_rows = [
            r
            for r in await _audit_actions(temp_db_path)
            if r["action"] == "auth.sso_choice_required"
        ]
        assert (
            len(choice_rows) == 1
            and choice_rows[0]["details"]["suggested_username"] == "alice"
        )

        body = client.post("/api/auth/sso/ticket", json={"ticket": ticket}).json()
        assert (body["provider"], body["suggested_username"], body["email_domain"]) == (
            "google",
            "alice",
            "example.com",
        )
        assert "alice@example.com" not in json.dumps(body)
        assert (
            client.post("/api/auth/sso/ticket", json={"ticket": "nope"}).status_code
            == 404
        )

        await storage.create_user("existing-user")
        assert (
            client.post(
                "/api/auth/sso/ticket",
                json={"ticket": ticket, "username": "existing-user"},
            ).json()["username_exists"]
            is True
        )
        assert (
            client.post(
                "/api/auth/sso/ticket",
                json={"ticket": ticket, "username": "no-such-user"},
            ).json()["username_exists"]
            is False
        )
        assert (
            "username_exists"
            not in client.post("/api/auth/sso/ticket", json={"ticket": ticket}).json()
        )

        client.cookies.clear()
        assert (
            client.post(
                "/api/auth/sso/ticket",
                json={"ticket": ticket, "username": "existing-user"},
            ).status_code
            == 404
        )


async def test_ticket_browser_binding_blocks_stolen_or_derived_cookies(
    temp_db_path: Path,
) -> None:
    """Without the original random binding cookie (or with sha256(ticket)), redemption returns 404."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        ticket = await _ticket(client)
        binding = client.cookies.get(sso_state.TICKET_COOKIE)
        assert binding
        await storage.create_user("attacker")
        attacker_key = await storage.rotate_own_key("attacker")

        client.cookies.clear()
        missing = client.post("/api/auth/sso/ticket", json={"ticket": ticket})
        assert (
            missing.status_code == 404
            and missing.json()["detail"] == "This sign-in link has expired"
        )
        assert (
            client.post(
                "/api/auth/sso/link",
                json={
                    "ticket": ticket,
                    "username": "attacker",
                    "api_key": attacker_key,
                },
            ).status_code
            == 404
        )

        client.cookies.set(
            sso_state.TICKET_COOKIE, hashlib.sha256(ticket.encode()).hexdigest()
        )
        assert (
            client.post("/api/auth/sso/ticket", json={"ticket": ticket}).status_code
            == 404
        )
        assert (
            client.post(
                "/api/auth/sso/create", json={"ticket": ticket, "username": "alice"}
            ).status_code
            == 404
        )
        assert await storage.get_user_identity("google", "sub-1") is None

        client.cookies.set(sso_state.TICKET_COOKIE, binding)
        assert (
            client.post(
                "/api/auth/sso/create", json={"ticket": ticket, "username": "alice"}
            ).status_code
            == 200
        )


async def test_create_account_from_ticket_provenance_next_and_audit(
    temp_db_path: Path,
) -> None:
    """Creating from a ticket preserves ``next``, returns one-time key with ``no-store``, records provenance, audits cleanly, and spends ticket."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        ticket = (
            _google_callback(client, next_path="/report/42")
            .headers["location"]
            .split("sso_ticket=", 1)[1]
        )
        created = client.post(
            "/api/auth/sso/create", json={"ticket": ticket, "username": "ruthn"}
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert {k: v for k, v in body.items() if k != "api_key"} == {
            "username": "ruthn",
            "status": "active",
            "next": "/report/42",
        }
        assert (
            body["api_key"].startswith("rootcoz_")
            and created.headers["cache-control"] == "no-store"
        )
        assert created.cookies.get("rootcoz_session")
        assert client.get("/api/auth/me").json()["username"] == "ruthn"
        assert (await storage.get_user_identity("google", "sub-1"))[
            "username"
        ] == "ruthn"
        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT created_via FROM users WHERE username = 'ruthn'"
            )
            assert (await cursor.fetchone())["created_via"] == "google"
        assert (
            client.post(
                "/api/auth/sso/create", json={"ticket": ticket, "username": "other"}
            ).status_code
            == 404
        )

    rows = [
        r
        for r in await _audit_actions(temp_db_path)
        if r["action"] == "auth.sso_create"
    ]
    assert len(rows) == 1 and rows[0]["actor"] == "ruthn"
    assert rows[0]["details"] == {
        "provider": "google",
        "created": True,
        "status": "active",
    }
    assert ticket not in json.dumps(rows)


async def test_create_account_validation_taken_names_and_guards(
    temp_db_path: Path,
) -> None:
    """Create refuses taken keyed/keyless names without suffixing, keeps ticket on bad names, and enforces allow-list & ``can_provision_user``."""
    for client in make_app_client(
        temp_db_path, dict(_SSO_ENV, ALLOWED_USERS="rnetser")
    ):
        _, existing_key = await storage.create_user("ruthn")
        async with storage._connect_db() as db:
            await db.execute(
                "INSERT INTO users (username, role, status) VALUES ('keyless', 'reviewer', 'active')"
            )
            await db.commit()
        ticket = await _ticket(client)

        for bad in ("admin", "rootcoz-ai", "a", "-bad", "ruthn", "keyless", "offlist"):
            assert (
                client.post(
                    "/api/auth/sso/create", json={"ticket": ticket, "username": bad}
                ).status_code
                == 400
            ), bad

        assert await storage.get_user_by_key(existing_key) is not None
        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT username, api_key_hash FROM users ORDER BY username"
            )
            rows = [dict(r) for r in await cursor.fetchall()]
        assert [r["username"] for r in rows] == ["keyless", "ruthn"] and rows[0][
            "api_key_hash"
        ] is None

        with patch.object(GoogleProvider, "can_provision_user", False):
            assert (
                client.post(
                    "/api/auth/sso/create",
                    json={"ticket": ticket, "username": "rnetser"},
                ).status_code
                == 403
            )
        assert await storage.get_user_by_username("rnetser") is None
        assert (
            client.post(
                "/api/auth/sso/create", json={"ticket": ticket, "username": "rnetser"}
            ).status_code
            == 200
        )


async def test_linked_account_skips_choice_stamps_provider_and_refuses_disabled(
    temp_db_path: Path,
) -> None:
    """A returning ``(provider, subject)`` link skips choice, stamps ``auth_provider``, and refuses disabled accounts."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        ticket = await _ticket(client)
        assert (
            client.post(
                "/api/auth/sso/create", json={"ticket": ticket, "username": "ruthn"}
            ).status_code
            == 200
        )
        client.cookies.clear()

        resp = _google_callback(
            client,
            claims=_claims(username_hint="different-hint"),
            next_path="/report/42",
        )
        assert (resp.status_code, resp.headers["location"]) == (303, "/report/42")
        session = await storage.get_session(resp.cookies.get("rootcoz_session"))
        assert session is not None and (
            session["username"],
            session["auth_provider"],
        ) == ("ruthn", "google")

        with sqlite3.connect(storage.DB_PATH) as conn:
            conn.execute("UPDATE users SET disabled = 1 WHERE username = 'ruthn'")
        with pytest.raises(AuthError) as exc:
            await auth_identity.resolve("google", _claims(), get_settings())
        assert exc.value.reason == "account_disabled"


async def test_link_existing_with_key_lockout_disabled_and_bootstrap_admin(
    temp_db_path: Path,
) -> None:
    """Ticket link requires valid key, counts failures toward lockout, preserves provenance, and rejects disabled/bootstrap admin."""
    env = dict(_SSO_ENV, LOGIN_LOCKOUT_ENABLED="true", LOGIN_LOCKOUT_THRESHOLD="2")
    for client in make_app_client(temp_db_path, env):
        ticket = await _ticket(client)
        admin_resp = client.post(
            "/api/auth/sso/link",
            json={"ticket": ticket, "username": "admin", "api_key": _ADMIN_KEY},
        )
        assert (
            admin_resp.status_code == 400
            and "bootstrap admin" in admin_resp.json()["detail"]
        )
        assert await storage.peek_sso_ticket(ticket) is not None

        _, dis_key = await storage.create_user("disabled-u")
        with sqlite3.connect(storage.DB_PATH) as conn:
            conn.execute("UPDATE users SET disabled = 1 WHERE username = 'disabled-u'")
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": ticket, "username": "disabled-u", "api_key": dis_key},
            ).status_code
            == 403
        )

        await storage.create_user("locked-u")
        for _ in range(2):
            assert (
                client.post(
                    "/api/auth/sso/link",
                    json={
                        "ticket": ticket,
                        "username": "locked-u",
                        "api_key": "wrong-key-long",  # pragma: allowlist secret
                    },
                ).status_code
                == 401
            )
        locked_key = await storage.rotate_own_key("locked-u")
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": ticket, "username": "locked-u", "api_key": locked_key},
            ).status_code
            == 403
        )

        await storage.create_user("ruthn", created_via="internal")
        before = await storage.get_user_by_username("ruthn")
        raw_key = await storage.rotate_own_key("ruthn")
        linked = client.post(
            "/api/auth/sso/link",
            json={"ticket": ticket, "username": "ruthn", "api_key": raw_key},
        )
        assert linked.status_code == 200 and linked.json() == {
            "username": "ruthn",
            "status": "active",
            "next": "/",
        }
        assert (await storage.get_user_by_username("ruthn"))["id"] == before["id"]
        assert await storage.get_user_by_key(raw_key) is not None
        assert client.get("/api/auth/me").json()["username"] == "ruthn"
        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT created_via FROM users WHERE username = 'ruthn'"
            )
            assert (await cursor.fetchone())["created_via"] == "internal"


async def test_ticket_link_conflicts_idempotency_and_atomic_races(
    temp_db_path: Path,
) -> None:
    """Ticket link rejects conflicts without leaking owner, makes repeat link a ticket-spending no-op, and rolls back on raced ticket/account state."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("alice")
        alice_key = await storage.rotate_own_key("alice")
        await storage.create_user("bob")
        bob_key = await storage.rotate_own_key("bob")

        t1 = await _ticket(client, subject="sub-1")
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": t1, "username": "alice", "api_key": alice_key},
            ).status_code
            == 200
        )
        assert await storage.peek_sso_ticket(t1) is None
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": t1, "username": "alice", "api_key": alice_key},
            ).status_code
            == 404
        )

        t_dup = await _ticket(client, subject="sub-1")
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": t_dup, "username": "alice", "api_key": alice_key},
            ).status_code
            == 200
        )
        assert (
            await storage.peek_sso_ticket(t_dup) is None
            and len(await storage.list_user_identities("alice")) == 1
        )

        t_conflict = await _ticket(client, subject="sub-1")
        conflict = client.post(
            "/api/auth/sso/link",
            json={"ticket": t_conflict, "username": "bob", "api_key": bob_key},
        )
        assert conflict.status_code == 409 and "alice" not in conflict.json()["detail"]

        t_second = await _ticket(client, subject="sub-2")
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": t_second, "username": "alice", "api_key": alice_key},
            ).status_code
            == 409
        )
        assert [i["subject"] for i in await storage.list_user_identities("alice")] == [
            "sub-1"
        ]

        t_race = await _ticket(client, subject="sub-3")
        with patch(
            "rootcoz.storage.add_user_identity",
            side_effect=storage.AccountNotFoundError("User 'bob' not found"),
        ):
            missing = client.post(
                "/api/auth/sso/link",
                json={"ticket": t_race, "username": "bob", "api_key": bob_key},
            )
        assert (
            missing.status_code == 404
            and "no longer exists" in missing.json()["detail"]
        )

        with patch(
            "rootcoz.storage.add_user_identity",
            side_effect=storage.AccountIneligibleError("pending"),
        ):
            blocked = client.post(
                "/api/auth/sso/link",
                json={"ticket": t_race, "username": "bob", "api_key": bob_key},
            )
        assert blocked.status_code == 403
        refusal = await _last_sso_refusal(temp_db_path)
        assert (
            refusal["details"]["reason"] == "account_pending"
            and refusal["actor"] == "bob"
        )

        real_verify = auth_password.PasswordLogin.verify
        t_dead = await _ticket(client, subject="sub-4")

        async def verify_and_spend(
            self,
            username,
            api_key,
            settings,
            doomed=t_dead,
            _real_verify=real_verify,
        ):
            verified = await _real_verify(self, username, api_key, settings)
            assert await storage.consume_sso_ticket(doomed) is not None
            return verified

        with patch.object(auth_password.PasswordLogin, "verify", verify_and_spend):
            assert (
                client.post(
                    "/api/auth/sso/link",
                    json={"ticket": t_dead, "username": "bob", "api_key": bob_key},
                ).status_code
                == 400
            )
        assert await storage.list_user_identities("bob") == []

        t_create = await _ticket(client, subject="sub-5")
        assert await storage.consume_sso_ticket(t_create) is not None
        assert client.post(
            "/api/auth/sso/create", json={"ticket": t_create, "username": "ghost"}
        ).status_code in (404, 409)
        assert await storage.get_user_by_username("ghost") is None


async def test_approval_gate_consistency_across_sso_paths(temp_db_path: Path) -> None:
    """Approval gating matches across SSO create, ticket link, returning callback, and password login."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("ruthn", status="pending")
        raw_key = await storage.rotate_own_key("ruthn")
        ticket = await _ticket(client)
        resp = client.post(
            "/api/auth/sso/link",
            json={"ticket": ticket, "username": "ruthn", "api_key": raw_key},
        )
        assert resp.status_code == 200 and resp.json()["next"] == "/"
        assert client.get("/api/auth/me").status_code == 200
        actions = [r["action"] for r in await _audit_actions(temp_db_path)]
        assert "auth.sso_link" in actions and "auth.sso_login_blocked" not in actions

    for client in make_app_client(
        temp_db_path, {**_SSO_ENV, "REQUIRE_APPROVAL": "true"}
    ):
        t_new = await _ticket(client, subject="sub-new")
        created = client.post(
            "/api/auth/sso/create", json={"ticket": t_new, "username": "alice"}
        )
        assert created.status_code == 200 and created.json()["status"] == "pending"
        assert client.get("/api/auth/me").status_code == 403
        alice_key = created.json()["api_key"]
        client.cookies.clear()

        cb = _google_callback(client, claims=_claims(subject="sub-new"))
        assert (cb.status_code, cb.headers["location"]) == (303, "/pending")
        blocked = [
            r
            for r in await _audit_actions(temp_db_path)
            if r["action"] == "auth.sso_login_blocked"
        ]
        assert [(r["outcome"], r["details"]["status"]) for r in blocked] == [
            ("denied", "pending")
        ]
        pw = client.post(
            "/api/auth/login", json={"username": "alice", "api_key": alice_key}
        )
        assert pw.status_code == 403 and pw.json()["status"] == "pending"

        await storage.create_user("pend-u", status="pending")
        pend_key = await storage.rotate_own_key("pend-u")
        t_pend = await _ticket(client, subject="sub-pend")
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": t_pend, "username": "pend-u", "api_key": pend_key},
            ).status_code
            == 403
        )
        assert await storage.get_user_identity("google", "sub-pend") is None
        assert (await _last_sso_refusal(temp_db_path))["details"][
            "reason"
        ] == "account_pending"

        await storage.create_admin_user("boss")
        boss_key = await storage.rotate_own_key("boss")
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE users SET status = 'pending' WHERE username = 'boss'"
            )
            await db.commit()
        admin_link = client.post(
            "/api/auth/sso/link",
            json={"ticket": t_pend, "username": "boss", "api_key": boss_key},
        )
        assert admin_link.status_code == 200 and admin_link.json()["next"] == "/"
        assert client.get("/api/auth/me").status_code == 200


# -- Browser link mode (mode=link) --------------------------------------------


async def test_link_mode_start_finish_and_idempotency(temp_db_path: Path) -> None:
    """Same-origin POST (Sec-Fetch-Site/Origin/Referer) starts link, callback attaches & clears state, repeat is no-op."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("ruthn")
        await _set_session(client, "ruthn")

        for headers in (
            _SAME_ORIGIN,
            {"origin": "https://rootcoz.example"},
            {"referer": "https://rootcoz.example/settings"},
        ):
            with patch.object(
                GoogleProvider,
                "authorization_url",
                return_value=_GOOGLE_AUTH_URL,
                autospec=True,
            ):
                started = client.post(
                    "/api/auth/sso/google/login?mode=link&next=/settings",
                    headers=headers,
                    follow_redirects=False,
                )
            assert started.status_code == 303 and started.headers[
                "location"
            ].startswith("https://accounts.google.com/")
            assert started.cookies.get(sso_state.STATE_COOKIE)

        attempt = sso_state.open_attempt(
            started.cookies.get(sso_state.STATE_COOKIE), provider="google"
        )
        start_rows = [
            r
            for r in await _audit_actions(temp_db_path)
            if r["action"] == "auth.sso_login_start"
        ]
        assert (
            start_rows[0]["actor"] == "ruthn"
            and start_rows[0]["details"]["mode"] == "link"
        )

        with patch.object(
            GoogleProvider, "exchange", return_value=_claims(), autospec=True
        ):
            finished = client.get(
                f"/api/auth/sso/google/callback?code=abc&state={attempt.state}",
                follow_redirects=False,
            )
        assert (
            finished.status_code == 303
            and finished.headers["location"] == "/settings?sso_linked=google"
        )
        assert finished.cookies.get(sso_state.STATE_COOKIE) in (None, "")
        assert [i["provider"] for i in await storage.list_user_identities("ruthn")] == [
            "google"
        ]

        again = _google_callback(
            client, next_path="/settings", mode=sso_state.MODE_LINK, link_to="ruthn"
        )
        assert again.headers["location"] == "/settings?sso_linked=google"
        assert len(await storage.list_user_identities("ruthn")) == 1


async def test_link_mode_requires_post_and_same_origin(temp_db_path: Path) -> None:
    """GET or cross-site/missing-origin POST cannot start a link flow."""
    cases = [
        ("GET", {}, "/login?sso_error=link_requires_post", "link_requires_post"),
        (
            "POST",
            {"sec-fetch-site": "cross-site"},
            "/settings?sso_error=link_cross_site",
            "link_cross_site",
        ),
        (
            "POST",
            {"sec-fetch-site": "same-site"},
            "/settings?sso_error=link_cross_site",
            "link_cross_site",
        ),
        (
            "POST",
            {"origin": "https://evil.example"},
            "/settings?sso_error=link_cross_site",
            "link_cross_site",
        ),
        (
            "POST",
            {"referer": "https://evil.example/settings"},
            "/settings?sso_error=link_cross_site",
            "link_cross_site",
        ),
        (
            "POST",
            {"origin": "null"},
            "/settings?sso_error=link_cross_site",
            "link_cross_site",
        ),
        ("POST", {}, "/settings?sso_error=link_cross_site", "link_cross_site"),
    ]
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("ruthn")
        await _set_session(client, "ruthn")
        for method, headers, expected_loc, expected_reason in cases:
            with patch.object(
                GoogleProvider, "authorization_url", autospec=True
            ) as auth_url:
                resp = client.request(
                    method,
                    "/api/auth/sso/google/login?mode=link&next=/settings",
                    headers=headers,
                    follow_redirects=False,
                )
            assert auth_url.await_count == 0 and (
                resp.status_code,
                resp.headers["location"],
            ) == (303, expected_loc)
            assert not resp.cookies.get(sso_state.STATE_COOKIE)
            refusal = await _last_sso_refusal(temp_db_path)
            assert (
                refusal["details"]["reason"] == expected_reason
                and refusal["actor"] == "ruthn"
            )


async def test_link_mode_allow_list_and_live_admin_role(temp_db_path: Path) -> None:
    """Both link paths enforce ``ALLOWED_USERS``; admins bypass via live DB role (stale session bit ignored)."""
    for client in make_app_client(temp_db_path, dict(_SSO_ENV, ALLOWED_USERS="listed")):
        await storage.create_user("ruthn")
        raw_key = await storage.rotate_own_key("ruthn")
        ticket = await _ticket(client)
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": ticket, "username": "ruthn", "api_key": raw_key},
            ).status_code
            == 403
        )

        # Stale is_admin=True session on a demoted reviewer cannot bypass ALLOWED_USERS.
        await _set_session(client, "ruthn", role="admin", is_admin=True)
        cb = _google_callback(
            client, next_path="/settings", mode=sso_state.MODE_LINK, link_to="ruthn"
        )
        assert (cb.status_code, cb.headers["location"]) == (
            303,
            "/settings?sso_error=denied",
        )
        assert await storage.list_user_identities("ruthn") == []
        refusals = [
            r
            for r in await _audit_actions(temp_db_path)
            if r["action"] == "auth.sso_login_failed"
            and r["details"]["reason"] == "not_allowed"
        ]
        assert [r["actor"] for r in refusals] == ["ruthn", "ruthn"] and {
            r["outcome"] for r in refusals
        } == {"denied"}

        # Allow-listed non-admin links via browser callback.
        await storage.create_user("listed")
        await _set_session(client, "listed")
        ok_cb = _google_callback(
            client,
            claims=_claims(subject="sub-listed"),
            next_path="/settings",
            mode=sso_state.MODE_LINK,
            link_to="listed",
        )
        assert ok_cb.headers["location"] == "/settings?sso_linked=google"

        # Admin outside ALLOWED_USERS links via ticket AND via browser callback (even with stale non-admin session).
        _, boss_key = await storage.create_user("boss", role="admin")
        client.cookies.clear()
        t_boss = await _ticket(client, subject="sub-boss-ticket")
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": t_boss, "username": "boss", "api_key": boss_key},
            ).status_code
            == 200
        )

        await storage.create_user("boss2", role="admin")
        await _set_session(client, "boss2", role="reviewer", is_admin=False)
        boss_cb = _google_callback(
            client,
            claims=_claims(subject="sub-boss-cb"),
            next_path="/settings",
            mode=sso_state.MODE_LINK,
            link_to="boss2",
        )
        assert boss_cb.headers["location"] == "/settings?sso_linked=google"


async def test_link_mode_role_guards_viewer_and_mid_flow_demotion(
    temp_db_path: Path,
) -> None:
    """Viewers cannot start or finish a link (ticket or callback); mid-flow demotion blocks finish."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("vicky", role="viewer")
        viewer_key = await storage.rotate_own_key("vicky")
        await storage.create_user("rita", role="reviewer")
        reviewer_key = await storage.rotate_own_key("rita")

        await _set_session(client, "vicky", role="viewer")
        assert (
            client.post(
                "/api/auth/sso/google/login?mode=link",
                headers=_SAME_ORIGIN,
                follow_redirects=False,
            ).headers["location"]
            == "/login?sso_error=link_forbidden_role"
        )

        client.cookies.clear()
        ticket = await _ticket(client)
        refused = client.post(
            "/api/auth/sso/link",
            json={"ticket": ticket, "username": "vicky", "api_key": viewer_key},
        )
        assert (
            refused.status_code == 403
            and "Viewers cannot perform this action" in refused.json()["detail"]
        )
        assert (await _last_sso_refusal(temp_db_path))["details"][
            "reason"
        ] == "link_forbidden_role"
        assert await storage.peek_sso_ticket(ticket) is not None
        assert (
            client.post(
                "/api/auth/sso/link",
                json={"ticket": ticket, "username": "rita", "api_key": reviewer_key},
            ).status_code
            == 200
        )

        await storage.create_user("demoted", role="reviewer")
        await _set_session(client, "demoted")
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE sessions SET role = 'viewer' WHERE username = 'demoted'"
            )
            await db.commit()
        cb = _google_callback(
            client,
            claims=_claims(subject="sub-demoted"),
            next_path="/settings",
            mode=sso_state.MODE_LINK,
            link_to="demoted",
        )
        assert cb.headers["location"] == "/settings?sso_error=link_forbidden_role"
        assert await storage.list_user_identities("demoted") == []


async def test_link_mode_session_expiry_and_cross_account_guards(
    temp_db_path: Path,
) -> None:
    """Link requires a live matching session at both start and callback."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("alice")
        await storage.create_user("bob")

        assert (
            client.post(
                "/api/auth/sso/google/login?mode=link",
                headers=_SAME_ORIGIN,
                follow_redirects=False,
            ).headers["location"]
            == "/login?sso_error=link_requires_session"
        )
        assert (
            _google_callback(client, mode=sso_state.MODE_LINK, link_to="alice").headers[
                "location"
            ]
            == "/login?sso_error=link_requires_session"
        )

        await _set_session(client, "alice")
        async with storage._connect_db() as db:
            await db.execute("UPDATE sessions SET expires_at = '2000-01-01 00:00:00'")
            await db.commit()
        assert (
            client.post(
                "/api/auth/sso/google/login?mode=link",
                headers=_SAME_ORIGIN,
                follow_redirects=False,
            ).headers["location"]
            == "/login?sso_error=link_requires_session"
        )
        assert (
            _google_callback(
                client, next_path="/settings", mode=sso_state.MODE_LINK, link_to="alice"
            ).headers["location"]
            == "/login?sso_error=link_requires_session"
        )

        await _set_session(client, "bob")
        cross = _google_callback(
            client, next_path="/settings", mode=sso_state.MODE_LINK, link_to="alice"
        )
        assert cross.headers["location"] == "/settings?sso_error=link_session_changed"
        assert (
            await storage.list_user_identities("alice") == []
            and await storage.list_user_identities("bob") == []
        )


@pytest.mark.parametrize(
    ("user_status", "disabled", "reason"),
    [
        ("active", True, "account_disabled"),
        ("pending", False, "account_pending"),
        ("rejected", False, "account_rejected"),
    ],
)
async def test_link_mode_refuses_blocked_account_mid_flow(
    temp_db_path: Path, user_status: str, disabled: bool, reason: str
) -> None:
    """Blocked/disabled/pending/rejected mid-flow redirects to ``denied`` and audits exact reason."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("ruthn")
        await _set_session(client, "ruthn")
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE users SET status = ?, disabled = ? WHERE username = 'ruthn'",
                (user_status, 1 if disabled else 0),
            )
            await db.commit()
        resp = _google_callback(
            client, next_path="/settings", mode=sso_state.MODE_LINK, link_to="ruthn"
        )
        assert (resp.status_code, resp.headers["location"]) == (
            303,
            "/settings?sso_error=denied",
        )
        assert await storage.list_user_identities("ruthn") == []
        refusal = await _last_sso_refusal(temp_db_path)
        assert refusal["details"]["reason"] == reason and refusal["actor"] == "ruthn"


@pytest.mark.parametrize(
    ("has_legacy_row", "allow_list"),
    [(False, None), (True, None), (True, "someone-else")],
)
async def test_link_mode_refuses_bootstrap_admin_everywhere(
    temp_db_path: Path, has_legacy_row: bool, allow_list: str | None
) -> None:
    """Bootstrap ``admin`` cannot link via ``link_existing``, settings POST, or callback (even with legacy DB row)."""
    env = (
        dict(_SSO_ENV, ALLOWED_USERS=allow_list) if allow_list is not None else _SSO_ENV
    )
    for client in make_app_client(temp_db_path, env):
        if has_legacy_row:
            await _insert_legacy_admin_row()
            with pytest.raises(AuthError) as exc:
                await auth_identity.link_existing(
                    username="Admin",
                    provider="google",
                    subject="sub-admin",
                    email="admin@example.com",
                )
            assert exc.value.reason == "bootstrap_admin_cannot_link"

        admin_login(client)
        with patch.object(
            GoogleProvider, "authorization_url", autospec=True
        ) as auth_url:
            start = client.post(
                "/api/auth/sso/google/login?next=/settings",
                headers=_SAME_ORIGIN,
                follow_redirects=False,
            )
        assert (
            auth_url.await_count == 0
            and start.status_code == 400
            and "bootstrap admin" in start.json()["detail"]
        )
        assert not start.cookies.get(sso_state.STATE_COOKIE)

        cb = _google_callback(
            client, next_path="/settings", mode=sso_state.MODE_LINK, link_to="admin"
        )
        assert (cb.status_code, cb.headers["location"]) == (
            303,
            "/settings?sso_error=denied",
        )
        assert await _count("SELECT COUNT(*) AS n FROM user_identities") == 0
        refusal = await _last_sso_refusal(temp_db_path)
        assert (
            refusal["details"]["reason"] == "bootstrap_admin_cannot_link"
            and refusal["actor"] == "admin"
        )


async def test_link_mode_conflict_domain_cancel_and_internal_reason_redaction(
    temp_db_path: Path,
) -> None:
    """Link callback preserves destination on conflict/domain/cancel, rejects untrusted cancel cookies, and redacts internal reasons."""
    for client in make_app_client(
        temp_db_path, dict(_SSO_ENV, SSO_ALLOWED_DOMAINS="redhat.com")
    ):
        await storage.create_user("alice")
        await storage.create_user("ruthn")
        await _add_id("alice", "google", "sub-owned", email="alice@redhat.com")
        await _set_session(client, "ruthn")

        sealed, state = _sealed(
            mode=sso_state.MODE_LINK, link_to="ruthn", next_path="/settings"
        )
        assert (
            client.get(
                f"/api/auth/sso/google/callback?error=access_denied&state={state}",
                follow_redirects=False,
            ).headers["location"]
            == "/login?sso_error=state_invalid"
        )
        client.cookies.set(sso_state.STATE_COOKIE, sealed)
        assert (
            client.get(
                "/api/auth/sso/google/callback?error=access_denied&state=wrong",
                follow_redirects=False,
            ).headers["location"]
            == "/login?sso_error=state_mismatch"
        )
        assert (
            client.get(
                f"/api/auth/sso/google/callback?error=access_denied&state={state}",
                follow_redirects=False,
            ).headers["location"]
            == "/settings?sso_error=provider_error"
        )

        assert (
            _google_callback(
                client,
                claims=_claims(email="ruthn@gmail.com"),
                next_path="/settings",
                mode=sso_state.MODE_LINK,
                link_to="ruthn",
            ).headers["location"]
            == "/settings?sso_error=domain_not_allowed"
        )
        assert (
            _google_callback(
                client,
                claims=_claims(subject="sub-owned", email="ruthn@redhat.com"),
                next_path="/settings",
                mode=sso_state.MODE_LINK,
                link_to="ruthn",
            ).headers["location"]
            == "/settings?sso_error=identity_conflict"
        )

        with patch.object(
            storage,
            "add_user_identity",
            side_effect=storage.AccountNotFoundError("User 'ruthn' not found"),
            autospec=True,
        ):
            loc = _google_callback(
                client,
                claims=_claims(subject="sub-new", email="ruthn@redhat.com"),
                next_path="/settings",
                mode=sso_state.MODE_LINK,
                link_to="ruthn",
            ).headers["location"]
        assert loc == "/settings?sso_error=denied" and "account_missing" not in loc
        assert await storage.list_user_identities("ruthn") == []


# -- Sign-in methods listing, unlinking, and admin users identities -----------


async def test_self_service_identities_unlink_and_last_method_guard(
    temp_db_path: Path,
) -> None:
    """Keyed users can unlink even their sole identity; keyless users cannot unlink their last method (audited)."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("keyed")
        await _add_id("keyed", "google", "sub-k1", email="k@example.com")
        await _add_id("keyed", "github", "sub-k2", email="k@example.com")
        await _set_session(client, "keyed")

        listed = client.get("/api/user/identities").json()
        assert [i["provider"] for i in listed["identities"]] == ["github", "google"]
        assert listed["unlinkable"] is True and listed["has_api_key"] is True
        assert client.delete("/api/user/identities/github").status_code == 200
        assert client.get("/api/user/identities").json()["unlinkable"] is True
        assert client.delete("/api/user/identities/google").status_code == 200
        assert await storage.list_user_identities("keyed") == []

        await storage.create_keyless_user("keyless", created_via="proxy")
        await _add_id("keyless", "google", "sub-kl", email="kl@example.com")
        await _set_session(client, "keyless")
        kl = client.get("/api/user/identities").json()
        assert kl["unlinkable"] is False and kl["has_api_key"] is False

        assert client.delete("/api/user/identities/github").status_code == 404
        last_resp = client.delete("/api/user/identities/google")
        assert (
            last_resp.status_code == 409
            and "only way to sign in" in last_resp.json()["detail"]
        )
        assert len(await storage.list_user_identities("keyless")) == 1

        rows = [
            r
            for r in await _audit_actions(temp_db_path)
            if r["action"] == "auth.identity_unlink_refused"
        ]
        assert [(r["details"]["reason"], r["details"]["provider"]) for r in rows] == [
            ("last_method", "google"),
            ("not_connected", "github"),
        ]
        assert all(
            r["actor"] == "keyless"
            and r["outcome"] == "denied"
            and r["details"]["as_admin"] is False
            for r in rows
        )


@pytest.mark.parametrize(
    ("username", "role", "is_admin", "allowed_users", "provider", "expected_status"),
    [
        ("vicky", "viewer", False, "", "google", 403),
        ("bob", "reviewer", False, "someoneelse", "google", 403),
        ("alice", "reviewer", False, "alice", "google", 200),
        ("boss", "admin", True, "someoneelse", "google", 200),
        ("alice", "reviewer", False, "alice", "bogus", 404),
    ],
)
async def test_unlink_identity_role_allow_list_and_unknown_provider(
    temp_db_path: Path,
    username: str,
    role: str,
    is_admin: bool,
    allowed_users: str,
    provider: str,
    expected_status: int,
) -> None:
    """``DELETE /api/user/identities/{provider}`` enforces viewer block, ``ALLOWED_USERS`` (admins bypass), and 404 on unknown provider."""
    env = dict(_SSO_ENV, ALLOWED_USERS=allowed_users) if allowed_users else _SSO_ENV
    for client in make_app_client(temp_db_path, env):
        await storage.create_user(username, role=role)
        await _add_id(username, "google", "sub-1", email=f"{username}@example.com")
        await _set_session(client, username, role=role, is_admin=is_admin)
        assert (
            client.delete(f"/api/user/identities/{provider}").status_code
            == expected_status
        )
        assert len(await storage.list_user_identities(username)) == (
            0 if expected_status == 200 else 1
        )


async def test_admin_identities_listing_unlinking_and_last_method_guard(
    temp_db_path: Path,
) -> None:
    """Admin user list includes per-user identities; admin can unlink, gets 404 on bogus/missing, and cannot remove a keyless user's last method."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("nolinks")
        await storage.create_user("onelink")
        await _add_id("onelink", "google", "sub-ol", email="onelink@g.com")
        await storage.create_keyless_user("keyless-one", created_via="proxy")
        await _add_id("keyless-one", "google", "sub-kl", email="keyless@g.com")
        await storage.create_user("twolinks")
        await _add_id("twolinks", "google", "sub-tl-g", email="twolinks@g.com")
        await _add_id("twolinks", "github", "sub-tl-gh", email="twolinks@gh.com")

        cookies = admin_login(client)
        users = {
            u["username"]: u
            for u in client.get("/api/admin/users", cookies=cookies).json()["users"]
        }
        assert (
            users["nolinks"]["identities"] == []
            and users["nolinks"]["identities_unlinkable"] is False
        )
        i1 = users["onelink"]["identities"][0]
        assert (i1["provider"], i1["display_name"], i1["email"]) == (
            "google",
            "Google",
            "onelink@g.com",
        )
        assert (
            "created_at" in i1
            and "subject" not in i1
            and users["onelink"]["identities_unlinkable"] is True
        )
        assert (
            users["keyless-one"]["identities_unlinkable"] is False
            and users["keyless-one"]["has_api_key"] is False
        )
        assert [i["provider"] for i in users["twolinks"]["identities"]] == [
            "github",
            "google",
        ]

        assert (
            len(
                client.get(
                    "/api/admin/users/twolinks/identities", cookies=cookies
                ).json()["identities"]
            )
            == 2
        )
        assert (
            client.delete(
                "/api/admin/users/twolinks/identities/google", cookies=cookies
            ).status_code
            == 200
        )
        assert [
            i["provider"] for i in await storage.list_user_identities("twolinks")
        ] == ["github"]
        assert (
            client.delete(
                "/api/admin/users/twolinks/identities/bogus", cookies=cookies
            ).status_code
            == 404
        )

        assert (
            client.delete(
                "/api/admin/users/keyless-one/identities/google", cookies=cookies
            ).status_code
            == 409
        )
        assert len(await storage.list_user_identities("keyless-one")) == 1
        assert (
            client.delete(
                "/api/admin/users/nobody/identities/google", cookies=cookies
            ).status_code
            == 404
        )
        refusals = [
            r
            for r in await _audit_actions(temp_db_path)
            if r["action"] == "auth.identity_unlink_refused"
        ]
        assert [
            (r["details"]["reason"], r["details"]["as_admin"], r["actor"])
            for r in refusals
        ][:2] == [
            ("not_connected", True, "admin"),
            ("last_method", True, "admin"),
        ]


# -- IdP logout ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("endpoint", "expected_prefix", "must_contain"),
    [
        ("javascript:alert(1)", None, None),
        ("http://sso.example.com/logout", None, None),
        (
            "https://user:pass@sso.example.com/logout",  # pragma: allowlist secret
            None,
            None,
        ),
        ("https://sso.example.com/logout#frag", None, None),
        ("", None, None),
        (
            "https://sso.example.com/logout?realm=x",
            "https://sso.example.com/logout?realm=x&",
            "?realm=x&",
        ),
        (
            "http://localhost:8443/logout",
            "http://localhost:8443/logout",
            "client_id=cid",
        ),
    ],
)
async def test_oidc_end_session_endpoint_validation(
    endpoint: str, expected_prefix: str | None, must_contain: str | None
) -> None:
    """``end_session_endpoint`` requires plain HTTPS (or loopback HTTP) and preserves query params."""
    provider = OIDCProvider(
        client_id="cid",
        client_secret="s",  # pragma: allowlist secret
        issuer="https://i",
    )
    with patch.object(
        OIDCProvider,
        "metadata",
        return_value={"end_session_endpoint": endpoint},
        autospec=True,
    ):
        url = await provider.end_session_url("https://rootcoz.example/login")
    if expected_prefix is None:
        assert url is None
    else:
        assert url is not None and url.startswith(expected_prefix)
        assert must_contain in url and "?realm=x?" not in url


async def test_logout_anonymous_api_key_and_session_deletion(
    temp_db_path: Path,
) -> None:
    """Anonymous logout writes no audit row; API-key logout stays local; SSO logout deletes the DB session row."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        anon = client.post("/api/auth/logout")
        assert anon.status_code == 200 and anon.json()["idp_logout_url"] is None
        assert await _audit_actions(temp_db_path) == []

        _, raw_key = await storage.create_user("alice")
        client.post("/api/auth/login", json={"username": "alice", "api_key": raw_key})
        api_out = client.post("/api/auth/logout")
        assert api_out.status_code == 200 and api_out.json()["idp_logout_url"] is None
        assert client.get("/api/auth/me").status_code == 401

        token = await _set_session(client, "alice", auth_provider="google")
        with patch.object(OIDCProvider, "metadata", return_value={}, autospec=True):
            client.post("/api/auth/logout")
        assert (
            await storage.get_session(token) is None
            and await storage.get_session_identity(token) is None
        )


@pytest.mark.parametrize("expired", [False, True])
async def test_logout_sso_offers_idp_url_even_when_expired(
    temp_db_path: Path, expired: bool
) -> None:
    """Both live and expired SSO sessions return ``idp_logout_url``, clear local session, and audit ``offered``."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("alice")
        await _set_session(client, "alice", auth_provider="google")
        if expired:
            async with storage._connect_db() as db:
                await db.execute(
                    "UPDATE sessions SET expires_at = '2000-01-01 00:00:00'"
                )
                await db.commit()

        with patch.object(
            OIDCProvider,
            "metadata",
            return_value={"end_session_endpoint": "https://accounts.google.com/logout"},
            autospec=True,
        ):
            resp = client.post("/api/auth/logout")
        url = resp.json()["idp_logout_url"]
        assert (
            resp.status_code == 200
            and url
            and url.startswith("https://accounts.google.com/logout")
        )
        assert (
            "post_logout_redirect_uri=https%3A%2F%2Frootcoz.example%2Flogin" in url
            and "client_id=test-client-id" in url
        )
        assert client.get("/api/auth/me").status_code == 401
        if not expired:
            assert await _last_logout_reason(temp_db_path) == "offered"


@pytest.mark.parametrize(
    ("env", "provider", "patch_target", "side_effect", "expected_reason"),
    [
        ({**_SSO_ENV, **_GITHUB_ENV}, "github", None, None, "local_only"),
        (
            {"PUBLIC_BASE_URL": "https://rootcoz.example"},
            "google",
            None,
            None,
            "provider_unavailable",
        ),
        (_SSO_ENV, "google", "end_session_url", RuntimeError("provider bug"), None),
        (_SSO_ENV, "google", "metadata", AuthError("discovery_failed", "boom"), None),
        (
            {
                "SSO_GOOGLE_CLIENT_ID": "test-client-id",
                "SSO_GOOGLE_CLIENT_SECRET": "test-client-secret",  # pragma: allowlist secret
            },
            "google",
            "metadata",
            None,
            "no_public_base_url",
        ),
    ],
    ids=[
        "github-local",
        "provider-removed",
        "provider-bug",
        "unreachable",
        "no-base-url",
    ],
)
async def test_logout_resilient_when_idp_unavailable_or_broken(
    temp_db_path: Path,
    env: dict[str, str],
    provider: str,
    patch_target: str | None,
    side_effect: Exception | None,
    expected_reason: str | None,
) -> None:
    """Local logout always succeeds and deletes the session even when the IdP is absent, unreachable, or buggy."""
    for client in make_app_client(temp_db_path, env):
        await storage.create_user("alice")
        token = await _set_session(client, "alice", auth_provider=provider)
        ctx = (
            patch.object(
                OIDCProvider,
                patch_target,
                side_effect=side_effect,
                return_value={
                    "end_session_endpoint": "https://accounts.google.com/logout"
                },
                autospec=True,
            )
            if patch_target
            else contextlib.nullcontext()
        )
        with ctx:
            resp = client.post("/api/auth/logout")
        assert resp.status_code == 200 and resp.json()["idp_logout_url"] is None
        assert (
            await storage.get_session(token) is None
            and client.get("/api/auth/me").status_code == 401
        )
        if expected_reason:
            assert await _last_logout_reason(temp_db_path) == expected_reason


# -- CLI device flow ----------------------------------------------------------


async def test_device_start_validation_sanitization_origin_and_spa_shell(
    temp_db_path: Path,
) -> None:
    """Device start validates config/input, sanitizes client_name, falls back to relative URI, and keeps /login/device unredirected."""
    for client in make_app_client(temp_db_path, {}):
        assert client.post("/api/auth/sso/device/start", json={}).status_code == 404
        page = client.get(
            "/login/device", headers={"accept": "text/html"}, follow_redirects=False
        )
        assert page.status_code != 303
        _assert_spa_page(page)
        assert client.get("/api/auth/sso/device/approve/lookup").status_code == 401

    no_origin = {
        "SSO_GOOGLE_CLIENT_ID": "test-client-id",
        "SSO_GOOGLE_CLIENT_SECRET": "test-client-secret",  # pragma: allowlist secret
    }
    for client in make_app_client(temp_db_path, no_origin):
        started = _start_device(client, provider="google", client_name="laptop")
        assert (
            started["verification_uri"],
            started["interval"],
            started["expires_in"],
        ) == ("/login/device", 5, 600)

    for client in make_app_client(temp_db_path, _SSO_ENV):
        assert (
            client.post(
                "/api/auth/sso/device/start", json={"provider": "nope"}
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/auth/sso/device/start", json={"client_name": "x" * 201}
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/auth/sso/device/start",
                json={"client_name": "laptop\n[AUDIT] forged\twith tabs"},
            ).status_code
            == 200
        )
        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT details FROM audit_events WHERE action = 'auth.sso_device_started' ORDER BY id DESC LIMIT 1"
            )
            assert (
                json.loads((await cursor.fetchone())["details"])["client_name"]
                == "laptop [AUDIT] forged with tabs"
            )


@pytest.mark.parametrize(
    "cap_attr", ["MAX_LIVE_DEVICE_CODES_PER_CALLER", "MAX_LIVE_DEVICE_CODES"]
)
async def test_device_start_flood_caps(
    temp_db_path: Path, monkeypatch: pytest.MonkeyPatch, cap_attr: str
) -> None:
    """Both per-caller and global live device-code caps return 429 before inserting."""
    monkeypatch.setattr(sso_flows, cap_attr, 2)
    for client in make_app_client(temp_db_path, _SSO_ENV):
        assert client.post("/api/auth/sso/device/start", json={}).status_code == 200
        assert client.post("/api/auth/sso/device/start", json={}).status_code == 200
        assert client.post("/api/auth/sso/device/start", json={}).status_code == 429
        assert await storage.count_live_device_codes() == 2


async def test_device_poll_pending_slow_down_and_unknown_expiry(
    temp_db_path: Path,
) -> None:
    """Unapproved code answers ``pending`` then ``slow_down``; unknown code answers ``expired``."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        assert _poll(client, "never-issued") == {"status": "expired"}
        started = _start_device(client, provider="google")
        assert _poll(client, started["device_code"])["status"] == "pending"
        assert _poll(client, started["device_code"])["status"] == "slow_down"


async def test_device_flow_approve_redeem_bearer_and_audit(temp_db_path: Path) -> None:
    """Full device flow approves once, mints a Bearer-usable session, consumes the code, and audits without ``user_code``."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("alice")
        await _set_session(client, "alice", auth_provider="google")
        started = _start_device(client, client_name="laptop")

        assert (
            client.post(
                "/api/auth/sso/device/approve/lookup",
                json={"user_code": started["user_code"]},
                headers=_SAME_ORIGIN,
            ).json()["client_name"]
            == "laptop"
        )
        approved = _approve(client, started["user_code"])
        assert approved.status_code == 200 and approved.json()["provider"] == "google"
        client.cookies.clear()

        polled = _poll(client, started["device_code"])
        assert (polled["status"], polled["username"]) == ("approved", "alice")
        token = polled["token"]
        assert (await storage.get_session_identity(token))["auth_provider"] == "google"
        me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200 and me.json()["username"] == "alice"
        assert _poll(client, started["device_code"])["status"] == "expired"

        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT action, actor, details FROM audit_events WHERE action LIKE 'auth.sso_device%' ORDER BY id"
            )
            rows = [tuple(r) for r in await cursor.fetchall()]
        assert [(a, actor) for a, actor, _ in rows] == [
            ("auth.sso_device_started", "anonymous"),
            ("auth.sso_device_approved", "alice"),
            ("auth.sso_device_redeemed", "alice"),
        ]
        for action, _actor, details in rows:
            assert "user_code" not in json.loads(details or "{}"), action


@pytest.mark.parametrize(
    "case",
    [
        "cookie-provider-mismatch",
        "bearer-key-ignores-live-cookie",
        "bearer-key-ignores-expired-cookie",
        "key-cookie-does-not-stamp-requested-provider",
        "bearer-session-stamps-own-provider",
    ],
)
async def test_device_approval_provider_stamping(temp_db_path: Path, case: str) -> None:
    """Approval stamps ONLY the winning principal's ``auth_provider`` — never a stale/ambient cookie or unverified requested provider."""
    for client in make_app_client(temp_db_path, {**_SSO_ENV, **_GITHUB_ENV}):
        _, alice_key = await storage.create_user("alice")
        await storage.create_user("bob")

        if case == "cookie-provider-mismatch":
            await _set_session(client, "alice", auth_provider="github")
            assert (
                _approve(
                    client, _start_device(client, provider="google")["user_code"]
                ).status_code
                == 400
            )
        elif case in (
            "bearer-key-ignores-live-cookie",
            "bearer-key-ignores-expired-cookie",
        ):
            await _set_session(client, "bob", auth_provider="github")
            if case == "bearer-key-ignores-expired-cookie":
                async with storage._connect_db() as db:
                    await db.execute(
                        "UPDATE sessions SET expires_at = '2000-01-01 00:00:00'"
                    )
                    await db.commit()
            started = _start_device(client, provider="google")
            resp = _approve(
                client,
                started["user_code"],
                headers={"Authorization": f"Bearer {alice_key}"},
            )
            assert resp.status_code == 200 and resp.json()["provider"] is None
            async with storage._connect_db() as db:
                cursor = await db.execute(
                    "SELECT actor, details FROM audit_events WHERE action = 'auth.sso_device_approved' ORDER BY id DESC LIMIT 1"
                )
                row = await cursor.fetchone()
            assert (
                row["actor"] == "alice"
                and json.loads(row["details"])["provider"] is None
            )
        elif case == "key-cookie-does-not-stamp-requested-provider":
            await _set_session(client, "alice")
            started = _start_device(client, provider="google")
            resp = _approve(client, started["user_code"])
            assert resp.status_code == 200 and resp.json()["provider"] is None
            client.cookies.clear()
            polled = _poll(client, started["device_code"])
            assert polled["status"] == "approved" and polled["provider"] is None
            assert (await storage.get_session_identity(polled["token"]))[
                "auth_provider"
            ] is None
            async with storage._connect_db() as db:
                cursor = await db.execute(
                    "SELECT details FROM audit_events WHERE action = 'auth.sso_device_approved' ORDER BY id DESC LIMIT 1"
                )
                details = json.loads((await cursor.fetchone())["details"])
            assert (
                details["provider"] is None
                and details["requested_provider"] == "google"
            )
        else:
            g_sess = await storage.create_session(
                "alice", is_admin=False, role="reviewer", auth_provider="google"
            )
            bearer = {"Authorization": f"Bearer {g_sess}"}
            assert (
                _approve(
                    client,
                    _start_device(client, provider="github")["user_code"],
                    headers=bearer,
                ).status_code
                == 400
            )
            started = _start_device(client, provider="google")
            ok = _approve(client, started["user_code"], headers=bearer)
            assert ok.status_code == 200 and ok.json()["provider"] == "google"
            assert (
                await storage.get_session_identity(
                    _poll(client, started["device_code"])["token"]
                )
            )["auth_provider"] == "google"


async def test_device_approval_requires_same_origin_for_cookie_not_bearer(
    temp_db_path: Path,
) -> None:
    """Ambient cookie approval & lookup require same-origin proof; Bearer key does not."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        _, raw_key = await storage.create_user("alice")
        await _set_session(client, "alice")
        started = _start_device(client)

        for bad_headers in (
            {},
            {"origin": "https://evil.example"},
            {"sec-fetch-site": "same-site"},
        ):
            assert (
                _approve(client, started["user_code"], headers=bad_headers).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/auth/sso/device/approve/lookup",
                    json={"user_code": started["user_code"]},
                    headers=bad_headers,
                ).status_code
                == 403
            )
        record = await storage.get_device_code_by_user_code(started["user_code"])
        assert record is not None and record["authorized"] is False
        assert _approve(client, started["user_code"]).status_code == 200

        client.cookies.clear()
        cli_ok = _approve(
            client,
            _start_device(client)["user_code"],
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        assert cli_ok.status_code == 200 and cli_ok.json()["ok"] is True

        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT details FROM audit_events WHERE action = 'auth.sso_device_approve_refused' ORDER BY id"
            )
            reasons = [
                json.loads(r["details"])["reason"] for r in await cursor.fetchall()
            ]
        assert reasons == ["cross_origin"] * 6


async def test_device_refused_approvals_audited_without_user_code(
    temp_db_path: Path,
) -> None:
    """Unknown code (404), provider mismatch (400), and repeat approval (409) audit reasons without leaking codes."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("alice")
        await _set_session(client, "alice", auth_provider="github")
        pinned = _start_device(client, provider="google")
        open_code = _start_device(client)

        assert _approve(client, "ZZZZ-ZZZZ").status_code == 404
        assert _approve(client, pinned["user_code"]).status_code == 400
        assert _approve(client, open_code["user_code"]).status_code == 200
        assert _approve(client, open_code["user_code"]).status_code == 409

        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT action, actor, outcome, details FROM audit_events"
                " WHERE action = 'auth.sso_device_approve_refused' ORDER BY id"
            )
            rows = [tuple(r) for r in await cursor.fetchall()]

    assert len(rows) == 3 and {(a, actor, out) for a, actor, out, _ in rows} == {
        ("auth.sso_device_approve_refused", "alice", "denied")
    }
    details = [json.loads(r[3]) for r in rows]
    assert [d["reason"] for d in details] == [
        "code_not_found",
        "provider_mismatch",
        "already_approved",
    ]
    assert [d["provider"] for d in details] == [None, "google", "github"]
    for _a, _actor, _out, stored in rows:
        for code in (pinned["user_code"], open_code["user_code"], "ZZZZ-ZZZZ"):
            assert code not in stored


@pytest.mark.parametrize(
    ("mutation", "require_approval", "expected_reason"),
    [
        ("disable_before_poll", False, "account_disabled"),
        ("pending_before_poll", True, "account_pending"),
        ("rejected_before_poll", True, "account_rejected"),
        ("disable_during_exchange", False, "account_disabled"),
    ],
)
async def test_device_redemption_denies_blocked_or_disabled_account(
    temp_db_path: Path, mutation: str, require_approval: bool, expected_reason: str
) -> None:
    """Disabled/pending/rejected accounts (including TOCTOU disable inside exchange) are denied with zero new sessions."""
    env = {**_SSO_ENV, "REQUIRE_APPROVAL": "true" if require_approval else "false"}
    real_exchange = storage.exchange_device_code_for_session

    async def exchange_after_disable(device_code: str, **kwargs: object):
        assert await storage.set_user_disabled(str(kwargs["username"]), True)
        return await real_exchange(device_code, **kwargs)

    for client in make_app_client(temp_db_path, env):
        await storage.create_user("alice", status="active")
        await _set_session(client, "alice")
        started = _start_device(client)
        assert _approve(client, started["user_code"]).status_code == 200
        client.cookies.clear()

        if mutation == "disable_before_poll":
            async with storage._connect_db() as db:
                await db.execute(
                    "UPDATE users SET disabled = 1 WHERE username = 'alice'"
                )
                await db.commit()
        elif mutation in ("pending_before_poll", "rejected_before_poll"):
            status = "pending" if mutation == "pending_before_poll" else "rejected"
            async with storage._connect_db() as db:
                await db.execute(
                    "UPDATE users SET status = ? WHERE username = 'alice'", (status,)
                )
                await db.commit()

        ctx = (
            patch.object(
                storage, "exchange_device_code_for_session", exchange_after_disable
            )
            if mutation == "disable_during_exchange"
            else contextlib.nullcontext()
        )
        with ctx:
            assert _poll(client, started["device_code"]) == {"status": "denied"}

        expected_sessions = 0 if mutation == "disable_during_exchange" else 1
        assert (
            await _count("SELECT COUNT(*) AS n FROM sessions WHERE username = 'alice'")
            == expected_sessions
        )
        assert (await _last_sso_refusal(temp_db_path))["details"][
            "reason"
        ] == expected_reason


@pytest.mark.parametrize("case", ["allowed", "unlisted", "revoked_mid_exchange"])
async def test_device_redemption_domain_enforcement_and_toctou_revocation(
    temp_db_path: Path, case: str
) -> None:
    """Device redemption enforces ``SSO_ALLOWED_DOMAINS`` live, including revocation between poll read and exchange."""
    real_exchange = storage.exchange_device_code_for_session

    async def exchange_after_revocation(device_code: str, **kwargs: object):
        update_db_settings_cache({"sso_allowed_domains": "other.org"})
        return await real_exchange(device_code, **kwargs)

    for client in make_app_client(
        temp_db_path, {**_SSO_ENV, "SSO_ALLOWED_DOMAINS": "redhat.com"}
    ):
        email = "alice@elsewhere.example" if case == "unlisted" else "alice@redhat.com"
        await storage.create_user("alice", status="active")
        await _add_id("alice", "google", "sub-1", email=email)
        await _set_session(client, "alice", auth_provider="google")
        started = _start_device(client, provider="google")
        assert _approve(client, started["user_code"]).status_code == 200
        client.cookies.clear()

        ctx = (
            patch.object(
                storage, "exchange_device_code_for_session", exchange_after_revocation
            )
            if case == "revoked_mid_exchange"
            else contextlib.nullcontext()
        )
        with ctx:
            polled = _poll(client, started["device_code"])
        if case == "allowed":
            assert polled["status"] == "approved"
        else:
            assert polled["status"] == "denied"
            assert any(
                r["action"] == "auth.sso_login_failed"
                and "domain_not_allowed" in json.dumps(r.get("details", {}))
                for r in await _audit_actions(temp_db_path)
            )


@pytest.mark.parametrize("mid_exchange_race", [False, True])
async def test_device_redemption_reads_live_role_on_demotion(
    temp_db_path: Path, mid_exchange_race: bool
) -> None:
    """Demotion after approval (even between poll read and exchange transaction) wins."""
    real_exchange = storage.exchange_device_code_for_session

    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_admin_user("boss")
        await _set_session(client, "boss", role="admin", is_admin=True)
        started = _start_device(client)
        assert _approve(client, started["user_code"]).status_code == 200
        client.cookies.clear()

        if not mid_exchange_race:
            await storage.change_user_role("boss", "reviewer")
            polled = _poll(client, started["device_code"])
        else:

            async def exchange_after_demotion(device_code: str, **kwargs: object):
                await storage.change_user_role("boss", "reviewer")
                return await real_exchange(device_code, **kwargs)

            with (
                patch.object(sso_flows, "role_and_admin", return_value=("admin", True)),
                patch.object(
                    storage, "exchange_device_code_for_session", exchange_after_demotion
                ),
            ):
                polled = _poll(client, started["device_code"])

        assert polled["status"] == "approved"
        minted = await storage.get_session(polled["token"])
        assert (
            minted is not None
            and minted["role"] == "reviewer"
            and bool(minted["is_admin"]) is False
        )
        redeemed = [
            r
            for r in await _audit_actions(temp_db_path)
            if r["action"] == "auth.sso_device_redeemed"
        ]
        assert (
            redeemed
            and redeemed[0]["actor_role"] == "reviewer"
            and redeemed[0]["details"]["role"] == "reviewer"
        )


async def test_device_failed_session_write_leaves_code_redeemable(
    temp_db_path: Path,
) -> None:
    """A storage error during exchange leaves the device code unspent and retryable."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("alice")
        await _set_session(client, "alice")
        started = _start_device(client)
        assert _approve(client, started["user_code"]).status_code == 200
        client.cookies.clear()

        with (
            patch.object(
                storage,
                "exchange_device_code_for_session",
                side_effect=RuntimeError("storage down"),
            ),
            pytest.raises(RuntimeError),
        ):
            _poll(client, started["device_code"])

        assert await storage.get_device_code(started["device_code"]) is not None
        assert (
            await _count("SELECT COUNT(*) AS n FROM sessions WHERE username = 'alice'")
            == 1
        )
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE sso_device_codes SET last_polled_at = '2000-01-01 00:00:00'"
            )
            await db.commit()
        retried = _poll(client, started["device_code"])
        assert retried["status"] == "approved" and retried["token"]


async def test_device_bootstrap_admin_approve_and_redeem(temp_db_path: Path) -> None:
    """Bootstrap ``admin`` (no ``users`` row) can approve, gets 409 on repeat, and redeems an admin session."""
    for client in make_app_client(temp_db_path, _SSO_ENV):
        started = _start_device(client, client_name="laptop")
        client.cookies.set("rootcoz_session", admin_login(client)["rootcoz_session"])

        assert _approve(client, started["user_code"]).status_code == 200
        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT user_id, approved_username FROM sso_device_codes WHERE user_code = ?",
                (started["user_code"],),
            )
            row = await cursor.fetchone()
        assert row["approved_username"] == "admin" and row["user_id"] is None

        again = _approve(client, started["user_code"])
        assert (
            again.status_code == 409
            and again.json()["detail"] == "That code was already approved"
        )

        client.cookies.clear()
        polled = _poll(client, started["device_code"])
        assert (polled["status"], polled["username"]) == ("approved", "admin")
        session = await storage.get_session(polled["token"])
        assert (
            session is not None
            and session["username"] == "admin"
            and session["role"] == "admin"
            and bool(session["is_admin"]) is True
        )

        rows = await _audit_actions(temp_db_path)
        assert [
            r["actor"] for r in rows if r["action"] == "auth.sso_device_approved"
        ] == ["admin"]
        assert [
            r["details"]["reason"]
            for r in rows
            if r["action"] == "auth.sso_device_approve_refused"
        ] == ["already_approved"]
        assert [
            (r["actor"], r["details"]["role"])
            for r in rows
            if r["action"] == "auth.sso_device_redeemed"
        ] == [("admin", "admin")]


# ---------------------------------------------------------------------------
# Browser-session OIDC tokens (#183 `sso` mode credential)
# ---------------------------------------------------------------------------


#: Default-argument sentinel: a computed default (``time.time() + 300``) in the
#: signature would be frozen at import, so a long full-suite run could hand this
#: "live" fixture something that expired mid-session. Evaluated per call instead.
_UNSET: Any = object()


def _token_bundle(
    access_token: str = "rh-access-token",
    *,
    refresh_token: str | None = "rh-refresh-token",
    # A genuinely LIVE expiry: a bundle with ``expires_at=None`` AND a refresh
    # token is refreshed before use (Qodo #15), so the default models a session
    # that does not need one. The unknown-expiry paths set ``expires_at=None``
    # explicitly, which the sentinel preserves.
    expires_at: float | None = _UNSET,
    provider: str = "redhat",
) -> OAuthTokenBundle:
    if expires_at is _UNSET:
        expires_at = time.time() + 300
    return OAuthTokenBundle(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        provider=provider,
    )


def test_oauth_token_bundle_repr_never_shows_a_credential() -> None:
    """A stray log line or exception must not print a usable token."""
    bundle = _token_bundle(access_token="access-secret", refresh_token="refresh-secret")
    rendered = repr(bundle)
    assert "access-secret" not in rendered
    assert "refresh-secret" not in rendered
    assert "provider='redhat'" in rendered


def _jwt(claims: dict[str, Any] | str) -> str:
    """An UNSIGNED JWT-shaped string carrying *claims* in its payload.

    Only the payload is read (as a refresh hint), so the signature is a
    placeholder — the same shape an IdP's access token has on the wire.
    """
    body = claims if isinstance(claims, str) else json.dumps(claims)
    payload = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class TestParseTokenBundleExpiryHint:
    """Qodo #15: a bundle's expiry is not left unknown when the token says it.

    Some IdPs omit ``expires_in`` from the token response, which used to leave
    ``expires_at=None`` — and an unknown expiry cannot fire the refresh
    margin, so the token was used until the server rejected it. The token's
    own (UNVERIFIED) ``exp`` is the fallback, and only ever as a hint.
    """

    @pytest.mark.parametrize(
        "expires_in",
        [None, "3600", 0, -1, True],
        ids=["absent", "string", "zero", "negative", "bool"],
    )
    def test_jwt_exp_becomes_the_expiry_when_expires_in_is_unusable(
        self, expires_in: Any
    ) -> None:
        exp = int(time.time()) + 3600
        provider = OIDCProvider(client_id="cid", client_secret="s", issuer="https://i")
        token: dict[str, Any] = {"access_token": _jwt({"exp": exp})}
        if expires_in is not None:
            token["expires_in"] = expires_in

        bundle = provider._parse_token_bundle(token)

        assert bundle.expires_at == float(exp)

    def test_expires_in_wins_over_the_jwt_hint(self) -> None:
        """A reported lifetime is authoritative; the token is only a fallback."""
        provider = OIDCProvider(client_id="cid", client_secret="s", issuer="https://i")
        token = {
            "access_token": _jwt({"exp": int(time.time()) - 3600}),
            "expires_in": 3600,
        }

        bundle = provider._parse_token_bundle(token)

        assert bundle.expires_at is not None
        assert bundle.expires_at > time.time() + 3000

    @pytest.mark.parametrize(
        ("access_token", "label"),
        [
            ("opaque-access-token", "opaque"),
            ("only.two-parts", "not-a-jwt"),
            ("header.%%%.signature", "malformed-base64"),
            (_jwt("not json at all"), "malformed-json"),
            (_jwt([1, 2, 3]), "payload-not-an-object"),
            (_jwt({"sub": "no-exp"}), "no-exp"),
            (_jwt({"exp": "3600"}), "exp-string"),
            (_jwt({"exp": True}), "exp-bool"),
            (_jwt({"exp": -1}), "exp-negative"),
        ],
    )
    def test_an_unusable_token_keeps_the_expiry_unknown(
        self, access_token: str, label: str
    ) -> None:
        """Never invent an expiry: an unknown one still triggers the refresh."""
        provider = OIDCProvider(client_id="cid", client_secret="s", issuer="https://i")

        bundle = provider._parse_token_bundle({"access_token": access_token})

        assert bundle.expires_at is None, label

    @pytest.mark.parametrize(
        "exp",
        [10**400, float("inf"), float("nan")],
        ids=["overflow-int", "inf", "nan"],
    )
    def test_jwt_expiry_hint_rejects_non_finite_exp(self, exp: float) -> None:
        token = _jwt(json.dumps({"exp": exp}, allow_nan=True))
        assert oidc_module._jwt_expiry_hint(token) is None

    @pytest.mark.parametrize(
        "expires_in",
        [10**400, float("inf"), float("nan")],
        ids=["overflow-int", "inf", "nan"],
    )
    def test_parse_token_bundle_ignores_non_finite_expires_in(
        self, expires_in: float
    ) -> None:
        provider = OIDCProvider(client_id="cid", client_secret="s", issuer="https://i")
        bundle = provider._parse_token_bundle(
            {"access_token": "opaque-access-token", "expires_in": expires_in}
        )
        assert bundle.expires_at is None


def test_oauth_tokens_round_trip_through_encryption() -> None:
    bundle = _token_bundle(expires_at=time.time() + 300)
    ciphertext = encrypt_oauth_tokens(bundle)

    assert "rh-access-token" not in ciphertext
    assert "rh-refresh-token" not in ciphertext
    assert decrypt_oauth_tokens(ciphertext) == bundle


@pytest.mark.parametrize(
    ("raw", "seal"),
    [
        (None, False),
        ("", False),
        ("not-a-fernet-token", False),
        ("not json", True),
        (json.dumps({"refresh_token": "only-a-refresh-token"}), True),
    ],
    ids=[
        "none",
        "empty",
        "not-a-fernet-token",
        "sealed-not-json",
        "sealed-missing-access-token",
    ],
)
def test_unusable_oauth_token_blobs_decrypt_to_none(
    raw: str | None, seal: bool
) -> None:
    """Corrupt or empty input is "no tokens", never a half-usable bundle."""
    ciphertext = encrypt_value(raw) if seal and raw is not None else raw
    assert decrypt_oauth_tokens(ciphertext) is None


@pytest.mark.parametrize(
    "expires_at",
    [10**400, float("inf"), float("nan")],
    ids=["overflow-int", "inf", "nan"],
)
def test_decrypt_oauth_tokens_drops_non_finite_expires_at(
    expires_at: float,
) -> None:
    """Non-finite or overflowing ``expires_at`` becomes ``None`` without raising."""
    raw = json.dumps(
        {
            "access_token": "tok",
            "refresh_token": "ref",
            "expires_at": expires_at,
            "provider": "redhat",
        },
        allow_nan=True,
    )
    bundle = decrypt_oauth_tokens(encrypt_value(raw))
    assert bundle is not None
    assert bundle.access_token == "tok"
    assert bundle.refresh_token == "ref"
    assert bundle.provider == "redhat"
    assert bundle.expires_at is None


def test_plaintext_json_is_not_a_token_blob() -> None:
    """An unsealed JSON blob must not be trusted as if the server sealed it.

    The session column is attacker-reachable data; only ciphertext the server
    produced can carry the caller's delegated credential.
    """
    assert decrypt_oauth_tokens('{"access_token": "plain-tok"}') is None


async def test_oidc_exchange_keeps_tokens_out_of_the_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``oauth_tokens`` is a separate field: claims reach audit/ticket JSON."""
    provider = RedHatSSOProvider(
        client_id="cid", client_secret="sec", issuer=_REDHAT_REALM
    )
    token = {
        "access_token": "access-token",
        "refresh_token": "refresh-token",
        "expires_in": 300,
    }
    monkeypatch.setattr(
        provider,
        "metadata",
        AsyncMock(return_value={"token_endpoint": f"{_REDHAT_REALM}/token"}),
    )
    monkeypatch.setattr(provider, "_post_token", AsyncMock(return_value=token))
    monkeypatch.setattr(
        provider,
        "_claims_from_token",
        AsyncMock(
            return_value={
                "sub": "rh-1",
                "email": "alice@redhat.com",
                "preferred_username": "alice",
            }
        ),
    )

    claims = await provider.exchange(
        code="c", redirect_uri="https://rootcoz.example/api/auth/sso/redhat/callback"
    )

    assert claims.oauth_tokens is not None
    assert claims.oauth_tokens.access_token == "access-token"
    assert claims.oauth_tokens.refresh_token == "refresh-token"
    assert claims.oauth_tokens.provider == "redhat"
    assert "access_token" not in claims.claims
    assert "refresh_token" not in claims.claims


async def test_refresh_access_token_keeps_the_old_refresh_token_when_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Some providers do not rotate the refresh token — keep the one we sent."""
    provider = RedHatSSOProvider(
        client_id="cid", client_secret="sec", issuer=_REDHAT_REALM
    )
    monkeypatch.setattr(
        provider,
        "metadata",
        AsyncMock(return_value={"token_endpoint": f"{_REDHAT_REALM}/token"}),
    )
    seen: dict[str, Any] = {}

    async def fake_request(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        seen["method"] = method
        return {"access_token": "refreshed-token", "expires_in": 300}

    monkeypatch.setattr(oidc_module, "request_json", fake_request)

    bundle = await provider.refresh_access_token("old-refresh-token")

    assert bundle.access_token == "refreshed-token"
    assert bundle.refresh_token == "old-refresh-token"
    assert bundle.provider == "redhat"
    assert bundle.expires_at is not None
    assert seen["data"]["grant_type"] == "refresh_token"
    assert seen["data"]["refresh_token"] == "old-refresh-token"
    assert seen["data"]["client_id"] == "cid"


async def test_refresh_access_token_reports_a_provider_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = RedHatSSOProvider(
        client_id="cid", client_secret="sec", issuer=_REDHAT_REALM
    )
    monkeypatch.setattr(
        provider,
        "metadata",
        AsyncMock(return_value={"token_endpoint": f"{_REDHAT_REALM}/token"}),
    )

    async def failing_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AuthError("token_refresh_failed", "the IdP said no")

    monkeypatch.setattr(oidc_module, "request_json", failing_request)

    with pytest.raises(AuthError) as excinfo:
        await provider.refresh_access_token("refresh-token")
    assert excinfo.value.reason == "token_refresh_failed"


async def test_exchange_token_for_audience_uses_rfc8693(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin every field of the token-exchange request — Keycloak needs them."""
    provider = RedHatSSOProvider(
        client_id="cid", client_secret="sec", issuer=_REDHAT_REALM
    )
    monkeypatch.setattr(
        provider,
        "metadata",
        AsyncMock(return_value={"token_endpoint": f"{_REDHAT_REALM}/token"}),
    )
    seen: dict[str, Any] = {}

    async def fake_request(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        seen["method"] = method
        return {"access_token": "audience-token", "expires_in": 300}

    monkeypatch.setattr(oidc_module, "request_json", fake_request)

    bundle = await provider.exchange_token_for_audience(
        subject_token="subject-token", audience="resultsdb", scope="openid"
    )

    data = seen["data"]
    assert seen["method"] == "POST"
    assert data["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
    assert data["subject_token"] == "subject-token"
    assert data["subject_token_type"] == (
        "urn:ietf:params:oauth:token-type:access_token"
    )
    assert data["requested_token_type"] == (
        "urn:ietf:params:oauth:token-type:access_token"
    )
    assert data["audience"] == "resultsdb"
    assert data["scope"] == "openid"
    assert data["client_id"] == "cid"
    assert bundle.access_token == "audience-token"
    assert bundle.provider == "redhat"


async def test_exchange_token_for_audience_omits_an_unset_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = RedHatSSOProvider(
        client_id="cid", client_secret="sec", issuer=_REDHAT_REALM
    )
    monkeypatch.setattr(
        provider,
        "metadata",
        AsyncMock(return_value={"token_endpoint": f"{_REDHAT_REALM}/token"}),
    )
    seen: dict[str, Any] = {}

    async def fake_request(_method: str, _url: str, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"access_token": "audience-token"}

    monkeypatch.setattr(oidc_module, "request_json", fake_request)

    await provider.exchange_token_for_audience(
        subject_token="subject-token", audience="resultsdb"
    )
    assert "scope" not in seen["data"]


async def test_exchange_token_for_audience_reports_a_provider_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = RedHatSSOProvider(
        client_id="cid", client_secret="sec", issuer=_REDHAT_REALM
    )
    monkeypatch.setattr(
        provider,
        "metadata",
        AsyncMock(return_value={"token_endpoint": f"{_REDHAT_REALM}/token"}),
    )

    async def failing_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AuthError("token_exchange_failed", "the IdP said no")

    monkeypatch.setattr(oidc_module, "request_json", failing_request)

    with pytest.raises(AuthError) as excinfo:
        await provider.exchange_token_for_audience(
            subject_token="subject-token", audience="resultsdb"
        )
    assert excinfo.value.reason == "token_exchange_failed"


def _redhat_claims(bundle: OAuthTokenBundle) -> ClaimSet:
    return replace(
        ClaimSet(
            subject="rh-1",
            username_hint="alice",
            email="alice@redhat.com",
            claims={"sub": "rh-1", "email": "alice@redhat.com"},
        ),
        oauth_tokens=bundle,
    )


async def test_a_redhat_browser_login_stores_the_encrypted_token_blob(
    temp_db_path: Path,
) -> None:
    """A directly resolved (linked) login keeps the IdP tokens for delegated calls."""
    bundle = _token_bundle(expires_at=time.time() + 300)
    for client in make_app_client(temp_db_path, _REDHAT_ENV):
        await storage.create_user("alice")
        await storage.add_user_identity(
            "alice", "redhat", "rh-1", eligibility_check=_default_eligibility_check
        )
        sealed, state = _sealed(provider="redhat")
        client.cookies.set(sso_state.STATE_COOKIE, sealed)
        with patch.object(
            RedHatSSOProvider,
            "exchange",
            return_value=_redhat_claims(bundle),
            autospec=True,
        ):
            response = client.get(
                f"/api/auth/sso/redhat/callback?code=abc&state={state}",
                follow_redirects=False,
            )

        assert response.status_code == 303, response.text
        session_token = client.cookies.get("rootcoz_session")
        stored = await storage.get_session_sso_tokens(session_token)
        assert stored
        assert decrypt_oauth_tokens(stored) == bundle
        # Encrypted at rest: neither credential appears in the column.
        assert "rh-access-token" not in stored
        assert "rh-refresh-token" not in stored


@pytest.mark.parametrize("finish", ["create", "link"])
async def test_a_first_login_ticket_carries_the_tokens_into_the_session(
    temp_db_path: Path, finish: str
) -> None:
    """The choice screen must not drop the tokens the callback received."""
    bundle = _token_bundle(expires_at=time.time() + 300)
    for client in make_app_client(temp_db_path, _REDHAT_ENV):
        api_key = ""
        if finish == "link":
            _, api_key = await storage.create_user("bob", role="reviewer")
        sealed, state = _sealed(provider="redhat")
        client.cookies.set(sso_state.STATE_COOKIE, sealed)
        with patch.object(
            RedHatSSOProvider,
            "exchange",
            return_value=_redhat_claims(bundle),
            autospec=True,
        ):
            response = client.get(
                f"/api/auth/sso/redhat/callback?code=abc&state={state}",
                follow_redirects=False,
            )

        assert response.status_code == 303, response.text
        location = response.headers["location"]
        ticket = unquote(location.split("sso_ticket=", 1)[1])
        record = await storage.peek_sso_ticket(ticket)
        assert record is not None
        assert decrypt_oauth_tokens(record["sso_tokens_enc"]) == bundle

        finished = (
            client.post(
                "/api/auth/sso/create",
                json={"ticket": ticket, "username": "alice"},
            )
            if finish == "create"
            else client.post(
                "/api/auth/sso/link",
                json={"ticket": ticket, "username": "bob", "api_key": api_key},
            )
        )

        assert finished.status_code == 200, finished.text
        session_token = client.cookies.get("rootcoz_session")
        stored = await storage.get_session_sso_tokens(session_token)
        assert decrypt_oauth_tokens(stored) == bundle


async def test_a_google_browser_login_stores_no_token_blob(
    temp_db_path: Path,
) -> None:
    """Only Red Hat SSO tokens are useful for delegated calls; others stay token-free."""
    bundle = _token_bundle(provider="google")
    for client in make_app_client(temp_db_path, _SSO_ENV):
        await storage.create_user("alice")
        await storage.add_user_identity(
            "alice", "google", "sub-1", eligibility_check=_default_eligibility_check
        )
        sealed, state = _sealed()
        client.cookies.set(sso_state.STATE_COOKIE, sealed)
        with patch.object(
            GoogleProvider,
            "exchange",
            return_value=replace(_claims(), oauth_tokens=bundle),
            autospec=True,
        ):
            response = client.get(
                f"/api/auth/sso/google/callback?code=abc&state={state}",
                follow_redirects=False,
            )

        assert response.status_code == 303, response.text
        session_token = client.cookies.get("rootcoz_session")
        assert await storage.get_session_sso_tokens(session_token) is None


# ---------------------------------------------------------------------------
# Delegated Red Hat SSO tokens for a downstream service (Greenwave `sso` mode)
# ---------------------------------------------------------------------------

_WAIVERDB_URL = "https://waiverdb.example.com"


def _delegated_settings(**kwargs: Any) -> Any:
    """Settings with only the Red Hat SSO client configured (env cleared)."""
    from pydantic import SecretStr

    from rootcoz.config import Settings

    base: dict[str, Any] = {
        "greenwave_url": _WAIVERDB_URL,
        "greenwave_auth_mode": "sso",
        "sso_redhat_issuer": _REDHAT_REALM,
        "sso_redhat_client_id": "rootcoz",
        "sso_redhat_client_secret": SecretStr("sec"),  # pragma: allowlist secret
    }
    base.update(kwargs)
    with patch.dict(os.environ, {}, clear=True):
        return Settings(_env_file=None, **base)


def _fake_redhat_provider() -> Any:
    """A provider whose refresh/exchange calls the test controls."""
    provider = AsyncMock()
    provider.refresh_access_token = AsyncMock()
    provider.exchange_token_for_audience = AsyncMock()
    return provider


class _SessionStore:
    """A one-session store stand-in whose writes stick (unless told not to)."""

    def __init__(
        self, bundle: OAuthTokenBundle | None, *, update_lands: bool = True
    ) -> None:
        self.blob = encrypt_oauth_tokens(bundle) if bundle is not None else None
        self.update_lands = update_lands
        self.writes = 0

    async def get_session_sso_tokens(self, _token: str) -> str | None:
        return self.blob

    async def update_session_sso_tokens(
        self,
        _token: str,
        blob: str | None,
        expected_sso_tokens_enc: str | None = None,
    ) -> bool:
        self.writes += 1
        if not self.update_lands:
            return False
        # Compare-and-set, like the real store: a write that read an older
        # ciphertext must not land on top of a newer (or revoked) one.
        if expected_sso_tokens_enc is not None and expected_sso_tokens_enc != self.blob:
            return False
        self.blob = blob
        return True


class _RotatingSessionStore(_SessionStore):
    """Store stand-in that swaps in a rotated ciphertext on the 2nd read."""

    def __init__(self, initial: OAuthTokenBundle, rotated: OAuthTokenBundle) -> None:
        super().__init__(initial)
        self._rotated_blob = encrypt_oauth_tokens(rotated)
        self._reads = 0

    async def get_session_sso_tokens(self, _token: str) -> str | None:
        self._reads += 1
        if self._reads == 2:
            self.blob = self._rotated_blob
        return self.blob


@contextlib.contextmanager
def _delegated_env(store: _SessionStore, provider: Any = None):
    """Point the resolver at the in-memory store and a controllable provider."""
    provider = provider if provider is not None else _fake_redhat_provider()
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(
                storage, "get_session_sso_tokens", store.get_session_sso_tokens
            )
        )
        stack.enter_context(
            patch.object(
                storage, "update_session_sso_tokens", store.update_session_sso_tokens
            )
        )
        stack.enter_context(
            patch.object(RedHatSSOProvider, "from_settings", return_value=provider)
        )
        yield provider


async def _resolve_delegated(
    settings: Any,
    store: _SessionStore,
    provider: Any = None,
    *,
    auth_strategy: str = "session",
    auth_provider: str | None = "redhat",
) -> Any:
    """Run the delegated resolver against the in-memory session store."""
    from rootcoz.auth.sso import tokens as sso_tokens

    with _delegated_env(store, provider):
        return await sso_tokens.resolve_redhat_sso_tokens(
            settings,
            # One lock per session token: a unique token keeps this test's
            # lock out of any other test's event loop.
            session_token=f"sess-{id(store)}",
            auth_strategy=auth_strategy,
            auth_provider=auth_provider,
        )


class TestResolveDelegatedRedHatTokens:
    """Delegated tokens fail closed; only a browser Red Hat session works."""

    @pytest.mark.parametrize(
        ("auth_strategy", "auth_provider"),
        [("api_key", None), ("proxy", None), ("session", "google")],
    )
    async def test_refuses_a_caller_without_a_browser_redhat_session(
        self, auth_strategy: str, auth_provider: str | None
    ) -> None:
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(
                _delegated_settings(),
                _SessionStore(_token_bundle()),
                auth_strategy=auth_strategy,
                auth_provider=auth_provider,
            )
        assert excinfo.value.status_code == 400

    async def test_refuses_a_session_with_no_stored_tokens(self) -> None:
        """A CLI device-flow session carries no OIDC bundle — 401, never a fallback."""
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(_delegated_settings(), _SessionStore(None))
        assert excinfo.value.status_code == 401

    async def test_refuses_a_bundle_from_another_provider(self) -> None:
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(
                _delegated_settings(), _SessionStore(_token_bundle(provider="google"))
            )
        assert excinfo.value.status_code == 401

    async def test_a_deployment_without_the_sso_client_refuses(self) -> None:
        """No client to refresh/exchange with is a server config error (422)."""
        from rootcoz.auth.sso.tokens import DelegatedTokenError
        from rootcoz.config import Settings

        with patch.dict(os.environ, {}, clear=True):
            settings = Settings(
                _env_file=None,
                greenwave_url=_WAIVERDB_URL,
                greenwave_auth_mode="sso",
            )
        from rootcoz.auth.sso import tokens as sso_tokens

        # from_settings is NOT patched: this is the real "no client" answer.
        store = _SessionStore(_token_bundle())
        with (
            patch.object(
                storage, "get_session_sso_tokens", store.get_session_sso_tokens
            ),
            pytest.raises(DelegatedTokenError) as excinfo,
        ):
            await sso_tokens.resolve_redhat_sso_tokens(
                settings,
                session_token="sess",
                auth_strategy="session",
                auth_provider="redhat",
            )
        assert excinfo.value.status_code == 422

    async def test_direct_token_mode_returns_the_session_access_token(self) -> None:
        provider = _fake_redhat_provider()
        tokens = await _resolve_delegated(
            _delegated_settings(),
            _SessionStore(_token_bundle(access_token="caller-access")),
            provider,
        )
        assert tokens.access_token == "caller-access"
        assert tokens.token_refreshed is False
        provider.exchange_token_for_audience.assert_not_awaited()

    async def test_an_unknown_expiry_with_a_refresh_token_is_refreshed(self) -> None:
        """Qodo #15: ``expires_at=None`` + a refresh token means "refresh now".

        An IdP that reports no lifetime leaves the expiry unknown, so the
        token may be expiring right now. Refreshing is the only way to learn
        its lifetime, and a refresh token is available — so the resolver must
        not hand out a possibly-dead token.
        """
        provider = _fake_redhat_provider()
        provider.refresh_access_token.return_value = _token_bundle(
            access_token="refreshed-access",
            refresh_token="rotated-refresh",
            expires_at=time.time() + 3600,
        )
        store = _SessionStore(
            _token_bundle(
                access_token="unknown-expiry-access",
                refresh_token="old-refresh",
                expires_at=None,
            )
        )

        tokens = await _resolve_delegated(_delegated_settings(), store, provider)

        assert tokens.access_token == "refreshed-access"
        assert tokens.token_refreshed is True
        provider.refresh_access_token.assert_awaited_once_with("old-refresh")

    @pytest.mark.parametrize(
        (
            "initial_expires_offset",
            "refreshed_access_token",
            "refreshed_expires_offset",
        ),
        [
            (-3600, "refreshed-access", 3600),
            (None, "refreshed-access", 3600),
            (None, "opaque-access", None),
            (-30, "short-lived-access", TOKEN_REFRESH_MARGIN_SECONDS / 2),
        ],
        ids=[
            "expired-to-long-lived",
            "unknown-to-long-lived",
            "unknown-to-opaque",
            "expired-to-short-lived",
        ],
    )
    async def test_concurrent_requests_coalesce_to_one_refresh(
        self,
        initial_expires_offset: float | None,
        refreshed_access_token: str,
        refreshed_expires_offset: float | None,
    ) -> None:
        """Single-flight: 5 racing callers spend the refresh token ONCE.

        Replaying a refresh token triggers IdP grant revocation, so the
        per-session lock plus ciphertext check must collapse concurrent bursts
        even when the rotated bundle has an unknown or short-lived expiry.
        """
        refresh_calls: list[str] = []

        async def _slow_refresh(refresh_token: str) -> OAuthTokenBundle:
            refresh_calls.append(refresh_token)
            await asyncio.sleep(0)  # yield while holding the lock
            return _token_bundle(
                access_token=refreshed_access_token,
                refresh_token="rotated-refresh",
                expires_at=(
                    None
                    if refreshed_expires_offset is None
                    else time.time() + refreshed_expires_offset
                ),
            )

        provider = _fake_redhat_provider()
        provider.refresh_access_token.side_effect = _slow_refresh
        store = _SessionStore(
            _token_bundle(
                expires_at=(
                    None
                    if initial_expires_offset is None
                    else time.time() + initial_expires_offset
                )
            )
        )

        from rootcoz.auth.sso import tokens as sso_tokens

        with _delegated_env(store, provider):
            resolved = await asyncio.gather(
                *(
                    sso_tokens.resolve_redhat_sso_tokens(
                        _delegated_settings(),
                        session_token=f"sess-{id(store)}",
                        auth_strategy="session",
                        auth_provider="redhat",
                    )
                    for _ in range(5)
                )
            )

        assert refresh_calls == ["rh-refresh-token"]
        assert store.writes == 1
        assert [t.access_token for t in resolved] == [refreshed_access_token] * 5
        assert [t.token_refreshed for t in resolved].count(True) == 1

    async def test_expired_concurrently_rotated_bundle_is_refreshed_again(
        self,
    ) -> None:
        """A rotated bundle that is already expired is never reused; refresh it."""
        provider = _fake_redhat_provider()
        provider.refresh_access_token.return_value = _token_bundle(
            access_token="fresh-access",
            refresh_token="newest-refresh",
            expires_at=time.time() + 3600,
        )
        store = _RotatingSessionStore(
            initial=_token_bundle(
                access_token="initial-expired",
                refresh_token="old-refresh",
                expires_at=time.time() - 60,
            ),
            rotated=_token_bundle(
                access_token="rotated-expired",
                refresh_token="rotated-refresh",
                expires_at=time.time() - 5,
            ),
        )

        tokens = await _resolve_delegated(_delegated_settings(), store, provider)

        assert tokens.access_token == "fresh-access"
        assert tokens.token_refreshed is True
        provider.refresh_access_token.assert_awaited_once_with("rotated-refresh")
        assert store.writes == 1
        persisted = decrypt_oauth_tokens(store.blob)
        assert persisted is not None
        assert persisted.access_token == "fresh-access"

    async def test_expired_rotated_bundle_without_refresh_token_fails_closed(
        self,
    ) -> None:
        """An already-expired rotated bundle with no refresh token answers 401."""
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        provider = _fake_redhat_provider()
        store = _RotatingSessionStore(
            initial=_token_bundle(
                access_token="initial-expired",
                refresh_token="old-refresh",
                expires_at=time.time() - 60,
            ),
            rotated=_token_bundle(
                access_token="rotated-expired",
                refresh_token=None,
                expires_at=time.time() - 5,
            ),
        )

        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(_delegated_settings(), store, provider)

        assert excinfo.value.status_code == 401
        provider.refresh_access_token.assert_not_awaited()
        assert store.writes == 0

    async def test_an_unknown_expiry_without_a_refresh_token_passes_through(
        self,
    ) -> None:
        """Nothing to refresh with: the token is used as-is (no 401, no call)."""
        provider = _fake_redhat_provider()
        store = _SessionStore(
            _token_bundle(
                access_token="opaque-access", refresh_token=None, expires_at=None
            )
        )

        tokens = await _resolve_delegated(_delegated_settings(), store, provider)

        assert tokens.access_token == "opaque-access"
        assert tokens.token_refreshed is False
        provider.refresh_access_token.assert_not_awaited()
        assert store.writes == 0

    async def test_expired_token_is_refreshed_and_persisted(self) -> None:
        provider = _fake_redhat_provider()
        provider.refresh_access_token.return_value = _token_bundle(
            access_token="refreshed-access",
            refresh_token="rotated-refresh",
            expires_at=time.time() + 3600,
        )
        store = _SessionStore(
            _token_bundle(
                access_token="expired-access",
                refresh_token="old-refresh",
                expires_at=time.time() - 3600,
            )
        )

        tokens = await _resolve_delegated(_delegated_settings(), store, provider)

        assert tokens.access_token == "refreshed-access"
        assert tokens.token_refreshed is True
        provider.refresh_access_token.assert_awaited_once_with("old-refresh")
        # The rotated bundle replaces the stored one, so the next push does not
        # refresh again and the browser session keeps working.
        persisted = decrypt_oauth_tokens(store.blob)
        assert persisted is not None
        assert persisted.access_token == "refreshed-access"
        assert persisted.refresh_token == "rotated-refresh"

    async def test_a_session_revoked_mid_refresh_fails_closed(self) -> None:
        """A refresh whose write does not land (logout/revoke) must not be used."""
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        provider = _fake_redhat_provider()
        provider.refresh_access_token.return_value = _token_bundle(
            access_token="refreshed-access", expires_at=time.time() + 3600
        )
        store = _SessionStore(
            _token_bundle(expires_at=time.time() - 3600), update_lands=False
        )

        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(_delegated_settings(), store, provider)

        assert excinfo.value.status_code == 401
        provider.refresh_access_token.assert_awaited_once()

    async def test_a_session_unlinked_mid_refresh_cannot_resurrect_the_blob(
        self, temp_db_path: Path
    ) -> None:
        """A revocation that lands during the IdP call wins; the push gets 401.

        The refresh read the bundle before the unlink and would persist the
        rotated one afterwards, putting revoked IdP tokens back on the row.
        Against the real store (temp SQLite) the compare-and-set must refuse
        that write, so the blob stays NULL and the caller is refused.
        """
        from rootcoz.auth.sso import tokens as sso_tokens
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.create_user("alice")
            await storage.add_user_identity(
                "alice",
                "redhat",
                "rh-sub-1",
                eligibility_check=_default_eligibility_check,
            )
            session_token = await storage.create_session(
                "alice",
                auth_provider="redhat",
                sso_tokens_enc=encrypt_oauth_tokens(
                    _token_bundle(
                        access_token="expired-access",
                        refresh_token="old-refresh",
                        expires_at=time.time() - 3600,
                    )
                ),
            )

            async def _unlink_mid_refresh(_refresh_token: str) -> OAuthTokenBundle:
                # The browser unlinks Red Hat SSO while the IdP call is out.
                assert (
                    await storage.unlink_user_identity("alice", "redhat") == "deleted"
                )
                return _token_bundle(
                    access_token="refreshed-access",
                    refresh_token="rotated-refresh",
                    expires_at=time.time() + 3600,
                )

            provider = _fake_redhat_provider()
            provider.refresh_access_token.side_effect = _unlink_mid_refresh
            with (
                patch.object(RedHatSSOProvider, "from_settings", return_value=provider),
                pytest.raises(DelegatedTokenError) as excinfo,
            ):
                await sso_tokens.resolve_redhat_sso_tokens(
                    _delegated_settings(),
                    session_token=session_token,
                    auth_strategy="session",
                    auth_provider="redhat",
                )

            assert excinfo.value.status_code == 401
            provider.refresh_access_token.assert_awaited_once_with("old-refresh")
            # The revoked blob is NEVER resurrected.
            assert await storage.get_session_sso_tokens(session_token) is None

    async def test_valid_within_margin_token_without_refresh_token_is_returned_directly(
        self,
    ) -> None:
        """Valid non-refreshable tokens pass through even inside the refresh margin."""
        provider = _fake_redhat_provider()
        store = _SessionStore(
            _token_bundle(
                access_token="still-valid-access",
                refresh_token=None,
                expires_at=time.time() + TOKEN_REFRESH_MARGIN_SECONDS / 2,
            )
        )

        tokens = await _resolve_delegated(_delegated_settings(), store, provider)

        assert tokens.access_token == "still-valid-access"
        assert tokens.token_refreshed is False
        provider.refresh_access_token.assert_not_awaited()
        assert store.writes == 0

    @pytest.mark.parametrize(
        "expires_offset",
        [-1, -3600],
        ids=["just-expired", "long-expired"],
    )
    async def test_expired_token_without_a_refresh_token_is_refused(
        self, expires_offset: float
    ) -> None:
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        provider = _fake_redhat_provider()
        expired = _token_bundle(
            refresh_token=None, expires_at=time.time() + expires_offset
        )
        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(
                _delegated_settings(), _SessionStore(expired), provider
            )
        assert excinfo.value.status_code == 401
        provider.refresh_access_token.assert_not_awaited()

    async def test_a_refused_refresh_is_a_401(self) -> None:
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        provider = _fake_redhat_provider()
        provider.refresh_access_token.side_effect = AuthError("token_refresh_failed")
        expired = _token_bundle(expires_at=time.time() - 3600)
        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(
                _delegated_settings(), _SessionStore(expired), provider
            )
        assert excinfo.value.status_code == 401

    async def test_configured_audience_is_exchanged_for_waiverdb(self) -> None:
        provider = _fake_redhat_provider()
        provider.exchange_token_for_audience.return_value = _token_bundle(
            "waiverdb-token", refresh_token=None
        )
        tokens = await _resolve_delegated(
            _delegated_settings(greenwave_sso_audience="waiverdb"),
            _SessionStore(_token_bundle(access_token="session-access")),
            provider,
        )
        provider.exchange_token_for_audience.assert_awaited_once_with(
            subject_token="session-access", audience="waiverdb"
        )
        assert tokens.access_token == "waiverdb-token"

    async def test_a_refused_exchange_is_a_502(self) -> None:
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        provider = _fake_redhat_provider()
        provider.exchange_token_for_audience.side_effect = AuthError(
            "token_exchange_failed"
        )
        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(
                _delegated_settings(greenwave_sso_audience="waiverdb"),
                _SessionStore(_token_bundle()),
                provider,
            )
        assert excinfo.value.status_code == 502
        assert "WaiverDB" in str(excinfo.value)

    async def test_an_unusable_token_is_a_401(self) -> None:
        from rootcoz.auth.sso.tokens import DelegatedTokenError

        with pytest.raises(DelegatedTokenError) as excinfo:
            await _resolve_delegated(
                _delegated_settings(),
                _SessionStore(_token_bundle(access_token="two words")),
            )
        assert excinfo.value.status_code == 401
