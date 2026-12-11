"""Unit tests for the Greenwave auth strategies (issue #183).

The kerberos tests use FAKE ``spnego`` and ``gssapi`` modules (no KDC in CI);
the OIDC tests use ``httpx.MockTransport``. No test ever needs a real Kerberos
or OIDC infrastructure.
"""

import asyncio
import base64
import gc
import logging
import os
import ssl
import sys
import threading
import types
import warnings
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from rootcoz.config import (
    Settings,
    greenwave_krb5_component_error,
    greenwave_method_missing_fields,
    greenwave_scheme_error,
    greenwave_token_shape_error,
    is_sendable_bearer_value,
)
from rootcoz.exporters.base import ExporterPrerequisiteError
from rootcoz.exporters.greenwave_auth import (
    GreenwaveAuthError,
    UserSSOGreenwaveTokens,
    _kerberos_hostname,
    build_greenwave_auth,
    scrub_greenwave_paths,
)
from tests.conftest import (
    capture_main_logs,
    failing_spnego_module,
    fake_spnego_module,
    fresh_spnego_record,
    write_mtls_credentials,
)

WAIVERDB_URL = "https://waiverdb.example.com"
TOKEN_URL = "https://sso.example.com/protocol/openid-connect/token"


def _settings(**kwargs: Any) -> Settings:
    """Build Settings with a cleared environment (deterministic defaults)."""
    with patch.dict(os.environ, {}, clear=True):
        return Settings(_env_file=None, **kwargs)


def _bearer_settings() -> Settings:
    return _settings(
        enable_greenwave=True,
        greenwave_url=WAIVERDB_URL,
        greenwave_auth_mode="bearer",
        greenwave_api_token=SecretStr("wdb-token"),  # pragma: allowlist secret
    )


def _transport_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _negotiate_handler() -> Any:
    """Handler that challenges once with Negotiate, then answers 200."""
    server_token = base64.b64encode(b"server-challenge").decode()

    def handler(request: httpx.Request) -> httpx.Response:
        if "Authorization" not in request.headers:
            return httpx.Response(
                401, headers={"WWW-Authenticate": f"Negotiate {server_token}"}
            )
        return httpx.Response(200, json={})

    return handler


async def _get_with(strategy_auth: httpx.Auth | None, handler) -> httpx.Response:
    async with _transport_client(handler) as client:
        return await client.get(f"{WAIVERDB_URL}/api/v1.0/waivers/", auth=strategy_auth)


class TestBearerMode:
    async def test_bearer_header_and_client_kwargs(self):
        strategy = build_greenwave_auth(_bearer_settings())
        assert strategy.mode == "bearer"
        assert strategy.client_kwargs() == {"verify": True}
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("Authorization", "")
            return httpx.Response(200, json={})

        response = await _get_with(strategy.auth, handler)
        assert response.status_code == 200
        assert seen["authorization"] == "Bearer wdb-token"

    async def test_bearer_verify_ssl_false_passed_through(self):
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="bearer",
            greenwave_api_token=SecretStr("wdb-token"),  # pragma: allowlist secret
            greenwave_verify_ssl=False,
        )
        strategy = build_greenwave_auth(settings)
        assert strategy.client_kwargs() == {"verify": False}


class TestBasicMode:
    async def test_sends_basic_header(self):
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="basic",
            greenwave_basic_user="svc-rootcoz",
            greenwave_basic_password=SecretStr(
                "not-a-real-password"
            ),  # pragma: allowlist secret
        )
        strategy = build_greenwave_auth(settings)
        assert strategy.mode == "basic"
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("Authorization", "")
            return httpx.Response(200, json={})

        response = await _get_with(strategy.auth, handler)
        assert response.status_code == 200
        expected = base64.b64encode(b"svc-rootcoz:not-a-real-password").decode()
        assert seen["authorization"] == f"Basic {expected}"


class TestMtlsMode:
    def test_client_kwargs_builds_ssl_context_with_ca_and_client_cert(self, tmp_path):
        """Both the CA bundle and the client cert live in ONE ssl context.

        ``httpx`` 0.28.1 silently drops ``cert`` when ``verify`` is a CA
        bundle string, so a plain dict is not enough: the client certificate
        must be loaded into the context that is actually used.
        """
        ca_path, cert_path, key_path = write_mtls_credentials(tmp_path)
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="mtls",
            greenwave_client_cert=str(cert_path),
            greenwave_client_key=str(key_path),
            greenwave_ca_bundle=str(ca_path),
        )
        strategy = build_greenwave_auth(settings)
        assert strategy.mode == "mtls"
        assert strategy.auth is None

        kwargs = strategy.client_kwargs()
        assert set(kwargs) == {"verify"}
        ctx = kwargs["verify"]
        assert isinstance(ctx, ssl.SSLContext)
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert any(
            "rootcoz test CA" in str(entry.get("subject"))
            for entry in ctx.get_ca_certs()
        )

        # Constructing the real client must not warn about the old
        # cert=.../verify=<str> shape.
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            client = httpx.AsyncClient(**kwargs)
        asyncio.run(client.aclose())
        assert not [
            warning
            for warning in caught
            if issubclass(warning.category, DeprecationWarning)
        ]

    @pytest.mark.parametrize(
        ("verify_ssl", "expected_mode", "expected_check_hostname"),
        [
            (True, ssl.CERT_REQUIRED, True),
            (False, ssl.CERT_NONE, False),
        ],
    )
    def test_client_kwargs_without_ca_bundle_uses_verify_ssl(
        self, tmp_path, verify_ssl, expected_mode, expected_check_hostname
    ):
        _, cert_path, key_path = write_mtls_credentials(tmp_path)
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="mtls",
            greenwave_client_cert=str(cert_path),
            greenwave_client_key=str(key_path),
            greenwave_verify_ssl=verify_ssl,
        )
        strategy = build_greenwave_auth(settings)
        kwargs = strategy.client_kwargs()
        assert set(kwargs) == {"verify"}
        ctx = kwargs["verify"]
        assert isinstance(ctx, ssl.SSLContext)
        assert ctx.verify_mode == expected_mode
        assert ctx.check_hostname is expected_check_hostname

    @pytest.mark.parametrize(
        "missing_setting", ["greenwave_client_cert", "greenwave_client_key"]
    )
    def test_missing_client_file_raises_when_client_kwargs_is_built(
        self, tmp_path, missing_setting
    ):
        """A valid CA bundle does not excuse a missing client certificate.

        The cert/key are loaded when the client is configured, so this must
        fail even though httpx would otherwise have accepted the pair.
        """
        ca_path, cert_path, key_path = write_mtls_credentials(tmp_path)
        paths = {
            "greenwave_client_cert": str(cert_path),
            "greenwave_client_key": str(key_path),
            "greenwave_ca_bundle": str(ca_path),
        }
        paths[missing_setting] = str(tmp_path / "missing.pem")
        strategy = build_greenwave_auth(
            _settings(
                greenwave_url=WAIVERDB_URL,
                greenwave_auth_mode="mtls",
                **paths,
            )
        )
        with pytest.raises(OSError):
            strategy.client_kwargs()

    def test_client_kwargs_accepts_ca_bundle_directory_as_capath(self, tmp_path):
        """A CA bundle that is a directory is a trust store too (``capath``).

        ``GREENWAVE_CA_BUNDLE`` may point at a directory of hashed CA files;
        reading it as a file would fail, so the directory branch has to build
        the same verifying context as a single PEM file.
        """
        _, cert_path, key_path = write_mtls_credentials(tmp_path)
        ca_dir = tmp_path / "ca.d"
        ca_dir.mkdir()
        strategy = build_greenwave_auth(
            _settings(
                greenwave_url=WAIVERDB_URL,
                greenwave_auth_mode="mtls",
                greenwave_client_cert=str(cert_path),
                greenwave_client_key=str(key_path),
                greenwave_ca_bundle=str(ca_dir),
            )
        )

        kwargs = strategy.client_kwargs()
        assert set(kwargs) == {"verify"}
        ctx = kwargs["verify"]
        assert isinstance(ctx, ssl.SSLContext)
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True

    def test_client_kwargs_refuses_passphrase_encrypted_client_key(self, tmp_path):
        """An encrypted key must fail at once, never prompt OpenSSL on stdin."""
        _, cert_path, key_path = write_mtls_credentials(tmp_path)
        encrypted_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key_path.write_bytes(
            encrypted_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.BestAvailableEncryption(b"secret-pass"),
            )
        )
        strategy = build_greenwave_auth(
            _settings(
                greenwave_url=WAIVERDB_URL,
                greenwave_auth_mode="mtls",
                greenwave_client_cert=str(cert_path),
                greenwave_client_key=str(key_path),
            )
        )

        with pytest.raises(OSError) as exc_info:
            strategy.client_kwargs()
        assert str(exc_info.value) == "Encrypted mTLS client keys are not supported"


