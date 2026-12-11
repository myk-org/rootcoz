"""Greenwave/WaiverDB authentication strategies.

One entry point, :func:`build_greenwave_auth`, selected by the explicit
``greenwave_auth_mode`` Server Setting (mirroring the Jira auth-mode
model). Each mode produces a :class:`GreenwaveAuth` exposing:

* ``auth`` — an ``httpx.Auth`` for the header/flow-based modes
  (bearer, oidc, basic, kerberos, sso); ``None`` for mtls/none.
* ``client_kwargs()`` — transport-level kwargs (``verify`` only: a ``bool`` for
  header/flow modes, or an ``ssl.SSLContext`` when ``GREENWAVE_CA_BUNDLE`` is
  set (in every mode) carrying the trust store and, for ``mtls``, the client
  certificate chain; never ``cert=`` or httpx's deprecated ``verify=<path>``.
* ``mode`` — the selected mode label, for reporting and auditing.

``sso`` is the delegated mode: it authenticates with the REQUESTING user's
browser Red Hat SSO session token (resolved by
:func:`rootcoz.auth.sso.tokens.resolve_redhat_sso_tokens`), never with a
deployment credential. This module only BUILDS strategies — it never reads the
session store or drives a provider.

Tokens, client secrets, and keytab paths are never logged.
"""

from __future__ import annotations

import asyncio
import base64
import os
import ssl
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Generator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from rootcoz import get_child_logger
from rootcoz.config import (
    TOKEN_REFRESH_MARGIN_SECONDS,
    Settings,
    extract_greenwave_krb5_hostname,
    greenwave_method_missing_fields,
    is_sendable_bearer_value,
    normalize_greenwave_auth_mode,
    validate_greenwave_krb5_component,
    validate_greenwave_url,
)
from rootcoz.exporters.base import ExporterPrerequisiteError
from rootcoz.url_utils import strip_url_userinfo_in_text
from rootcoz.utils import strip_control_chars

logger = get_child_logger(__name__)

#: HTTP timeout for OIDC token requests.
_TOKEN_TIMEOUT = 30.0

#: Maximum SPNEGO exchanges per request before the flow gives up with a
#: clear error — a server that keeps issuing Negotiate challenges must not
#: spin the client forever.
_MAX_NEGOTIATE_EXCHANGES = 5

#: SPNEGO GSSAPI mechanism OID (RFC 4178), used for explicit realm SPN pinning.
_SPNEGO_OID = "1.3.6.1.5.5.2"

#: Configured Greenwave file-path settings → stable placeholders used to
#: scrub credential locations out of error messages.
_FILE_PATH_SETTINGS: tuple[tuple[str, str], ...] = (
    ("greenwave_keytab_path", "<keytab>"),
    ("greenwave_client_cert", "<client-cert>"),
    ("greenwave_client_key", "<client-key>"),
    ("greenwave_ca_bundle", "<ca-bundle>"),
)


def _require_header_token(value: str, env_name: str) -> str:
    """Return *value* if it can be a bearer credential, else refuse it.

    A configured token goes straight into an ``Authorization`` header, so the
    same rule the OIDC fetch applies to a remote token applies to an
    admin-supplied one. Refused at BUILD time with a message naming the
    setting and quoting nothing — the value must never reach a log or a push
    error through a header-encoding exception.
    """
    if not is_sendable_bearer_value(value):
        raise ExporterPrerequisiteError(
            f"{env_name} is not a usable bearer token — it contains "
            "whitespace or a character a header cannot carry"
        )
    return value


class GreenwaveAuthError(Exception):
    """A runtime auth-strategy failure with a safe, loggable message.

    Raised while an auth strategy obtains or applies its credentials: a failed
    OIDC token request, or a kerberos/SPNEGO negotiation the server refused.
    Token delegation failures for ``sso`` mode are ``DelegatedTokenError``.
    """