class TestNoneMode:
    async def test_sends_no_auth_header(self):
        settings = _settings(
            greenwave_url="http://127.0.0.1:8899",
            greenwave_auth_mode="none",
        )
        strategy = build_greenwave_auth(settings)
        assert strategy.mode == "none"
        assert strategy.auth is None
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("Authorization", "")
            return httpx.Response(200, json={})

        response = await _get_with(None, handler)
        assert response.status_code == 200
        assert seen["authorization"] == ""


def _oidc_settings() -> Settings:
    return _settings(
        greenwave_url=WAIVERDB_URL,
        greenwave_auth_mode="oidc",
        greenwave_oidc_token_url=TOKEN_URL,
        greenwave_oidc_client_id="rootcoz",
        greenwave_oidc_client_secret=SecretStr(
            "not-a-real-secret"
        ),  # pragma: allowlist secret
    )


def _patched_token_client(handler) -> Any:
    """Route the OIDC flow's internal token client through a MockTransport."""
    real_client = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(**kwargs)

    return patch("rootcoz.exporters.greenwave_auth.httpx.AsyncClient", factory)


class TestOidcMode:
    async def test_fetches_token_and_authenticates(self):
        strategy = build_greenwave_auth(_oidc_settings())
        assert strategy.mode == "oidc"
        token_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/token"):
                token_requests.append(request)
                return httpx.Response(
                    200,
                    json={"access_token": "oidc-token", "expires_in": 3600},
                )
            return httpx.Response(200, json={})

        with _patched_token_client(handler):
            response = await _get_with(strategy.auth, handler)
        assert response.status_code == 200
        assert len(token_requests) == 1
        body = token_requests[0].read().decode()
        assert "grant_type=client_credentials" in body
        assert "client_id=rootcoz" in body
        assert "client_secret=not-a-real-secret" in body
        assert token_requests[0].headers["Accept"] == "application/json"

        seen: dict[str, str] = {}

        def auth_handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("Authorization", "")
            return httpx.Response(200, json={})

        with _patched_token_client(auth_handler):
            response = await _get_with(strategy.auth, auth_handler)
        assert seen["authorization"] == "Bearer oidc-token"

    async def test_token_cached_until_near_expiry(self):
        strategy = build_greenwave_auth(_oidc_settings())
        token_fetches: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/token"):
                token_fetches.append(1)
                return httpx.Response(
                    200,
                    json={"access_token": "oidc-token", "expires_in": 3600},
                )
            return httpx.Response(200, json={})

        with _patched_token_client(handler):
            for _ in range(3):
                response = await _get_with(strategy.auth, handler)
                assert response.status_code == 200
        # One fetch, three authenticated requests — the cache held.
        assert len(token_fetches) == 1

    async def test_refresh_on_401_retries_once(self):
        strategy = build_greenwave_auth(_oidc_settings())
        token_fetches: list[int] = []
        results_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/token"):
                token_fetches.append(1)
                token = "oidc-token-new" if len(token_fetches) > 1 else "oidc-token"
                return httpx.Response(
                    200, json={"access_token": token, "expires_in": 3600}
                )
            results_calls.append(request.headers.get("Authorization", ""))
            if len(results_calls) == 1:
                return httpx.Response(401, json={})
            return httpx.Response(200, json={})

        with _patched_token_client(handler):
            response = await _get_with(strategy.auth, handler)
        assert response.status_code == 200
        assert len(token_fetches) == 2  # initial + forced refresh
        assert results_calls == [
            "Bearer oidc-token",
            "Bearer oidc-token-new",
        ]

    async def test_token_response_missing_access_token_is_clear_error(self):
        strategy = build_greenwave_auth(_oidc_settings())

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/token"):
                return httpx.Response(200, json={"nope": True})
            return httpx.Response(200, json={})

        with (
            _patched_token_client(handler),
            pytest.raises(GreenwaveAuthError, match="access_token"),
        ):
            await _get_with(strategy.auth, handler)

    async def test_token_endpoint_http_failure_is_clear_error(self):
        strategy = build_greenwave_auth(_oidc_settings())

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/token"):
                return httpx.Response(500, json={})
            return httpx.Response(200, json={})

        with (
            _patched_token_client(handler),
            pytest.raises(GreenwaveAuthError, match="HTTP 500"),
        ):
            await _get_with(strategy.auth, handler)

    async def test_token_with_a_control_character_never_reaches_a_header(self):
        """An access token a header cannot carry is refused before it is used."""
        strategy = build_greenwave_auth(_oidc_settings())
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/token"):
                return httpx.Response(
                    200,
                    json={"access_token": "leak-me\ntoken", "expires_in": 3600},
                )
            sent.append(request.headers.get("Authorization", ""))
            return httpx.Response(200, json={})

        with (
            _patched_token_client(handler),
            pytest.raises(GreenwaveAuthError) as excinfo,
        ):
            await _get_with(strategy.auth, handler)
        assert "unusable" in str(excinfo.value)
        # Neither the token nor a mangled attempt reached the wire or the text.
        assert "leak-me" not in str(excinfo.value)
        assert sent == []

    async def test_error_messages_never_contain_the_secret(self):
        strategy = build_greenwave_auth(_oidc_settings())

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/token"):
                return httpx.Response(401, json={})
            return httpx.Response(200, json={})

        with (
            _patched_token_client(handler),
            pytest.raises(GreenwaveAuthError) as excinfo,
        ):
            await _get_with(strategy.auth, handler)
        assert "not-a-real-secret" not in str(excinfo.value)


def _kerberos_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "greenwave_url": WAIVERDB_URL,
        "greenwave_auth_mode": "kerberos",
        "greenwave_keytab_path": "/secrets/rootcoz.keytab",
        "greenwave_keytab_principal": "rootcoz@EXAMPLE.COM",
    }
    base.update(overrides)
    return _settings(**base)


def _fresh_gssapi_record() -> dict[str, Any]:
    return {
        "oids": [],
        "names": [],
        "credentials": [],
        "ccache_names": [],
        "contexts": [],
        "steps": [],
    }


def _fake_gssapi_module(
    record: dict[str, Any],
    *,
    creds_error: Exception | None = None,
    context_error: Exception | None = None,
    step_error: Exception | None = None,
    on_credentials: Callable[[], None] | None = None,
    on_context: Callable[[], None] | None = None,
    on_step: Callable[[], None] | None = None,
) -> types.ModuleType:
    """Fake ``gssapi`` module recording SPNEGO OID, names, creds, and steps."""

    class NameType:
        kerberos_principal = object()

    class OID:
        def __init__(self, seq: str) -> None:
            self.seq = seq

        @classmethod
        def from_int_seq(cls, seq: str) -> Any:
            oid = cls(seq)
            record["oids"].append(oid)
            return oid

    class Name:
        def __init__(self, base: str, *, name_type: Any = None) -> None:
            self.base = base
            self.name_type = name_type
            record["names"].append(self)

    class Credentials:
        def __init__(
            self,
            *,
            name: Any = None,
            mechs: Any = None,
            usage: str | None = None,
            store: dict[str, str] | None = None,
        ) -> None:
            if store and "ccache" in store:
                record["ccache_names"].append(store["ccache"])
            if on_credentials is not None:
                on_credentials()
            if creds_error is not None:
                raise creds_error
            self.name = name
            self.mechs = mechs
            self.usage = usage
            self.store = store
            record["credentials"].append(self)

    class SecurityContext:
        def __init__(
            self,
            *,
            name: Any = None,
            creds: Any = None,
            mech: Any = None,
            usage: str | None = None,
        ) -> None:
            if on_context is not None:
                on_context()
            if context_error is not None:
                raise context_error
            self.name = name
            self.creds = creds
            self.mech = mech
            self.usage = usage
            self.__DEFER_STEP_ERRORS__ = True
            record["contexts"].append(self)

        def step(self, in_token: bytes | None) -> bytes:
            record["steps"].append(in_token)
            if on_step is not None:
                on_step()
            if step_error is not None:
                raise step_error
            return b"gssapi-token-" + (in_token or b"")

    module = types.ModuleType("gssapi")
    module.NameType = NameType  # type: ignore[attr-defined]
    module.OID = OID  # type: ignore[attr-defined]
    module.Name = Name  # type: ignore[attr-defined]
    module.Credentials = Credentials  # type: ignore[attr-defined]
    module.SecurityContext = SecurityContext  # type: ignore[attr-defined]
    return module