class _DelegatedTokenLike(Protocol):
    """Structural view of :class:`rootcoz.auth.sso.tokens.DelegatedOIDCTokens`.

    Declared here instead of imported so this module never depends on the
    session/provider layer (see the module docstring).
    """

    @property
    def access_token(self) -> str: ...

    @property
    def token_refreshed(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class UserSSOGreenwaveTokens:
    """One caller's Red Hat SSO token for a Greenwave WaiverDB push.

    ``access_token`` is the refreshed session access token (or one exchanged
    for ``GREENWAVE_SSO_AUDIENCE``). ``token_refreshed`` records that resolving
    this caller rotated the session bundle, for the audit trail only.
    """

    access_token: str = field(repr=False)
    token_refreshed: bool = False

    @classmethod
    def from_delegated(cls, delegated: _DelegatedTokenLike) -> UserSSOGreenwaveTokens:
        """Convert resolved delegated tokens — the ONLY place the fields are copied.

        Typed structurally (not by importing ``rootcoz.auth``) so this module
        stays a pure strategy builder with no dependency on the session layer.
        """
        return cls(
            access_token=delegated.access_token,
            token_refreshed=delegated.token_refreshed,
        )


@dataclass(frozen=True, slots=True)
class GreenwaveAuth:
    """Auth strategy handle for one Greenwave auth mode.

    ``auth`` is attached per-request (``client.post(..., auth=...)``);
    transport kwargs (``verify`` — a bool, or an ssl.SSLContext carrying trust
    store + client cert chain for mtls) belong on the client.
    """

    mode: str
    _auth: httpx.Auth | None
    _client_kwargs: dict[str, Any] = field(default_factory=dict)
    # Built lazily so the build never touches disk: missing/bad files surface
    # inside the caller's existing OSError guard, where paths get scrubbed.
    _ssl_context_builder: Callable[[], ssl.SSLContext] | None = None

    @property
    def auth(self) -> httpx.Auth | None:
        """``httpx.Auth`` for header/flow modes; ``None`` for mtls/none."""
        return self._auth

    @property
    def spnego_exchange_completed(self) -> bool:
        """Whether a Negotiate exchange completed (kerberos mode only).

        Lets the connection test say "authenticated via kerberos" only
        when the keytab was actually exercised — a 200 without a 401
        challenge proves reachability, not authentication.
        """
        return bool(getattr(self._auth, "negotiate_completed", False))

    def client_kwargs(self) -> dict[str, Any]:
        """httpx client constructor kwargs — ``verify`` only.

        A ``bool`` for header/flow modes, or an ``ssl.SSLContext`` carrying
        both the trust store and the client cert chain for ``mtls``; never
        ``cert=``.
        """
        kwargs = dict(self._client_kwargs)
        if self._ssl_context_builder is not None:
            kwargs["verify"] = self._ssl_context_builder()
        return kwargs


class _HeaderAuth(httpx.Auth):
    """Attach one static header (the bearer mode's Authorization)."""

    def __init__(self, name: str, value: str) -> None:
        self._name = name
        self._value = value

    def auth_flow(
        self, request: httpx.Request
    ) -> Generator[httpx.Request, httpx.Response]:
        request.headers[self._name] = self._value
        yield request


class _OidcAuth(httpx.Auth):
    """OIDC client-credentials flow with an in-memory token cache.

    The token is fetched on demand, cached until ~60s before its reported
    expiry, refreshed after a 401 (one retry), and never logged.
    """

    def __init__(
        self,
        *,
        token_url: str,
        client_id: str,
        client_secret: str,
        verify: bool,
        ca_bundle: str | None = None,
    ) -> None:
        self._token_url = token_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._verify = verify
        # The token endpoint is a different host from WaiverDB, but it is
        # the SAME deployment trust configuration: a private CA that signed
        # the WaiverDB endpoint signed this one.
        self._ca_bundle = ca_bundle
        self._cached_token: str | None = None
        self._expires_at: float = 0.0
        self._lock = asyncio.Lock()

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        token = await self._token()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            # Cached token rejected — refresh once and retry once. The
            # rejected token is passed in so a concurrent refresh that
            # already replaced it is not repeated (see _token).
            request.headers["Authorization"] = (
                f"Bearer {await self._token(rejected=token)}"
            )
            yield request

    async def _token(self, *, rejected: str | None = None) -> str:
        """Return a usable token, fetching one only when genuinely needed.

        ``rejected`` is the token the caller just sent and had refused. A
        concurrent request may already have replaced it while this one
        waited, so the fetch is skipped when the cached token differs from
        the rejected one: N simultaneous 401s then cost ONE client-credentials
        grant instead of N, which matters on IdPs that invalidate the
        previous token per grant (the later fetches would supersede the
        tokens the earlier retries are still sending).
        """
        if self._needs_fetch(rejected):
            async with self._lock:
                # Double-checked: another coroutine may have refreshed while
                # this one waited on the lock.
                if self._needs_fetch(rejected):
                    self._cached_token = await self._fetch_token()
        assert self._cached_token is not None  # set by _fetch_token or it raised
        return self._cached_token

    def _needs_fetch(self, rejected: str | None) -> bool:
        if rejected is not None:
            # A refresh was already performed for this rejection if the
            # cached token is no longer the one that was refused.
            return self._cached_token is None or self._cached_token == rejected
        if self._cached_token is None:
            return True
        return time.monotonic() >= self._expires_at

    def _ssl_context(self) -> ssl.SSLContext:
        """TLS context for the token request, honouring the CA bundle.

        Raises:
            GreenwaveAuthError: The CA bundle cannot be read; the message
                names the placeholder, never the credential path.
        """
        try:
            return _build_greenwave_ssl_context(
                ca_bundle=self._ca_bundle, verify_ssl=self._verify
            )
        except OSError as exc:
            raise GreenwaveAuthError(
                "Greenwave OIDC token request failed: could not load the TLS "
                f"trust store <ca-bundle> ({type(exc).__name__})"
            ) from exc

    async def _fetch_token(self) -> str:
        try:
            async with httpx.AsyncClient(
                verify=self._ssl_context(), timeout=_TOKEN_TIMEOUT
            ) as client:
                response = await client.post(
                    self._token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                    },
                    headers={"Accept": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise GreenwaveAuthError(
                f"Greenwave OIDC token request failed: {type(exc).__name__}"
            ) from exc
        if response.status_code != 200:
            raise GreenwaveAuthError(
                f"Greenwave OIDC token request failed: HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise GreenwaveAuthError(
                "Greenwave OIDC token response was not JSON"
            ) from exc
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token:
            raise GreenwaveAuthError(
                "Greenwave OIDC token response missing 'access_token'"
            )
        if not is_sendable_bearer_value(token):
            # Refused here so the error names what happened without echoing the
            # token — see the helper.
            raise GreenwaveAuthError(
                "Greenwave OIDC token response carried an unusable 'access_token'"
            )
        expires_in = payload.get("expires_in")
        lifetime = expires_in if isinstance(expires_in, (int, float)) else 0
        # Cache until ~60s before expiry; a missing/short expiry means the
        # token is never reused from cache.
        self._expires_at = time.monotonic() + max(
            lifetime - TOKEN_REFRESH_MARGIN_SECONDS, 0
        )
        return token


class _KerberosAuth(httpx.Auth):
    """HTTP Negotiate (SPNEGO) dance backed by a client keytab.

    Per request: send unauthenticated, and on a ``401`` challenge with
    ``WWW-Authenticate: Negotiate [token]`` run the exchange against a
    FRESH security context (never cached or reused across requests). A
    server may answer a client token with another continuation
    ``Negotiate <token>`` challenge — the SAME context is then stepped
    again, up to :data:`_MAX_NEGOTIATE_EXCHANGES` rounds, after which the
    flow fails with a clear error instead of spinning.

    When ``realm`` is unset, the context is built via ``pyspnego`` with the
    bare hostname (hostbased service ``service@host``) so MIT Kerberos
    resolves the service realm from ``krb5.conf`` and receives the keytab
    via ``spnego.KerberosKeytab``. When ``realm`` is explicitly set, a
    SPNEGO ``gssapi.SecurityContext`` is built directly with
    ``NameType.kerberos_principal`` (``service/host@REALM``), an explicit
    ``client_keytab`` plus an isolated per-request ``MEMORY:`` ccache in the
    cred store (destroyed deterministically after the exchange), and
    ``__DEFER_STEP_ERRORS__ = False`` — ``pyspnego`` always uses hostbased
    names, where MIT krb5 escapes ``@REALM`` into the hostname.

    The process environment is not touched: a global ``KRB5_CLIENT_KTNAME``
    would outlive a mode switch and leak the path into unrelated code.
    """

    def __init__(
        self,
        *,
        spnego_module: Any = None,
        gssapi_module: Any = None,
        keytab: str,
        principal: str,
        service: str,
        hostname: str,
        realm: str = "",
        path_placeholders: dict[str, str],
    ) -> None:
        self._spnego = spnego_module
        self._gssapi = gssapi_module
        self._keytab = keytab
        self._principal = principal
        self._service = service
        self._hostname = hostname
        self._realm = realm
        self._path_placeholders = path_placeholders
        # Set when a Negotiate exchange completed — read by the Greenwave
        # connection test to word its success message. Fresh per strategy
        # instance, and the test builds its own instance, so no
        # cross-request leakage.
        self.negotiate_completed = False
        # No process-global KRB5_CLIENT_KTNAME: every context receives the
        # keytab explicitly (spnego.KerberosKeytab or gssapi client_keytab
        # cred store). Mutating os.environ here would leak the path into
        # unrelated code and stay set after switching away from kerberos mode.

    @staticmethod
    def _negotiate_token(header: str) -> str | None:
        """The Negotiate token from a WWW-Authenticate header, if offered.

        A server may offer Negotiate alongside a fallback scheme — the
        standards-compliant ``WWW-Authenticate: Negotiate, Basic realm="x"``
        (common with Apache/mod_auth_gssapi fallback configs). Splitting the
        header on whitespace alone reads the scheme as ``negotiate,`` and
        wrongly reports that Negotiate was not offered.

        Returns:
            The challenge token (empty string when Negotiate is offered
            without one), or ``None`` when no challenge offers Negotiate.
        """
        for challenge in header.split(","):
            parts = challenge.split(None, 1)
            if parts and parts[0].lower() == "negotiate":
                return parts[1].strip() if len(parts) > 1 else ""
        return None

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        response = yield request
        if response.status_code != 401:
            return
        token = self._negotiate_token(response.headers.get("WWW-Authenticate", ""))
        if token is None:
            raise GreenwaveAuthError(
                "Greenwave kerberos authentication failed: server did not "
                "offer Negotiate authentication"
            )
        # ONE context per request — the exchange is multi-step; FRESH on
        # the next request: a security context is single-use. The GSSAPI
        # work is blocking (it can reach the KDC for a TGT), so it runs
        # off the event loop: a push writes one results row per failure,
        # and stalling the loop per row would serialize the whole server
        # behind a KDC round trip.
        loop = asyncio.get_running_loop()
        setup_task = asyncio.create_task(asyncio.to_thread(self._new_context))
        try:
            context, ccache_name = await _await_without_cancelling(setup_task)
        except Exception as exc:
            raise self._gssapi_error(exc) from exc
        except BaseException:

            def _cleanup_orphan_setup(
                done: asyncio.Task[tuple[Any, str | None]],
            ) -> None:
                if done.cancelled() or done.exception() is not None:
                    return
                _, orphan_ccache = done.result()
                if orphan_ccache is not None:
                    _schedule_ccache_destroy(
                        loop, orphan_ccache, self._path_placeholders
                    )

            setup_task.add_done_callback(_cleanup_orphan_setup)
            raise
        step_task: asyncio.Task[bytes | None] | None = None
        try:
            for _ in range(_MAX_NEGOTIATE_EXCHANGES):
                try:
                    in_token = base64.b64decode(token) if token else None
                except ValueError as exc:
                    # A malformed challenge is an authentication failure, not a
                    # crash: this decode used to sit OUTSIDE the guarded block, so
                    # the connection test reported an unexpected exception with no
                    # auth-specific diagnostic instead of "authentication failed".
                    raise GreenwaveAuthError(
                        "Greenwave kerberos authentication failed: server sent a "
                        "malformed Negotiate challenge"
                    ) from exc
                step_task = asyncio.create_task(
                    asyncio.to_thread(context.step, in_token)
                )
                try:
                    out_token = await _await_without_cancelling(step_task)
                except Exception as exc:
                    step_task = None
                    raise self._gssapi_error(exc) from exc
                step_task = None
                if not out_token:
                    raise GreenwaveAuthError(
                        "Greenwave kerberos authentication produced no token"
                    )
                request.headers["Authorization"] = (
                    f"Negotiate {base64.b64encode(out_token).decode('ascii')}"
                )
                response = yield request
                if response.status_code != 401:
                    self.negotiate_completed = True
                    return
                # A 401 answering our token with another Negotiate challenge
                # is a continuation exchange — feed the new token back into the
                # same context. A 401 that drops Negotiate is a rejection.
                token = self._negotiate_token(
                    response.headers.get("WWW-Authenticate", "")
                )
                if token is None:
                    raise GreenwaveAuthError(
                        "Greenwave kerberos authentication failed: server "
                        "rejected the Negotiate credentials"
                    )
            raise GreenwaveAuthError(
                "Greenwave kerberos authentication failed: server kept "
                "requesting Negotiate authentication after "
                f"{_MAX_NEGOTIATE_EXCHANGES} exchanges"
            )
        finally:
            target_ccache = ccache_name
            if step_task is not None and not step_task.done():

                def _cleanup_after_step(
                    done: asyncio.Task[bytes | None],
                    ccache: str | None = target_ccache,
                ) -> None:
                    if not done.cancelled():
                        done.exception()
                    if ccache is not None:
                        _schedule_ccache_destroy(loop, ccache, self._path_placeholders)

                step_task.add_done_callback(_cleanup_after_step)
            else:
                if step_task is not None and not step_task.cancelled():
                    step_task.exception()
                if target_ccache is not None:
                    destroy_task = asyncio.create_task(
                        asyncio.to_thread(
                            _destroy_memory_ccache,
                            target_ccache,
                            self._path_placeholders,
                        )
                    )
                    await _await_without_cancelling(destroy_task)

    def _new_context(self) -> tuple[Any, str | None]:
        """Build a fresh client security context (blocking GSSAPI work).

        Returns ``(context, ccache_name)`` where ``ccache_name`` is the
        isolated per-request ``MEMORY:`` ccache to destroy after the exchange
        (or ``None`` on the ``pyspnego`` path).
        """
        if self._realm:
            assert self._gssapi is not None
            spnego_oid = self._gssapi.OID.from_int_seq(_SPNEGO_OID)
            client_name = self._gssapi.Name(
                self._principal, name_type=self._gssapi.NameType.kerberos_principal
            )
            ccache_name = f"MEMORY:rootcoz-{uuid.uuid4().hex}"
            try:
                creds = self._gssapi.Credentials(
                    name=client_name,
                    mechs=[spnego_oid],
                    usage="initiate",
                    store={"client_keytab": self._keytab, "ccache": ccache_name},
                )
                target_name = self._gssapi.Name(
                    f"{self._service}/{self._hostname}@{self._realm}",
                    name_type=self._gssapi.NameType.kerberos_principal,
                )
                ctx = self._gssapi.SecurityContext(
                    name=target_name,
                    creds=creds,
                    mech=spnego_oid,
                    usage="initiate",
                )
                # Surface GSSError directly from step() instead of deferring it
                # into _last_err and returning an error token.
                ctx.__DEFER_STEP_ERRORS__ = False
            except Exception:
                _destroy_memory_ccache(ccache_name, self._path_placeholders)
                raise
            return ctx, ccache_name
        assert self._spnego is not None
        return (
            self._spnego.client(
                username=self._spnego.KerberosKeytab(
                    keytab=self._keytab, principal=self._principal
                ),
                protocol="negotiate",
                service=self._service,
                hostname=self._hostname,
            ),
            None,
        )

    def _gssapi_error(self, exc: Exception) -> GreenwaveAuthError:
        """A loggable error keeping the provider's text, scrubbed.

        The class name alone (e.g. "ValueError") leaves an operator with
        nothing to act on, so the message keeps the provider text — but a
        GSSAPI keytab-open error carries the FILENAME, and every
        configured Greenwave file path is a credential location that must
        not reach logs, warnings or the push response.
        """
        detail = _scrub_exception_detail(exc, self._path_placeholders)
        return GreenwaveAuthError(f"Greenwave kerberos authentication failed: {detail}")


def _scrub_exception_detail(
    exc: Exception, path_placeholders: Settings | Mapping[str, str]
) -> str:
    """Format *exc* with control characters, URL userinfo, and file paths scrubbed."""
    sanitized = strip_control_chars(
        strip_url_userinfo_in_text(f"{type(exc).__name__}: {exc}")
    )
    return (
        scrub_greenwave_paths(sanitized, path_placeholders).strip()
        or type(exc).__name__
    )


def _destroy_memory_ccache(
    ccache_name: str,
    path_placeholders: Mapping[str, str],
) -> None:
    """Best-effort destruction of a per-request MIT krb5 ``MEMORY:`` ccache.

    Never raises so cleanup can never mask an authentication result or error.
    """
    safe_name = strip_control_chars(ccache_name)
    try:
        import krb5

        kctx = krb5.init_context()
        cc = krb5.cc_resolve(kctx, ccache_name.encode("utf-8"))
        krb5.cc_destroy(kctx, cc)
    except ImportError:
        logger.debug(
            "Skipping Kerberos memory ccache cleanup for %s: krb5 module unavailable",
            safe_name,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup must never mask auth results
        logger.debug(
            "Failed to destroy Kerberos memory ccache %s: %s",
            safe_name,
            _scrub_exception_detail(exc, path_placeholders),
        )


async def _await_without_cancelling[T](task: asyncio.Task[T]) -> T:
    """Await *task* without propagating outer cancellation to it.

    Unlike :func:`asyncio.shield`, cancelling this await does not attach
    ``_log_on_exception`` to *task*, so callers can handle orphan errors in
    their own done callback without triggering ``loop.call_exception_handler``.
    """
    if task.done():
        return task.result()
    waiter: asyncio.Future[T] = asyncio.get_running_loop().create_future()

    def _on_done(done: asyncio.Task[T]) -> None:
        if waiter.done():
            return
        if done.cancelled():
            waiter.cancel()
        elif (exc := done.exception()) is not None:
            waiter.set_exception(exc)
        else:
            waiter.set_result(done.result())

    task.add_done_callback(_on_done)
    try:
        return await waiter
    finally:
        task.remove_done_callback(_on_done)


def _schedule_ccache_destroy(
    loop: asyncio.AbstractEventLoop,
    ccache_name: str,
    path_placeholders: Mapping[str, str],
) -> None:
    """Schedule best-effort ccache cleanup off-loop, falling back inline if closed."""
    if loop.is_closed():
        _destroy_memory_ccache(ccache_name, path_placeholders)
        return
    try:
        loop.run_in_executor(
            None, _destroy_memory_ccache, ccache_name, path_placeholders
        )
    except RuntimeError:
        _destroy_memory_ccache(ccache_name, path_placeholders)


def _load_spnego() -> Any:
    """Import pyspnego lazily; the dependency is optional at import time."""
    try:
        import spnego
    except ImportError as exc:  # pragma: no cover - exercised via fakes
        raise ExporterPrerequisiteError(
            "Greenwave kerberos auth mode requires the optional pyspnego "
            "dependency — install rootcoz[kerberos] (plus system krb5 "
            "libraries)"
        ) from exc
    return spnego


def _load_gssapi() -> Any:
    """Import python-gssapi lazily; required for explicit realm SPN pinning."""
    try:
        import gssapi
    except ImportError as exc:  # pragma: no cover - exercised via fakes
        raise ExporterPrerequisiteError(
            "Greenwave kerberos auth mode with GREENWAVE_KRB5_REALM requires "
            "the optional gssapi dependency — install rootcoz[kerberos] (plus "
            "system krb5 libraries)"
        ) from exc
    return gssapi


def _kerberos_hostname(url: str) -> str:
    """Bare target hostname of *url* for SPN construction.

    Never realm-qualified: ``pyspnego`` always composes hostbased names as
    ``<service>@<hostname>`` (``GSS_C_NT_HOSTBASED_SERVICE``), and MIT
    Kerberos escapes any second ``@`` into the hostname instead of treating
    it as a realm. Explicit realm pinning is handled separately via
    ``NameType.kerberos_principal`` in :class:`_KerberosAuth`.

    Raises:
        ExporterPrerequisiteError: *url* has no valid hostname or contains
            forbidden SPN/control characters.
    """
    try:
        return extract_greenwave_krb5_hostname(url)
    except ValueError as exc:
        raise ExporterPrerequisiteError(
            f"Greenwave kerberos auth mode requires a valid GREENWAVE_URL hostname: {exc}"
        ) from None


def _greenwave_file_path_placeholders(settings: Settings) -> dict[str, str]:
    """Configured Greenwave file paths → stable log placeholders."""
    return {
        path: placeholder
        for attr, placeholder in _FILE_PATH_SETTINGS
        if (path := getattr(settings, attr))
    }


def scrub_greenwave_paths(text: str, source: Settings | Mapping[str, str]) -> str:
    """Replace every configured Greenwave file path in *text* with its placeholder.

    ONE scrubber for errors raised while opening a keytab, client cert/key, or
    CA bundle: those paths are credential locations and must never reach a log,
    a warning, or a connection-test message. Used by the kerberos auth build,
    the Greenwave exporter, and the admin connection test.

    *source* is either the settings or an already-computed path → placeholder
    mapping; paths are always applied longest-first here.
    """
    placeholders = (
        _greenwave_file_path_placeholders(source)
        if isinstance(source, Settings)
        else source
    )
    for path, placeholder in sorted(
        placeholders.items(), key=lambda item: len(item[0]), reverse=True
    ):
        text = text.replace(path, placeholder)
    return text


def _refuse_encrypted_key() -> bytes:
    """Fail immediately instead of letting OpenSSL prompt stdin for a passphrase."""
    raise OSError("Encrypted mTLS client keys are not supported")


def _build_greenwave_ssl_context(
    *,
    ca_bundle: str | None,
    verify_ssl: bool,
    client_cert: str | None = None,
    client_key: str | None = None,
) -> ssl.SSLContext:
    """SSL context for WaiverDB and OIDC token endpoints, trust store included.

    ``ca_bundle`` wins over ``verify_ssl`` in EVERY auth mode: a deployment
    that pins a private CA needs it trusted for WaiverDB and the OIDC token
    endpoint alike. For ``mtls`` the client certificate chain is loaded
    here too — ``httpx.create_ssl_context(verify=<path>, cert=...)`` returns
    early on a string ``verify`` and silently drops the client certificate
    (httpx 0.28), so the cert is never passed that way.

    ``verify_ssl`` applies only when ``ca_bundle`` is unset — a CA bundle
    always yields a verifying context (``CERT_REQUIRED``, hostname checked),
    matching the documented precedence of ``GREENWAVE_CA_BUNDLE`` over
    ``GREENWAVE_VERIFY_SSL``.

    Raises:
        OSError: A cert/key/CA file is missing, unreadable, or malformed.
    """
    if ca_bundle:
        context = (
            ssl.create_default_context(capath=ca_bundle)
            if os.path.isdir(ca_bundle)
            else ssl.create_default_context(cafile=ca_bundle)
        )
    else:
        # httpx's own default trust store (and SSL_CERT_FILE/SSL_CERT_DIR).
        context = httpx.create_ssl_context(verify=verify_ssl)
    if client_cert and client_key:
        context.load_cert_chain(
            certfile=client_cert,
            keyfile=client_key,
            password=_refuse_encrypted_key,
        )
    return context


def _ssl_kwargs(
    settings: Settings,
    *,
    client_cert: str | None = None,
    client_key: str | None = None,
) -> tuple[dict[str, Any], Callable[[], ssl.SSLContext] | None]:
    """Client kwargs plus the lazy context builder for the selected settings.

    A CA bundle (or an mTLS client cert) needs a real ``ssl.SSLContext``, so
    the builder is returned and ``GreenwaveAuth.client_kwargs()`` runs it at
    client-construction time — inside the caller's ``OSError`` guard, where
    the file paths get scrubbed. httpx's deprecated ``verify=<path>`` string
    form is never used.
    """
    ca_bundle = settings.greenwave_ca_bundle
    if ca_bundle or client_cert:
        return {}, lambda: _build_greenwave_ssl_context(
            ca_bundle=ca_bundle,
            verify_ssl=settings.greenwave_verify_ssl,
            client_cert=client_cert,
            client_key=client_key,
        )
    return {"verify": settings.greenwave_verify_ssl}, None


def build_greenwave_auth(
    settings: Settings,
    *,
    user_sso_tokens: UserSSOGreenwaveTokens | None = None,
) -> GreenwaveAuth:
    """Build the WaiverDB auth strategy for the selected ``greenwave_auth_mode``.

    The credentials-over-plain-http scheme rule is enforced HERE (not in
    Settings construction, which must stay mergeable when the URL comes
    from the env and the mode from the DB): refusing at the build means a
    push fails closed before any credential is sent.

    Raises:
        ExporterPrerequisiteError: No mode is chosen, the selected
            mode's required fields are missing, the target URL (or, for
            oidc, the token endpoint) would carry a credential over plain
            HTTP, or (kerberos) the optional pyspnego/gssapi dependency is
            not installed.
    """
    mode = normalize_greenwave_auth_mode(settings.greenwave_auth_mode)
    if not mode:
        raise ExporterPrerequisiteError(
            "No Greenwave auth method selected — choose one in Server Settings"
        )
    missing = greenwave_method_missing_fields(settings)
    if missing:
        raise ExporterPrerequisiteError(
            f"Greenwave auth method '{mode}' is missing: {', '.join(missing)}"
        )
    try:
        # 'none' sends no credentials, so allow_http permits plain http:// only
        # on loopback hostnames (localhost, 127.0.0.1, ::1); remote WaiverDB
        # hosts and every credential-bearing mode always require HTTPS.
        validate_greenwave_url(
            settings.greenwave_url,
            "GREENWAVE_URL",
            allow_http=mode == "none",
        )
        if mode == "oidc":
            # The client secret is POSTed to the token endpoint on every
            # push — HTTPS only, in every mode.
            validate_greenwave_url(
                settings.greenwave_oidc_token_url, "GREENWAVE_OIDC_TOKEN_URL"
            )
    except ValueError as exc:
        raise ExporterPrerequisiteError(str(exc)) from None
    # Every mode gets the same transport settings: a configured CA bundle
    # applies to all of them, not just mtls.
    client_kwargs, ssl_context_builder = _ssl_kwargs(settings)
    if mode == "bearer":
        token = settings.greenwave_api_token
        assert token is not None  # guaranteed by the missing-fields check
        return GreenwaveAuth(
            mode,
            _HeaderAuth(
                "Authorization",
                "Bearer "
                + _require_header_token(
                    token.get_secret_value(), "GREENWAVE_API_TOKEN"
                ),
            ),
            client_kwargs,
            ssl_context_builder,
        )
    if mode == "basic":
        user = settings.greenwave_basic_user
        password = settings.greenwave_basic_password
        assert user is not None and password is not None
        return GreenwaveAuth(
            mode,
            httpx.BasicAuth(user, password.get_secret_value()),
            client_kwargs,
            ssl_context_builder,
        )
    if mode == "oidc":
        token_url = settings.greenwave_oidc_token_url
        client_id = settings.greenwave_oidc_client_id
        client_secret = settings.greenwave_oidc_client_secret
        assert token_url and client_id and client_secret is not None
        return GreenwaveAuth(
            mode,
            _OidcAuth(
                token_url=token_url,
                client_id=client_id,
                client_secret=client_secret.get_secret_value(),
                verify=settings.greenwave_verify_ssl,
                ca_bundle=settings.greenwave_ca_bundle,
            ),
            client_kwargs,
            ssl_context_builder,
        )
    if mode == "kerberos":
        keytab = settings.greenwave_keytab_path
        principal = settings.greenwave_keytab_principal
        assert keytab and principal
        try:
            realm = (
                validate_greenwave_krb5_component(
                    settings.greenwave_krb5_realm, "GREENWAVE_KRB5_REALM"
                )
                or ""
            )
            # An empty override would build "@host" — a malformed SPN.
            service = (
                validate_greenwave_krb5_component(
                    settings.greenwave_krb5_service, "GREENWAVE_KRB5_SERVICE"
                )
                or "HTTP"
            )
        except ValueError as exc:
            raise ExporterPrerequisiteError(str(exc)) from None
        hostname = _kerberos_hostname(settings.greenwave_url or "")
        return GreenwaveAuth(
            mode,
            _KerberosAuth(
                spnego_module=None if realm else _load_spnego(),
                gssapi_module=_load_gssapi() if realm else None,
                keytab=keytab,
                principal=principal,
                service=service,
                hostname=hostname,
                realm=realm,
                path_placeholders=_greenwave_file_path_placeholders(settings),
            ),
            client_kwargs,
            ssl_context_builder,
        )
    if mode == "mtls":
        client_cert = settings.greenwave_client_cert
        client_key = settings.greenwave_client_key
        assert client_cert and client_key
        return GreenwaveAuth(
            mode,
            None,
            *_ssl_kwargs(settings, client_cert=client_cert, client_key=client_key),
        )
    if mode == "sso":
        # No deployment credential exists in this mode: the caller's own
        # browser-session token IS the credential (resolved by
        # rootcoz.auth.sso.tokens.resolve_redhat_sso_tokens at the push
        # boundary).
        if user_sso_tokens is None:
            raise ExporterPrerequisiteError(
                "Greenwave auth mode 'sso' requires a caller Red Hat SSO session token"
            )
        return GreenwaveAuth(
            mode,
            _HeaderAuth(
                "Authorization",
                "Bearer "
                + _require_header_token(
                    user_sso_tokens.access_token, "Red Hat SSO access token"
                ),
            ),
            client_kwargs,
            ssl_context_builder,
        )
    # mode == "none": no credentials, plain TLS settings.
    return GreenwaveAuth("none", None, client_kwargs, ssl_context_builder)