def _fake_krb5_module(
    record: dict[str, Any],
    *,
    error: Exception | None = None,
    destroy_error: Exception | None = None,
    on_destroy: Callable[[], None] | None = None,
) -> types.ModuleType:
    """Fake ``krb5`` module recording memory ccache resolution and destruction."""
    kctx = object()
    cc = object()
    record["kctx"] = kctx
    record["cc"] = cc
    record["calls"] = []

    def init_context() -> object:
        record["calls"].append(("init_context",))
        if error is not None:
            raise error
        return kctx

    def cc_resolve(ctx: object, name: bytes) -> object:
        record["calls"].append(("cc_resolve", ctx, name))
        return cc

    def cc_destroy(ctx: object, cache: object) -> None:
        record["calls"].append(("cc_destroy", ctx, cache))
        if on_destroy is not None:
            on_destroy()
        if destroy_error is not None:
            raise destroy_error

    module = types.ModuleType("krb5")
    module.init_context = init_context  # type: ignore[attr-defined]
    module.cc_resolve = cc_resolve  # type: ignore[attr-defined]
    module.cc_destroy = cc_destroy  # type: ignore[attr-defined]
    return module


class TestKerberosMode:
    async def test_negotiate_dance_and_spn(self):
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)
        server_token = base64.b64encode(b"server-challenge").decode()
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("Authorization", ""))
            if len(seen) == 1:
                return httpx.Response(
                    401, headers={"WWW-Authenticate": f"Negotiate {server_token}"}
                )
            return httpx.Response(200, json={})

        with patch.dict(sys.modules, {"spnego": fake, "gssapi": None}):
            strategy = build_greenwave_auth(_kerberos_settings())
            assert strategy.mode == "kerberos"
            # The keytab reaches GSSAPI through the explicit credential, never
            # through a process-global env var: a global KRB5_CLIENT_KTNAME
            # would outlive a mode switch and leak the path into other code.
            assert os.environ.get("KRB5_CLIENT_KTNAME") is None
            response = await _get_with(strategy.auth, handler)

        assert response.status_code == 200
        # First attempt unauthenticated, retry carries the fresh client token.
        expected = base64.b64encode(
            b"client-token-" + base64.b64decode(server_token)
        ).decode()
        assert seen == ["", f"Negotiate {expected}"]
        # Unset GREENWAVE_KRB5_REALM passes the bare host to spnego.client even
        # when the client principal carries @EXAMPLE.COM — MIT krb5 escapes a
        # second @ in GSS_C_NT_HOSTBASED_SERVICE into the hostname.
        assert len(record["client_kwargs"]) == 1
        spn_kwargs = record["client_kwargs"][0]
        assert spn_kwargs["protocol"] == "negotiate"
        assert spn_kwargs["service"] == "HTTP"
        assert spn_kwargs["hostname"] == "waiverdb.example.com"
        assert "@" not in spn_kwargs["hostname"]
        assert isinstance(spn_kwargs["username"], fake.KerberosKeytab)
        assert record["keytabs"] == [("/secrets/rootcoz.keytab", "rootcoz@EXAMPLE.COM")]

    @pytest.mark.parametrize(
        ("configured_service", "expected_service"),
        [("HTTPS", "HTTPS"), ("   ", "HTTP")],
    )
    async def test_custom_service_with_unset_realm_passes_bare_hostname(
        self, configured_service: str, expected_service: str
    ):
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)
        settings = _kerberos_settings(greenwave_krb5_service=configured_service)

        with patch.dict(sys.modules, {"spnego": fake, "gssapi": None}):
            strategy = build_greenwave_auth(settings)
            response = await _get_with(strategy.auth, _negotiate_handler())

        assert response.status_code == 200
        spn_kwargs = record["client_kwargs"][0]
        assert spn_kwargs["protocol"] == "negotiate"
        assert spn_kwargs["service"] == expected_service
        assert spn_kwargs["hostname"] == "waiverdb.example.com"
        assert "@" not in spn_kwargs["hostname"]
        assert isinstance(spn_kwargs["username"], fake.KerberosKeytab)
        assert record["keytabs"] == [("/secrets/rootcoz.keytab", "rootcoz@EXAMPLE.COM")]

    async def test_explicit_service_realm_overrides_the_principal_realm(self):
        """GREENWAVE_KRB5_REALM pins the SERVICE realm via gssapi kerberos_principal.

        ``pyspnego`` always constructs hostbased names (``service@host``) where
        MIT krb5 escapes ``@REALM`` into the hostname, so explicit realm pinning
        builds a SPNEGO ``gssapi.SecurityContext`` directly.
        """
        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(record)
        krb5_record: dict[str, Any] = {}
        fake_krb5 = _fake_krb5_module(krb5_record)
        server_token = base64.b64encode(b"server-challenge").decode()
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("Authorization", ""))
            if len(seen) == 1:
                return httpx.Response(
                    401, headers={"WWW-Authenticate": f"Negotiate {server_token}"}
                )
            return httpx.Response(200, json={})

        settings = _kerberos_settings(greenwave_krb5_realm="SERVICE.EXAMPLE.COM")
        with patch.dict(
            sys.modules, {"gssapi": fake, "spnego": None, "krb5": fake_krb5}
        ):
            strategy = build_greenwave_auth(settings)
            assert os.environ.get("KRB5_CLIENT_KTNAME") is None
            response = await _get_with(strategy.auth, handler)

        assert response.status_code == 200
        assert strategy.spnego_exchange_completed is True
        expected = base64.b64encode(b"gssapi-token-server-challenge").decode()
        assert seen == ["", f"Negotiate {expected}"]

        assert len(record["oids"]) == 1
        spnego_oid = record["oids"][0]
        assert spnego_oid.seq == "1.3.6.1.5.5.2"

        assert len(record["names"]) == 2
        client_name, target_name = record["names"]
        assert client_name.base == "rootcoz@EXAMPLE.COM"
        assert client_name.name_type is fake.NameType.kerberos_principal
        assert target_name.base == "HTTP/waiverdb.example.com@SERVICE.EXAMPLE.COM"
        assert target_name.name_type is fake.NameType.kerberos_principal

        assert len(record["credentials"]) == 1
        creds = record["credentials"][0]
        assert creds.name is client_name
        assert creds.mechs == [spnego_oid]
        assert creds.usage == "initiate"
        assert set(creds.store) == {"client_keytab", "ccache"}
        assert creds.store["client_keytab"] == "/secrets/rootcoz.keytab"
        assert creds.store["ccache"].startswith("MEMORY:rootcoz-")

        assert len(record["contexts"]) == 1
        ctx = record["contexts"][0]
        assert ctx.name is target_name
        assert ctx.creds is creds
        assert ctx.mech is spnego_oid
        assert ctx.usage == "initiate"
        assert ctx.__DEFER_STEP_ERRORS__ is False
        assert record["steps"] == [b"server-challenge"]

        assert krb5_record["calls"] == [
            ("init_context",),
            (
                "cc_resolve",
                krb5_record["kctx"],
                creds.store["ccache"].encode("utf-8"),
            ),
            ("cc_destroy", krb5_record["kctx"], krb5_record["cc"]),
        ]

    async def test_explicit_service_realm_honors_custom_service(self):
        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(record)
        settings = _kerberos_settings(
            greenwave_krb5_realm="SERVICE.EXAMPLE.COM",
            greenwave_krb5_service="waiverdb",
        )
        with patch.dict(sys.modules, {"gssapi": fake, "spnego": None}):
            strategy = build_greenwave_auth(settings)
            response = await _get_with(strategy.auth, _negotiate_handler())

        assert response.status_code == 200
        _, target_name = record["names"]
        assert target_name.base == "waiverdb/waiverdb.example.com@SERVICE.EXAMPLE.COM"
        assert target_name.name_type is fake.NameType.kerberos_principal

    async def test_explicit_service_realm_continuation_exchange_completes(self):
        """Multi-step Negotiate continuation steps the same gssapi context."""
        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(record)
        first = base64.b64encode(b"challenge-one").decode()
        second = base64.b64encode(b"challenge-two").decode()
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("Authorization", ""))
            if len(seen) == 1:
                return httpx.Response(
                    401, headers={"WWW-Authenticate": f"Negotiate {first}"}
                )
            if len(seen) == 2:
                return httpx.Response(
                    401, headers={"WWW-Authenticate": f"Negotiate {second}"}
                )
            return httpx.Response(200, json={})

        settings = _kerberos_settings(greenwave_krb5_realm="SERVICE.EXAMPLE.COM")
        with patch.dict(sys.modules, {"gssapi": fake, "spnego": None}):
            strategy = build_greenwave_auth(settings)
            response = await _get_with(strategy.auth, handler)

        assert response.status_code == 200
        assert strategy.spnego_exchange_completed is True
        assert len(record["contexts"]) == 1
        assert record["steps"] == [b"challenge-one", b"challenge-two"]
        expected = base64.b64encode(b"gssapi-token-challenge-two").decode()
        assert seen[-1] == f"Negotiate {expected}"

    @pytest.mark.parametrize("fail_at", ["credentials", "step"])
    async def test_explicit_service_realm_gssapi_error_scrubs_paths(self, fail_at: str):
        """GSSAPI errors on the pinned-realm path scrub keytab and cert paths."""
        keytab = "/secrets/rootcoz.keytab"
        cert = "/certs/client.pem"
        err = RuntimeError(f"cannot open keytab {keytab} (cert {cert})")
        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(
            record,
            creds_error=err if fail_at == "credentials" else None,
            step_error=err if fail_at == "step" else None,
        )
        settings = _kerberos_settings(
            greenwave_keytab_path=keytab,
            greenwave_client_cert=cert,
            greenwave_krb5_realm="SERVICE.EXAMPLE.COM",
        )
        with (
            patch.dict(sys.modules, {"gssapi": fake, "spnego": None}),
            pytest.raises(GreenwaveAuthError) as excinfo,
        ):
            strategy = build_greenwave_auth(settings)
            await _get_with(strategy.auth, _negotiate_handler())

        message = str(excinfo.value)
        assert "cannot open keytab" in message
        assert "<keytab>" in message
        assert "<client-cert>" in message
        assert keytab not in message
        assert cert not in message

    @pytest.mark.parametrize("fail_at", ["credentials", "context", "step"])
    async def test_explicit_service_realm_destroys_memory_ccache_on_errors(
        self, fail_at: str
    ):
        """Per-request MEMORY ccache is destroyed on Credentials/Context/step errors."""
        err = RuntimeError(f"boom at {fail_at}")
        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(
            record,
            creds_error=err if fail_at == "credentials" else None,
            context_error=err if fail_at == "context" else None,
            step_error=err if fail_at == "step" else None,
        )
        krb5_record: dict[str, Any] = {}
        fake_krb5 = _fake_krb5_module(krb5_record)
        settings = _kerberos_settings(greenwave_krb5_realm="SERVICE.EXAMPLE.COM")
        with (
            patch.dict(
                sys.modules, {"gssapi": fake, "spnego": None, "krb5": fake_krb5}
            ),
            pytest.raises(GreenwaveAuthError, match=f"boom at {fail_at}"),
        ):
            strategy = build_greenwave_auth(settings)
            await _get_with(strategy.auth, _negotiate_handler())

        assert len(record["ccache_names"]) == 1
        ccache_name = record["ccache_names"][0]
        assert ccache_name.startswith("MEMORY:rootcoz-")
        assert krb5_record["calls"] == [
            ("init_context",),
            ("cc_resolve", krb5_record["kctx"], ccache_name.encode("utf-8")),
            ("cc_destroy", krb5_record["kctx"], krb5_record["cc"]),
        ]

    @pytest.mark.parametrize("krb5_mode", ["missing", "raises"])
    @pytest.mark.parametrize("auth_fails", [False, True])
    async def test_ccache_cleanup_failure_never_masks_auth_outcome(
        self, krb5_mode: str, auth_fails: bool
    ):
        """Missing or failing krb5 cleanup never overrides auth success or errors."""
        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(
            record,
            step_error=RuntimeError("step failed") if auth_fails else None,
        )
        krb5_mod = (
            None
            if krb5_mode == "missing"
            else _fake_krb5_module({}, error=RuntimeError("krb5 cleanup boom"))
        )
        settings = _kerberos_settings(greenwave_krb5_realm="SERVICE.EXAMPLE.COM")
        with patch.dict(
            sys.modules, {"gssapi": fake, "spnego": None, "krb5": krb5_mod}
        ):
            strategy = build_greenwave_auth(settings)
            if auth_fails:
                with pytest.raises(GreenwaveAuthError) as excinfo:
                    await _get_with(strategy.auth, _negotiate_handler())
                assert "step failed" in str(excinfo.value)
                assert "krb5 cleanup boom" not in str(excinfo.value)
            else:
                response = await _get_with(strategy.auth, _negotiate_handler())
                assert response.status_code == 200
                assert strategy.spnego_exchange_completed is True

    async def test_ccache_destroy_failure_scrubs_paths_in_debug_log(
        self, caplog: pytest.LogCaptureFixture
    ):
        """Debug log on krb5.cc_destroy failure scrubs keytab and cert paths."""
        keytab = "/secrets/rootcoz.keytab"
        cert = "/certs/client.pem"
        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(record)
        krb5_record: dict[str, Any] = {}
        fake_krb5 = _fake_krb5_module(
            krb5_record,
            destroy_error=RuntimeError(f"{keytab} ({cert}) boom"),
        )
        settings = _kerberos_settings(
            greenwave_keytab_path=keytab,
            greenwave_client_cert=cert,
            greenwave_krb5_realm="SERVICE.EXAMPLE.COM",
        )
        with (
            capture_main_logs(
                caplog, logging.DEBUG, "rootcoz.exporters.greenwave_auth"
            ),
            patch.dict(
                sys.modules, {"gssapi": fake, "spnego": None, "krb5": fake_krb5}
            ),
        ):
            strategy = build_greenwave_auth(settings)
            response = await _get_with(strategy.auth, _negotiate_handler())

        assert response.status_code == 200
        assert krb5_record["calls"][-1][0] == "cc_destroy"
        assert "<keytab>" in caplog.text
        assert "<client-cert>" in caplog.text
        assert keytab not in caplog.text
        assert cert not in caplog.text

    @pytest.mark.parametrize("cancel_at", ["credentials", "context"])
    async def test_mid_setup_cancellation_destroys_ccache_after_worker_finishes(
        self, cancel_at: str
    ):
        """Cancelling async_auth_flow mid-setup destroys the orphan MEMORY ccache."""
        entered = threading.Event()
        release = threading.Event()
        destroyed = threading.Event()

        def block() -> None:
            entered.set()
            assert release.wait(timeout=5)

        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(
            record,
            on_credentials=block if cancel_at == "credentials" else None,
            on_context=block if cancel_at == "context" else None,
        )
        krb5_record: dict[str, Any] = {}
        fake_krb5 = _fake_krb5_module(krb5_record, on_destroy=destroyed.set)
        settings = _kerberos_settings(greenwave_krb5_realm="SERVICE.EXAMPLE.COM")
        with patch.dict(
            sys.modules, {"gssapi": fake, "spnego": None, "krb5": fake_krb5}
        ):
            strategy = build_greenwave_auth(settings)
            task = asyncio.create_task(_get_with(strategy.auth, _negotiate_handler()))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert krb5_record["calls"] == []
                release.set()
                assert await asyncio.to_thread(destroyed.wait, 5)
            finally:
                release.set()

        assert len(record["ccache_names"]) == 1
        ccache_name = record["ccache_names"][0]
        assert ccache_name.startswith("MEMORY:rootcoz-")
        assert krb5_record["calls"] == [
            ("init_context",),
            ("cc_resolve", krb5_record["kctx"], ccache_name.encode("utf-8")),
            ("cc_destroy", krb5_record["kctx"], krb5_record["cc"]),
        ]

    async def test_mid_step_cancellation_waits_for_step_before_destroying_ccache(self):
        """Cancelling mid-step defers krb5.cc_destroy until context.step finishes."""
        entered = threading.Event()
        release = threading.Event()
        destroyed = threading.Event()

        def block_step() -> None:
            entered.set()
            assert release.wait(timeout=5)

        record = _fresh_gssapi_record()
        fake = _fake_gssapi_module(record, on_step=block_step)
        krb5_record: dict[str, Any] = {}
        fake_krb5 = _fake_krb5_module(krb5_record, on_destroy=destroyed.set)
        settings = _kerberos_settings(greenwave_krb5_realm="SERVICE.EXAMPLE.COM")
        with patch.dict(
            sys.modules, {"gssapi": fake, "spnego": None, "krb5": fake_krb5}
        ):
            strategy = build_greenwave_auth(settings)
            task = asyncio.create_task(_get_with(strategy.auth, _negotiate_handler()))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                # Let any erroneously immediate cleanup callback run before asserting.
                await asyncio.sleep(0)
                assert krb5_record["calls"] == []
                assert not destroyed.is_set()
                release.set()
                assert await asyncio.to_thread(destroyed.wait, 5)
            finally:
                release.set()

        assert len(record["ccache_names"]) == 1
        ccache_name = record["ccache_names"][0]
        assert ccache_name.startswith("MEMORY:rootcoz-")
        assert krb5_record["calls"] == [
            ("init_context",),
            ("cc_resolve", krb5_record["kctx"], ccache_name.encode("utf-8")),
            ("cc_destroy", krb5_record["kctx"], krb5_record["cc"]),
        ]

    async def test_mid_step_cancellation_on_pyspnego_swallows_step_error(self):
        """Cancelling mid-step on the default pyspnego path never leaks unretrieved errors."""
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        class _BlockingFailingContext:
            def step(self, in_token: bytes | None) -> bytes:
                entered.set()
                try:
                    assert release.wait(timeout=5)
                    raise RuntimeError("/secrets/rootcoz.keytab KDC failure")
                finally:
                    finished.set()

        fake = fake_spnego_module(fresh_spnego_record())
        fake.client = lambda **kwargs: _BlockingFailingContext()  # type: ignore[attr-defined]
        loop = asyncio.get_running_loop()
        loop_exceptions: list[dict[str, Any]] = []
        previous_handler = loop.get_exception_handler()
        baseline_tasks = set(asyncio.all_tasks(loop))
        loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))
        try:
            with patch.dict(sys.modules, {"spnego": fake, "gssapi": None}):
                strategy = build_greenwave_auth(_kerberos_settings())
                task = asyncio.create_task(
                    _get_with(strategy.auth, _negotiate_handler())
                )
                assert await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                release.set()
                assert await asyncio.to_thread(finished.wait, 5)
                for _ in range(50):
                    if asyncio.all_tasks(loop).issubset(baseline_tasks):
                        break
                    await asyncio.sleep(0.01)
                assert asyncio.all_tasks(loop).issubset(baseline_tasks)
                for _ in range(3):
                    await asyncio.sleep(0)
                    gc.collect()
        finally:
            release.set()
            loop.set_exception_handler(previous_handler)

        assert loop_exceptions == []

    @pytest.mark.parametrize(
        ("overrides", "expected_field"),
        [
            ({"greenwave_krb5_realm": "A@B"}, "GREENWAVE_KRB5_REALM"),
            ({"greenwave_krb5_realm": "A/B"}, "GREENWAVE_KRB5_REALM"),
            ({"greenwave_krb5_service": "HTTP@evil"}, "GREENWAVE_KRB5_SERVICE"),
            ({"greenwave_url": "https://host\\/api"}, "greenwave_url hostname"),
        ],
    )
    def test_greenwave_enabled_parity_with_krb5_component_error(
        self,
        overrides: dict[str, Any],
        expected_field: str,
        caplog: pytest.LogCaptureFixture,
    ):
        """Invalid Kerberos SPN components disable greenwave_enabled and warn when enabled."""
        settings = _kerberos_settings(**overrides)
        err = greenwave_krb5_component_error(settings, "kerberos")
        assert err is not None
        assert expected_field in err
        assert settings.greenwave_enabled is False

        explicit_settings = _kerberos_settings(enable_greenwave=True, **overrides)
        with capture_main_logs(caplog, logging.WARNING, "rootcoz.config"):
            assert explicit_settings.greenwave_enabled is False
        assert any(
            "enable_greenwave is True" in rec.message and expected_field in rec.message
            for rec in caplog.records
        )

    @pytest.mark.parametrize(
        "overrides",
        [
            {},
            {
                "greenwave_krb5_realm": "SERVICE.EXAMPLE.COM",
                "greenwave_krb5_service": "waiverdb",
                "enable_greenwave": True,
            },
        ],
    )
    def test_greenwave_enabled_true_for_valid_krb5_components(
        self, overrides: dict[str, Any]
    ):
        """Valid Kerberos SPN components pass greenwave_krb5_component_error and enable exporter."""
        settings = _kerberos_settings(**{"enable_greenwave": True, **overrides})
        assert greenwave_krb5_component_error(settings, "kerberos") is None
        assert settings.greenwave_enabled is True

    async def test_whitespace_only_realm_normalizes_to_none_and_uses_spnego(self):
        """Whitespace-only GREENWAVE_KRB5_REALM falls back to bare-host spnego."""
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)
        settings = _kerberos_settings(greenwave_krb5_realm="   \t  ")
        assert settings.greenwave_krb5_realm is None

        with patch.dict(sys.modules, {"spnego": fake, "gssapi": None}):
            strategy = build_greenwave_auth(settings)
            response = await _get_with(strategy.auth, _negotiate_handler())

        assert response.status_code == 200
        assert len(record["client_kwargs"]) == 1
        assert record["client_kwargs"][0]["hostname"] == "waiverdb.example.com"
        assert record["client_kwargs"][0]["service"] == "HTTP"

    @pytest.mark.parametrize(
        "bad_realm",
        ["A@B", "A/B", "REALM\\X", "A B", "REALM\x00", "REALM\u200b"],
    )
    def test_invalid_krb5_realm_rejected(self, bad_realm: str):
        settings = _kerberos_settings(greenwave_krb5_realm=bad_realm)
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_KRB5_REALM"):
            build_greenwave_auth(settings)

    @pytest.mark.parametrize(
        "bad_service",
        [
            "HTTP/evil@REALM",
            "HTTP@evil",
            "HTTP\\X",
            "HT TP",
            "HTTP\x00",
            "HTTP\u200b",
        ],
    )
    def test_invalid_krb5_service_rejected(self, bad_service: str):
        settings = _kerberos_settings(greenwave_krb5_service=bad_service)
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_KRB5_SERVICE"):
            build_greenwave_auth(settings)

    async def test_missing_gssapi_with_explicit_realm_is_a_configuration_error(self):
        settings = _kerberos_settings(greenwave_krb5_realm="SERVICE.EXAMPLE.COM")
        with (
            patch.dict(sys.modules, {"gssapi": None}),
            pytest.raises(ExporterPrerequisiteError) as excinfo,
        ):
            build_greenwave_auth(settings)
        message = str(excinfo.value)
        assert "gssapi" in message
        assert "rootcoz[kerberos]" in message

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "https://",
            "https:///api/v1.0/waivers/",
            "/api/v1.0/waivers/",
            "https://[invalid-ipv6",
            "https://host\n/api",
            "https://host\t/api",
            "https://host\x00/api",
            "https://host\u200b/api",
            "https://bad host/api",
            "https://host\\/api",
        ],
    )
    def test_kerberos_hostname_rejects_missing_or_invalid_host(self, bad_url: str):
        with pytest.raises(
            ExporterPrerequisiteError, match="valid GREENWAVE_URL hostname"
        ):
            _kerberos_hostname(bad_url)

    @pytest.mark.parametrize(
        "bad_host",
        ["host@evil", "host/evil", "host\\evil", "host\x00evil"],
    )
    def test_kerberos_hostname_rejects_spn_delimiters_in_parsed_host(
        self, bad_host: str
    ):
        with (
            patch(
                "rootcoz.config.urlsplit",
                return_value=types.SimpleNamespace(hostname=bad_host),
            ),
            pytest.raises(
                ExporterPrerequisiteError, match="valid GREENWAVE_URL hostname"
            ),
        ):
            _kerberos_hostname("https://waiverdb.example.com/api")

    def test_kerberos_hostname_extracts_bare_host(self):
        assert (
            _kerberos_hostname("https://WaiverDB.Example.COM:8443/api/v1.0/")
            == "waiverdb.example.com"
        )

    async def test_no_realm_leaves_the_spn_to_krb5_conf(self):
        """Without any realm the bare host is used (krb5.conf decides).

        Appending a realm that krb5 must then canonicalize is the one case
        where dns_canonicalize_hostname can fight the SPN, so an unset realm
        must not invent one.
        """
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="kerberos",
            greenwave_keytab_path="/secrets/rootcoz.keytab",
            greenwave_keytab_principal="rootcoz",
        )
        with patch.dict(sys.modules, {"spnego": fake}):
            strategy = build_greenwave_auth(settings)
            await _get_with(strategy.auth, _negotiate_handler())

        assert record["client_kwargs"][0]["hostname"] == "waiverdb.example.com"

    async def test_multi_scheme_challenge_is_understood(self):
        """`Negotiate, Basic realm="x"` must not be read as "no Negotiate"."""
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)
        server_token = base64.b64encode(b"server-challenge").decode()
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("Authorization", ""))
            if len(seen) == 1:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f'Negotiate {server_token}, Basic realm="fallback"'
                        )
                    },
                )
            return httpx.Response(200, json={})

        with patch.dict(sys.modules, {"spnego": fake}):
            strategy = build_greenwave_auth(_kerberos_settings())
            response = await _get_with(strategy.auth, handler)

        assert response.status_code == 200
        assert seen[1].startswith("Negotiate ")

    async def test_fresh_context_per_request(self):
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)
        server_token = base64.b64encode(b"server-challenge").decode()

        def handler(request: httpx.Request) -> httpx.Response:
            if not request.headers.get("Authorization"):
                return httpx.Response(
                    401, headers={"WWW-Authenticate": f"Negotiate {server_token}"}
                )
            return httpx.Response(200, json={})

        with patch.dict(sys.modules, {"spnego": fake}):
            strategy = build_greenwave_auth(_kerberos_settings())
            for _ in range(3):
                response = await _get_with(strategy.auth, handler)
                assert response.status_code == 200
        # One NEW security context per request — never reused.
        assert len(record["contexts"]) == 3

    async def test_retried_401_is_a_clear_error(self):
        """A server that keeps challenging past the bound fails clearly.

        A 401 answering a Negotiate token with ANOTHER Negotiate challenge
        is a continuation exchange, so the client keeps stepping the
        context — but a server that never stops challenging is broken, and
        the loop is bounded so it cannot spin forever.
        """
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)
        server_token = base64.b64encode(b"server-challenge").decode()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401, headers={"WWW-Authenticate": f"Negotiate {server_token}"}
            )

        with (
            patch.dict(sys.modules, {"spnego": fake}),
            pytest.raises(GreenwaveAuthError, match="exchanges"),
        ):
            strategy = build_greenwave_auth(_kerberos_settings())
            await _get_with(strategy.auth, handler)
        # The bound is 5 exchanges, not an unbounded loop.
        assert len(record["steps"]) == 5

    async def test_continuation_exchange_completes(self):
        """A continuation Negotiate challenge finishes the same context.

        Some servers split the SPNEGO exchange across multiple 401 rounds;
        the client must feed each continuation token back into the SAME
        security context (a context is a multi-step exchange) instead of
        treating the second challenge as a rejection.
        """
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)
        first = base64.b64encode(b"challenge-one").decode()
        second = base64.b64encode(b"challenge-two").decode()
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("Authorization", ""))
            if len(seen) == 1:
                return httpx.Response(
                    401, headers={"WWW-Authenticate": f"Negotiate {first}"}
                )
            if len(seen) == 2:
                return httpx.Response(
                    401, headers={"WWW-Authenticate": f"Negotiate {second}"}
                )
            return httpx.Response(200, json={})

        with patch.dict(sys.modules, {"spnego": fake}):
            strategy = build_greenwave_auth(_kerberos_settings())
            response = await _get_with(strategy.auth, handler)

        assert response.status_code == 200
        # Both server tokens went through ONE context, in order.
        assert record["steps"] == [b"challenge-one", b"challenge-two"]
        assert len(record["contexts"]) == 1
        # The final request carries the token produced by the last step.
        expected = base64.b64encode(b"client-token-" + b"challenge-two").decode()
        assert seen[-1] == f"Negotiate {expected}"

    async def test_gssapi_error_scrubs_configured_file_paths(self):
        """A GSSAPI error names the keytab FILE — the path must not leak.

        ``GREENWAVE_KEYTAB_PATH`` is a credential location; the sanitized
        error keeps the useful GSSAPI text but replaces every configured
        Greenwave file path with a stable placeholder.
        """
        keytab = "/secrets/rootcoz.keytab"
        cert = "/certs/client.pem"
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="kerberos",
            greenwave_keytab_path=keytab,
            greenwave_keytab_principal="rootcoz@EXAMPLE.COM",
            greenwave_client_cert=cert,
        )
        fake = failing_spnego_module(
            ValueError(f"cannot open keytab {keytab} (cert {cert})")
        )
        with (
            patch.dict(sys.modules, {"spnego": fake}),
            pytest.raises(GreenwaveAuthError) as excinfo,
        ):
            strategy = build_greenwave_auth(settings)
            await _get_with(strategy.auth, _negotiate_handler())
        message = str(excinfo.value)
        assert "cannot open keytab" in message  # useful GSSAPI text kept
        assert "<keytab>" in message
        assert "<client-cert>" in message
        assert keytab not in message
        assert cert not in message

    async def test_spnego_exchange_completed_flag(self):
        """The strategy records whether a Negotiate exchange completed.

        The connection-test message reports "authenticated via kerberos"
        only when the keytab was actually exercised.
        """
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)

        def plain_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        with patch.dict(sys.modules, {"spnego": fake}):
            strategy = build_greenwave_auth(_kerberos_settings())
            # No 401 challenge: the keytab was never exercised.
            await _get_with(strategy.auth, plain_handler)
            assert strategy.spnego_exchange_completed is False
            # A completed challenge flips the flag.
            response = await _get_with(strategy.auth, _negotiate_handler())
        assert response.status_code == 200
        assert strategy.spnego_exchange_completed is True

    async def test_non_negotiate_challenge_is_a_clear_error(self):
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, headers={"WWW-Authenticate": "Basic realm=x"})

        with (
            patch.dict(sys.modules, {"spnego": fake}),
            pytest.raises(GreenwaveAuthError, match="Negotiate"),
        ):
            strategy = build_greenwave_auth(_kerberos_settings())
            await _get_with(strategy.auth, handler)

    async def test_malformed_negotiate_challenge_is_an_auth_error(self):
        """A challenge this client cannot decode fails as auth, not as a crash.

        The decode used to sit outside the block that converts failures into
        GreenwaveAuthError, so the connection test reported an unexpected
        exception with no auth-specific diagnostic.
        """
        record = fresh_spnego_record()
        fake = fake_spnego_module(record)

        def handler(request: httpx.Request) -> httpx.Response:
            # 5 base64 characters cannot be decoded: the padding is impossible.
            return httpx.Response(401, headers={"WWW-Authenticate": "Negotiate abcde"})

        with (
            patch.dict(sys.modules, {"spnego": fake}),
            pytest.raises(GreenwaveAuthError, match="malformed Negotiate challenge"),
        ):
            strategy = build_greenwave_auth(_kerberos_settings())
            await _get_with(strategy.auth, handler)

    async def test_missing_pyspnego_is_a_configuration_error(self):
        # sys.modules["spnego"] = None makes `import spnego` raise ImportError.
        with (
            patch.dict(sys.modules, {"spnego": None}),
            pytest.raises(ExporterPrerequisiteError, match="pyspnego"),
        ):
            build_greenwave_auth(_kerberos_settings())


class TestBuildErrors:
    @pytest.mark.parametrize(
        ("value", "sendable"),
        [
            ("", False),
            ("abc123", True),
            # A JWT: dots, dashes, underscores and base64 padding.
            ("eyJhbGciOi.eyJzdWIi-a_b==", True),
            # Space, DEL, control char and non-ASCII are all unusable.
            ("two words", False),
            ("del\x7fchar", False),
            ("line\nbreak", False),
            ("tök", False),
        ],
    )
    def test_sendable_bearer_value_boundaries(self, value: str, sendable: bool):
        """Pin the header-value rule at its edges, not only at one input.

        A future loosening of the range must fail a test: the accepted side
        covers the two shapes real IdPs emit (opaque and JWT), the rejected
        side covers what a header cannot carry and what would be mangled.
        """
        assert is_sendable_bearer_value(value) is sendable

    def test_unset_mode_rejected(self):
        with pytest.raises(ExporterPrerequisiteError, match="No Greenwave auth method"):
            build_greenwave_auth(_settings(greenwave_url=WAIVERDB_URL))

    @pytest.mark.parametrize(
        ("mode", "missing"),
        [
            ("bearer", ["greenwave_api_token"]),
            (
                "oidc",
                [
                    "greenwave_oidc_token_url",
                    "greenwave_oidc_client_id",
                    "greenwave_oidc_client_secret",
                ],
            ),
            (
                "kerberos",
                ["greenwave_keytab_path", "greenwave_keytab_principal"],
            ),
            ("mtls", ["greenwave_client_cert", "greenwave_client_key"]),
            ("basic", ["greenwave_basic_user", "greenwave_basic_password"]),
            (
                "sso",
                [
                    "sso_redhat_issuer",
                    "sso_redhat_client_id",
                    "sso_redhat_client_secret",
                ],
            ),
        ],
    )
    def test_missing_mode_fields_rejected(self, mode: str, missing: list[str]):
        settings = _settings(greenwave_url=WAIVERDB_URL, greenwave_auth_mode=mode)
        with pytest.raises(ExporterPrerequisiteError) as excinfo:
            build_greenwave_auth(settings)
        for name in missing:
            assert name in str(excinfo.value)

    @pytest.mark.parametrize(
        ("token", "setting"),
        [
            # A control character inside the value: `Settings` strips the
            # surrounding blanks, not an embedded one, so this is the shape
            # that would reach HTTPX and be quoted back in an exception.
            ("tok\nen-value", "GREENWAVE_API_TOKEN"),
            # Whitespace cannot appear in a bearer credential at all.
            ("two words", "GREENWAVE_API_TOKEN"),
        ],
    )
    def test_bearer_token_that_cannot_be_a_header_is_refused(
        self, token: str, setting: str
    ):
        """The configured bearer token is held to the header rule too.

        The OIDC fetch validates a remote token; an admin-supplied one goes
        into the same kind of header, so it gets the same rule.
        """
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="bearer",
            greenwave_api_token=SecretStr(token),
        )
        with pytest.raises(ExporterPrerequisiteError) as excinfo:
            build_greenwave_auth(settings)
        assert setting in str(excinfo.value)
        assert token not in str(excinfo.value)


class TestReadinessMatchesConstruction:
    """``greenwave_enabled`` must agree with what construction accepts.

    The scheme rule is consulted there for exactly this reason: advertising an
    exporter as available while every push is guaranteed to refuse is a lie to
    the UI. The bearer-token shape rule joins it, so a token the HTTP/1.1
    transport cannot carry disables the exporter instead of letting it be
    advertised and then rejected on every push.
    """

    def test_malformed_bearer_token_disables_the_exporter(self):
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="bearer",
            greenwave_api_token=SecretStr("tok\nen"),
        )
        assert settings.greenwave_enabled is False
        assert "GREENWAVE_API_TOKEN" in (
            greenwave_token_shape_error(settings, "bearer") or ""
        )
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_API_TOKEN"):
            build_greenwave_auth(settings)

    def test_valid_bearer_token_keeps_the_exporter_enabled(self):
        settings = _bearer_settings()
        assert settings.greenwave_enabled is True
        assert build_greenwave_auth(settings).mode == "bearer"


class TestHttpSchemeRefusedAtBuild:
    """The credentials-over-plain-http rule lives here, not in Settings.

    Settings construction must not raise on a URL-scheme/auth-mode
    mismatch: the URL may come from the environment while the mode lives
    only in the database, and an unvalidatable merged config makes
    ``get_settings()`` fall back to env-only — silently dropping every DB
    override. So the scheme rule is enforced where a credential would
    actually be sent: the auth build (and the settings write path).
    """

    @pytest.mark.parametrize(
        "url",
        [
            "http://waiverdb.example.com",
            "http://127.0.0.1:8899",
            "http://localhost:8080",
        ],
    )
    def test_http_url_with_credential_mode_refused(self, url: str):
        """Bearer mode over plain HTTP never sends the token — even loopback."""
        settings = _settings(
            greenwave_url=url,
            greenwave_auth_mode="bearer",
            greenwave_api_token=SecretStr("wdb-token"),  # pragma: allowlist secret
        )
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
            build_greenwave_auth(settings)

    @pytest.mark.parametrize(
        "url",
        ["http://127.0.0.1:8899", "http://localhost:8080"],
    )
    def test_loopback_http_url_allowed_in_none_mode(self, url: str):
        """Credential-less none mode accepts loopback plain-HTTP targets."""
        settings = _settings(
            greenwave_url=url,
            greenwave_auth_mode="none",
        )
        assert build_greenwave_auth(settings).mode == "none"

    def test_remote_http_url_refused_in_none_mode(self):
        """Remote plain-HTTP targets are refused even in none mode."""
        settings = _settings(
            greenwave_url="http://waiverdb.example.com",
            greenwave_auth_mode="none",
        )
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
            build_greenwave_auth(settings)

    def test_http_oidc_token_url_refused(self):
        """The client secret is POSTed to the token endpoint — HTTPS only."""
        settings = _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="oidc",
            greenwave_oidc_token_url="http://sso.example.com/token",
            greenwave_oidc_client_id="rootcoz",
            greenwave_oidc_client_secret=SecretStr("sec"),  # pragma: allowlist secret
        )
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_OIDC_TOKEN_URL"):
            build_greenwave_auth(settings)


class TestScrubGreenwavePaths:
    """A configured path must be replaced whole, never as a prefix."""

    def test_longest_path_wins_when_one_contains_another(self):
        """``cert.key`` must scrub to ``<client-key>``, not ``<client-cert>.key``.

        The client key path is the cert path plus a suffix, so a prefix-first
        replacement leaves a half-placeholder ``<client-cert>.key`` that leaks
        which file it is and defeats the stable-placeholder contract.
        """
        settings = _settings(
            greenwave_client_cert="/etc/gw/cert",
            greenwave_client_key="/etc/gw/cert.key",
        )
        assert (
            scrub_greenwave_paths(
                "failed to read /etc/gw/cert.key and /etc/gw/cert", settings
            )
            == "failed to read <client-key> and <client-cert>"
        )


# --- sso mode: the CALLER's browser Red Hat SSO session --------------------


_SSO_ISSUER = "https://sso.redhat.com/auth/realms/redhat-external"


def _sso_settings(**kwargs: Any) -> Settings:
    """Settings for sso mode: only the Red Hat SSO client is configured."""
    base: dict[str, Any] = {
        "greenwave_url": WAIVERDB_URL,
        "greenwave_auth_mode": "sso",
        "sso_redhat_issuer": _SSO_ISSUER,
        "sso_redhat_client_id": "rootcoz",
        "sso_redhat_client_secret": SecretStr("sec"),  # pragma: allowlist secret
    }
    base.update(kwargs)
    return _settings(**base)


def _rendered_auth_header(strategy: Any) -> str:
    request = httpx.Request("GET", f"{WAIVERDB_URL}/api/v1.0/waivers/")
    return next(strategy.auth.sync_auth_flow(request)).headers["Authorization"]


class TestSsoModeMissingFields:
    """sso mode needs the Red Hat SSO client, not a deployment Greenwave token."""

    def test_missing_fields_name_every_sso_requirement(self):
        settings = _settings(greenwave_auth_mode="sso", greenwave_url=WAIVERDB_URL)
        assert greenwave_method_missing_fields(settings) == [
            "sso_redhat_issuer",
            "sso_redhat_client_id",
            "sso_redhat_client_secret",
        ]

    def test_complete_client_has_no_missing_fields(self):
        assert greenwave_method_missing_fields(_sso_settings()) == []

    def test_url_is_still_required(self):
        settings = _sso_settings(greenwave_url=None)
        assert greenwave_method_missing_fields(settings) == ["greenwave_url"]


class TestSsoModeScheme:
    """WaiverDB stays HTTPS-only: the caller's token is a credential too."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://waiverdb.example.com",
            "http://127.0.0.1:8899",
            "http://localhost:8080",
        ],
    )
    def test_http_waiverdb_refused(self, url: str):
        settings = _sso_settings(greenwave_url=url)
        assert "GREENWAVE_URL" in (greenwave_scheme_error(settings, "sso") or "")

    def test_https_target_is_accepted(self):
        assert greenwave_scheme_error(_sso_settings(), "sso") is None


class TestBuildSsoMode:
    """Construction refuses an http target and a push without a caller token."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://waiverdb.example.com",
            "http://127.0.0.1:8899",
            "http://localhost:8080",
        ],
    )
    def test_http_waiverdb_refused_at_build(self, url: str):
        settings = _sso_settings(greenwave_url=url)
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_URL"):
            build_greenwave_auth(
                settings,
                user_sso_tokens=UserSSOGreenwaveTokens(access_token="tok"),
            )

    def test_missing_caller_tokens_refused(self):
        with pytest.raises(ExporterPrerequisiteError, match="caller Red Hat SSO"):
            build_greenwave_auth(_sso_settings())

    def test_access_token_becomes_the_bearer(self):
        strategy = build_greenwave_auth(
            _sso_settings(),
            user_sso_tokens=UserSSOGreenwaveTokens(access_token="waiver-token"),
        )
        assert strategy.mode == "sso"
        assert _rendered_auth_header(strategy) == "Bearer waiver-token"

    def test_unsendable_caller_token_refused(self):
        with pytest.raises(ExporterPrerequisiteError, match="Red Hat SSO access token"):
            build_greenwave_auth(
                _sso_settings(),
                user_sso_tokens=UserSSOGreenwaveTokens(access_token="bad token"),
            )

    def test_caller_token_is_not_in_the_repr(self):
        tokens = UserSSOGreenwaveTokens(access_token="waiver-secret")
        rendered = repr(tokens)
        assert "waiver-secret" not in rendered


# --- GREENWAVE_CA_BUNDLE applies in EVERY mode (myakove #1 / Qodo #46) ------

#: Every selectable Greenwave auth mode. A deployment pins a private CA for
#: the DEPLOYMENT, not for one mode, so the trust store must reach all seven.
_ALL_AUTH_MODES = ["bearer", "oidc", "kerberos", "mtls", "basic", "none", "sso"]


def _mode_settings(mode: str, tmp_path: Any, **kwargs: Any) -> Settings:
    """A COMPLETE settings object for *mode* with a real CA bundle configured."""
    ca_path, cert_path, key_path = write_mtls_credentials(tmp_path)
    base: dict[str, Any] = {
        "greenwave_url": WAIVERDB_URL,
        "greenwave_auth_mode": mode,
        "greenwave_ca_bundle": str(ca_path),
    }
    if mode == "bearer":
        base.update(
            greenwave_api_token=SecretStr("wdb-token"),  # pragma: allowlist secret
        )
    elif mode == "basic":
        base.update(
            greenwave_basic_user="svc-rootcoz",
            greenwave_basic_password=SecretStr(
                "not-a-real-password"
            ),  # pragma: allowlist secret
        )
    elif mode == "oidc":
        base.update(
            greenwave_oidc_token_url=TOKEN_URL,
            greenwave_oidc_client_id="rootcoz",
            greenwave_oidc_client_secret=SecretStr(
                "not-a-real-secret"
            ),  # pragma: allowlist secret
        )
    elif mode == "kerberos":
        base.update(
            greenwave_keytab_path="/secrets/rootcoz.keytab",
            greenwave_keytab_principal="rootcoz@EXAMPLE.COM",
        )
    elif mode == "mtls":
        base.update(
            greenwave_client_cert=str(cert_path),
            greenwave_client_key=str(key_path),
        )
    elif mode == "sso":
        base.update(
            sso_redhat_issuer=_SSO_ISSUER,
            sso_redhat_client_id="rootcoz",
            sso_redhat_client_secret=SecretStr("sec"),  # pragma: allowlist secret
        )
    base.update(kwargs)
    return _settings(**base)


def _sso_tokens() -> UserSSOGreenwaveTokens:
    return UserSSOGreenwaveTokens(access_token="waiver-token")


def _assert_custom_ca(context: Any) -> None:
    """The context verifies peers against the CONFIGURED private CA."""
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert any(
        "rootcoz test CA" in str(entry.get("subject"))
        for entry in context.get_ca_certs()
    )


class TestCaBundleInEveryMode:
    """A private CA is deployment trust config, not an mTLS-only setting.

    The CA bundle used to be reachable only in ``mtls`` mode, so a deployment
    that pinned a private CA could not make bearer/oidc/kerberos/basic/none/sso
    pushes trust WaiverDB at all — every run failed TLS verification with no
    way to configure the trust store.
    """

    @pytest.mark.parametrize("mode", _ALL_AUTH_MODES)
    def test_waiverdb_client_trusts_the_configured_ca(self, mode, tmp_path):
        settings = _mode_settings(mode, tmp_path)
        with patch.dict(
            sys.modules, {"spnego": fake_spnego_module(fresh_spnego_record())}
        ):
            strategy = build_greenwave_auth(
                settings, user_sso_tokens=_sso_tokens() if mode == "sso" else None
            )

        assert strategy.mode == mode
        kwargs = strategy.client_kwargs()
        assert set(kwargs) == {"verify"}
        _assert_custom_ca(kwargs["verify"])

    @pytest.mark.parametrize("mode", _ALL_AUTH_MODES)
    def test_a_missing_ca_bundle_fails_at_client_construction(self, mode, tmp_path):
        """An unreadable CA bundle is an OSError the caller scrubs — every mode."""
        settings = _mode_settings(
            mode, tmp_path, greenwave_ca_bundle=str(tmp_path / "missing-ca.pem")
        )
        with patch.dict(
            sys.modules, {"spnego": fake_spnego_module(fresh_spnego_record())}
        ):
            strategy = build_greenwave_auth(
                settings, user_sso_tokens=_sso_tokens() if mode == "sso" else None
            )

        with pytest.raises(OSError):
            strategy.client_kwargs()


class TestOidcTokenRequestCaBundle:
    """The token endpoint is the SAME deployment trust configuration.

    A private CA that signed the Greenwave endpoints signed the IdP's token
    endpoint too, so the client-credentials fetch must honour
    ``GREENWAVE_CA_BUNDLE`` instead of falling back to the public store.
    """

    def _settings(self, ca_bundle: str) -> Settings:
        return _settings(
            greenwave_url=WAIVERDB_URL,
            greenwave_auth_mode="oidc",
            greenwave_oidc_token_url=TOKEN_URL,
            greenwave_oidc_client_id="rootcoz",
            greenwave_oidc_client_secret=SecretStr(
                "not-a-real-secret"
            ),  # pragma: allowlist secret
            greenwave_ca_bundle=ca_bundle,
        )

    async def test_token_fetch_uses_the_configured_ca(self, tmp_path):
        ca_path, _, _ = write_mtls_credentials(tmp_path)
        strategy = build_greenwave_auth(self._settings(str(ca_path)))
        client_kwargs: list[dict[str, Any]] = []
        real_client = httpx.AsyncClient

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            client_kwargs.append(dict(kwargs))
            kwargs["transport"] = httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"access_token": "oidc-token", "expires_in": 3600}
                )
            )
            return real_client(**kwargs)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        with patch("rootcoz.exporters.greenwave_auth.httpx.AsyncClient", factory):
            response = await _get_with(strategy.auth, handler)

        assert response.status_code == 200
        token_clients = [kwargs for kwargs in client_kwargs if "verify" in kwargs]
        assert len(token_clients) == 1, client_kwargs
        _assert_custom_ca(token_clients[0]["verify"])

    async def test_a_missing_ca_bundle_is_scrubbed_to_a_placeholder(self, tmp_path):
        """The path is a credential location: name it ``<ca-bundle>``, nothing more."""
        missing = str(tmp_path / "missing-ca.pem")
        strategy = build_greenwave_auth(self._settings(missing))

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        with pytest.raises(GreenwaveAuthError) as excinfo:
            await _get_with(strategy.auth, handler)

        message = str(excinfo.value)
        assert "<ca-bundle>" in message
        assert missing not in message
        assert "missing-ca.pem" not in message
