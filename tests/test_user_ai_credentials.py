"""Per-user AI credential storage and sidecar boundary checks."""

import base64
import json
import logging
import traceback
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pi_sidecar_client
import pytest
from fastapi import HTTPException
from pi_sidecar_client import AIResult, SidecarClient

from rootcoz import ai_catalog, ai_client, encryption, issue_matching, main, storage
from rootcoz.ai_client import _call_ai as real_internal_call_ai
from rootcoz.ai_client import call_ai as real_call_ai
from rootcoz.ai_client import call_ai_once as real_call_ai_once
from rootcoz.engine import chat
from tests.conftest import capture_main_logs, principal_state

# Every module a credential travels through on these paths: none of them
# propagates, so a capture has to attach a handler to each.
_CREDENTIAL_LOGGERS = (
    "rootcoz.main",
    "rootcoz.ai_client",
    "rootcoz.engine.chat",
    "rootcoz.storage",
    pi_sidecar_client.logger,
)


def _encode_secret(secret: str, encoding: str) -> str:
    return {
        "raw": secret,
        "url": quote(secret, safe=""),
        "base64": base64.b64encode(secret.encode()).decode(),
        "urlsafe": base64.urlsafe_b64encode(secret.encode()).decode(),
        "json": json.dumps(secret, ensure_ascii=True)[1:-1].replace("/", r"\/"),
    }[encoding]


@contextmanager
def _as_user(username: str = "alice"):
    token = ai_client.ai_username.set(username)
    try:
        yield
    finally:
        ai_client.ai_username.reset(token)


def _patch_user_key(
    monkeypatch: pytest.MonkeyPatch,
    secret: str | None,
    *,
    provider: str = "p",
    model: str = "m",
    source: str = "user",
) -> None:
    monkeypatch.setattr(
        ai_catalog,
        "resolve_ai_selection",
        AsyncMock(return_value=ai_catalog.ResolvedAiSelection(provider, model, source)),
    )
    monkeypatch.setattr(ai_client, "session_key", AsyncMock(return_value=secret))


@pytest.fixture(autouse=True)
async def session_provenance_db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "provenance.db")
    await storage.init_db()


@pytest.fixture
async def mock_selected_key_generation(monkeypatch):
    """Supply a matching user row and atomic lookup for mocked transport keys."""
    await storage.create_admin_user("alice")

    async def lookup(_username, provider):
        return await ai_client.session_key(provider), 0

    monkeypatch.setattr(storage, "get_user_ai_credential_with_generation", lookup)
    with _as_user("alice"):
        yield


@pytest.fixture
async def make_mock_sidecar(monkeypatch):
    """Build a real ``SidecarClient`` backed by an ``httpx.MockTransport``."""
    clients: list[SidecarClient] = []

    async def _make(
        handler,
        *,
        secret: str | None = None,
        patch_chat: bool = False,
        patch_pi: bool = False,
        patch_internal: bool = False,
        patch_selection: bool = True,
    ):
        requests: list[httpx.Request] = []

        def _wrapped(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return handler(request)

        client = SidecarClient(base_url="http://sidecar.invalid")
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            base_url="http://sidecar.invalid",
            transport=httpx.MockTransport(_wrapped),
        )
        clients.append(client)
        monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
        if patch_chat:
            monkeypatch.setattr(chat, "get_sidecar_client", lambda: client)
        if patch_pi:
            monkeypatch.setattr(pi_sidecar_client, "get_sidecar_client", lambda: client)
        if patch_internal:
            # Import-time capture of the production implementation: conftest
            # rebinds this module attribute to its deny mock.
            monkeypatch.setattr(ai_client, "_call_ai", real_internal_call_ai)
        if patch_selection:
            _patch_user_key(monkeypatch, secret)
        return client, requests

    try:
        yield _make
    finally:
        for client in clients:
            await client.close()


@pytest.mark.asyncio
async def test_credential_map_encrypted_atomic_and_isolated():
    await storage.create_admin_user("alice")
    await storage.create_admin_user("bob")
    await storage.update_user_ai_credential("alice", "provider-a", "secret-alpha")
    await storage.update_user_ai_credential("alice", "provider-b", "secret-beta")
    assert await storage.get_user_ai_credentials("alice") == {
        "provider-a": "secret-alpha",
        "provider-b": "secret-beta",
    }
    assert await storage.get_user_ai_credentials("bob") == {}
    assert b"secret-alpha" not in storage.DB_PATH.read_bytes()
    await storage.update_user_ai_credential("alice", "provider-a", None)
    assert await storage.get_user_ai_credentials("alice") == {
        "provider-b": "secret-beta"
    }


@pytest.mark.asyncio
async def test_capability_discovery_and_session_key_fail_closed(monkeypatch):
    monkeypatch.setattr(ai_client, "list_models", AsyncMock(return_value=[]))
    client = AsyncMock()
    client.get_providers.return_value = [
        {"provider": "unknown", "supportsSessionApiKey": False},
        {"provider": "supported", "supportsSessionApiKey": True},
        {"provider": "acpx/a", "supportsSessionApiKey": True},
        {"provider": "cli-keyed", "supportsSessionApiKey": True},
        {"provider": "cli-ambient", "supportsSessionApiKey": False},
    ]
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    stored = {
        "supported": "wrong-key",
        "acpx/a": "slash-key",
        "cli-keyed": "cli-key",
        "cli-ambient": "other",
        "unknown": "bad-key",
        "unregistered": "bad-key",
    }
    monkeypatch.setattr(
        storage,
        "get_user_ai_credential_with_generation",
        AsyncMock(side_effect=lambda _u, p: (stored.get(p), 0)),
    )

    assert await ai_client.supported_key_providers() == [
        "acpx/a",
        "cli-keyed",
        "supported",
    ]
    client.get_providers.reset_mock()
    with _as_user("alice"):
        assert await ai_client.session_key("acpx/a") == "slash-key"
        client.get_providers.assert_awaited_once_with()
        assert await ai_client.session_key("cli-keyed") == "cli-key"
        for blocked in ("cli-ambient", "unknown", "unregistered"):
            with pytest.raises(ValueError, match="capability unavailable"):
                await ai_client.session_key(blocked)

    # Revoked capability and discovery errors both fail closed; no-user returns None.
    client.get_providers.return_value = [
        {"provider": "supported", "supportsSessionApiKey": False}
    ]
    assert await ai_client.supported_key_providers() == []
    with _as_user("alice"), pytest.raises(ValueError, match="capability unavailable"):
        await ai_client.session_key("supported")
    assert await ai_client.session_key("supported") is None

    client.get_providers.side_effect = RuntimeError("unavailable")
    assert await ai_client.supported_key_providers() == []
    with _as_user("alice"), pytest.raises(ValueError, match="capability unavailable"):
        await ai_client.session_key("supported")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["accepted", "rejected", "inconclusive"])
async def test_verify_replacement_only_saves_accepted(monkeypatch, outcome):
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "openai", "previous-key")
    monkeypatch.setattr(
        main, "supported_key_providers", AsyncMock(return_value=["openai"])
    )
    verify = AsyncMock(return_value=outcome)
    monkeypatch.setattr(ai_client, "verify_ai_key", verify)
    request = SimpleNamespace(state=principal_state(username="alice", role="admin"))
    response = await main.set_user_ai_credential(
        "openai",
        main.AiCredentialInput(
            api_key="replacement-key",  # pragma: allowlist secret
            model=" gpt-4o ",
        ),
        request,
    )
    assert outcome.encode() in response.body
    if outcome == "rejected":
        assert b"Check the key" in response.body
    if outcome == "inconclusive":
        assert b"Try again" in response.body
    assert b"replacement-key" not in response.body
    assert response.headers["cache-control"] == "no-store"
    verify.assert_awaited_once_with("openai", "gpt-4o", "replacement-key")
    assert (await storage.get_user_ai_credentials("alice"))["openai"] == (
        "replacement-key" if outcome == "accepted" else "previous-key"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage,code,error,expected",
    [
        ("accepted", 200, None, "accepted"),
        ("timeout", 0, None, "inconclusive"),
        ("session", 401, "invalid_api_key", "rejected"),
        ("session", 403, "model access denied candidate-key", "inconclusive"),
        ("session", 403, "403 unauthorized candidate-key", "inconclusive"),
        ("session", 403, "invalid_api_key candidate-key", "rejected"),
        ("session", 503, "outage", "inconclusive"),
        ("prompt", 200, "401 invalid_api_key", "rejected"),
        ("prompt", 400, "invalid_api_key", "rejected"),
        ("prompt", 200, "rate limit", "inconclusive"),
        ("prompt", 200, "403 model access denied candidate-key", "inconclusive"),
        ("prompt", 403, "model access denied candidate-key", "inconclusive"),
        ("prompt", 403, "invalid_api_key candidate-key", "rejected"),
    ],
)
async def test_live_verification_outcomes(
    make_mock_sidecar, stage, code, error, expected
):
    def handler(request: httpx.Request) -> httpx.Response:
        if stage == "timeout":
            raise httpx.ReadTimeout("candidate-key")
        if request.url.path == "/sessions":
            if stage == "session":
                return httpx.Response(code, json={"error": f"{error} candidate-key"})
            assert (
                json.loads(request.content)["api_key"]
                == "candidate-key"  # pragma: allowlist secret
            )
            return httpx.Response(201, json={"session_id": "test-session"})
        if request.method == "DELETE":
            return httpx.Response(204)
        if stage == "accepted":
            return httpx.Response(200, json={"text": "OK"})
        return httpx.Response(code, json={"error": error})

    _, requests = await make_mock_sidecar(handler, patch_selection=False)
    assert (
        await ai_client.verify_ai_key("openai", "gpt-4o", "candidate-key") == expected
    )
    if stage in ("accepted", "prompt"):
        assert [(r.method, r.url.path) for r in requests] == [
            ("POST", "/sessions"),
            ("POST", "/sessions/test-session/prompt"),
            ("DELETE", "/sessions/test-session"),
        ]


@pytest.mark.asyncio
async def test_model_restriction_preserves_stored_key_and_hides_provider_error(
    monkeypatch, make_mock_sidecar, caplog
):
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "openai", "previous-key")
    monkeypatch.setattr(
        main, "supported_key_providers", AsyncMock(return_value=["openai"])
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "test-session"})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            403, json={"error": "403 model access denied candidate-key"}
        )

    await make_mock_sidecar(handler, patch_selection=False)
    request = SimpleNamespace(state=principal_state(username="alice", role="admin"))
    with capture_main_logs(caplog, logging.WARNING, logger=_CREDENTIAL_LOGGERS):
        response = await main.set_user_ai_credential(
            "openai",
            main.AiCredentialInput(
                api_key="candidate-key",  # pragma: allowlist secret
                model="restricted",
            ),
            request,
        )
        ai_client.logger.warning("capture control reached caplog")
    assert b'"outcome":"inconclusive"' in response.body
    assert b"candidate-key" not in response.body
    assert b"model access denied" not in response.body
    assert "capture control reached caplog" in caplog.text
    assert "candidate-key" not in caplog.text
    assert "model access denied" not in caplog.text
    assert (await storage.get_user_ai_credentials("alice"))["openai"] == "previous-key"


@pytest.mark.asyncio
async def test_credential_api_crud_validation_and_routes(monkeypatch):
    await storage.create_admin_user("alice")
    client = AsyncMock()
    client.get_providers.return_value = [
        {"provider": "openai", "supportsSessionApiKey": True}
    ]
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    monkeypatch.setattr(ai_client, "list_models", AsyncMock(return_value=[]))
    monkeypatch.setattr(ai_client, "verify_ai_key", AsyncMock(return_value="accepted"))
    request = SimpleNamespace(state=principal_state(username="alice", role="admin"))

    def _entry(configured: bool) -> bytes:
        flag = "true" if configured else "false"
        return (
            f'{{"providers":[{{"provider":"openai","configured":{flag},'
            '"supports_user_keys":true}]}'
        ).encode()

    assert (await main.get_user_ai_credentials(request)).body == _entry(False)
    body = main.AiCredentialInput(
        api_key="private-value",  # pragma: allowlist secret
        model="m",
    )
    response = await main.set_user_ai_credential("openai", body, request)
    assert response.headers["cache-control"] == "no-store"
    status = await main.get_user_ai_credentials(request)
    assert status.body == _entry(True)
    assert b"private-value" not in status.body
    with _as_user("alice"):
        assert (
            await ai_client.session_key("openai")
            == "private-value"  # pragma: allowlist secret
        )
    ai_client.list_models.assert_not_awaited()

    for bad_provider, bad_key in (
        ("unsupported", "private-value"),
        ("openai", "\ufeff"),
        ("openai", " \ufeff\u00a0"),
    ):
        with pytest.raises(HTTPException) as exc:
            await main.set_user_ai_credential(
                bad_provider,
                main.AiCredentialInput(api_key=bad_key, model="m"),
                request,
            )
        assert exc.value.status_code == 400
    await main.set_user_ai_credential(
        "openai",
        main.AiCredentialInput(api_key="\u200b\ufefflong-enough", model="m"),
        request,
    )
    await main.delete_user_ai_credential("openai", request)
    assert (await main.get_user_ai_credentials(request)).body == _entry(False)

    with pytest.raises(HTTPException) as exc:
        await main.get_user_ai_credentials(
            SimpleNamespace(state=principal_state(username="bootstrap"))
        )
    assert exc.value.status_code == 403 and "database" in exc.value.detail.lower()

    routes = [
        r
        for r in main.app.routes
        if getattr(r, "path", "").startswith("/api/user/ai-credentials/")
    ]
    assert all("{provider:path}" in r.path for r in routes)
    assert all(
        r.path_regex.match("/api/user/ai-credentials/openai%2Fcustom")
        or r.path_regex.match("/api/user/ai-credentials/openai/custom")
        for r in routes
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sidecar_name", ["_call_ai", "_call_ai_once"])
@pytest.mark.parametrize("session_id", [None, "existing"])
async def test_sidecar_exception_never_exposes_user_key(
    monkeypatch, caplog, sidecar_name, session_id
):
    if session_id:
        await storage.save_ai_session_source(session_id, "alice", "p", "user")
    _patch_user_key(monkeypatch, "secret-value")
    monkeypatch.setattr(
        storage,
        "get_user_ai_credentials",
        AsyncMock(return_value={"p": "secret-value"}),
    )

    async def fail(*args, **kwargs):
        raise RuntimeError("sidecar secret-value failed")

    monkeypatch.setattr(ai_client, "_call_user_session", fail)
    caller = real_call_ai if sidecar_name == "_call_ai" else real_call_ai_once
    with (
        _as_user("alice"),
        capture_main_logs(caplog, logging.ERROR, logger=_CREDENTIAL_LOGGERS),
    ):
        try:
            await caller("prompt", ai_provider="p", ai_model="m", session_id=session_id)
        except Exception as exc:
            assert exc.__context__ is None
            logging.getLogger(__name__).exception("Caller logged sidecar failure")
            rendered = traceback.format_exc()
    assert "Caller logged sidecar failure" in caplog.text
    assert "secret-value" not in rendered + caplog.text
    assert "RuntimeError" in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,sidecar_name,session_id",
    [
        ("failed", "_call_ai", None),
        ("failed", "_call_ai", "existing"),
        ("failed", "_call_ai_once", None),
        ("failed", "_call_ai_once", "existing"),
        ("success", "_call_ai_once", None),
        ("issue_filter", "_call_ai_once", None),
    ],
)
async def test_sidecar_result_redacted_without_mutating_original(
    monkeypatch, caplog, mode, sidecar_name, session_id
):
    secret = "user-test-key"  # pragma: allowlist secret
    if session_id:
        await storage.save_ai_session_source(session_id, "alice", "p", "user")
    _patch_user_key(monkeypatch, secret)
    original = (
        AIResult(success=True, text=f"analysis mentions {secret}")
        if mode == "success"
        else AIResult(
            success=False,
            text=f"sidecar rejected {secret}",
            error=f"error: {secret}",
        )
    )
    monkeypatch.setattr(
        ai_client, "_call_user_session", AsyncMock(return_value=original)
    )
    if mode == "issue_filter":
        monkeypatch.setattr(issue_matching, "call_ai_once", real_call_ai_once)
        warnings: list[str] = []
        monkeypatch.setattr(
            issue_matching.logger,
            "warning",
            lambda fmt, *args: warnings.append(fmt % args),
        )
        with _as_user("alice"):
            assert (
                await issue_matching.filter_issue_matches_with_ai(
                    "bug", "description", [{"key": "TEST-1"}], "p", "m"
                )
                is None
            )
        assert secret not in str(warnings) and "AI call failed" in str(warnings)
        return

    caller = real_call_ai if sidecar_name == "_call_ai" else real_call_ai_once
    with (
        _as_user("alice"),
        capture_main_logs(caplog, logging.ERROR, logger=_CREDENTIAL_LOGGERS),
    ):
        result = await caller(
            "prompt", ai_provider="p", ai_model="m", session_id=session_id
        )
        logging.getLogger(__name__).error(
            "AI result: %s / %s", result.text, result.error
        )
    assert "AI result:" in caplog.text
    assert secret not in result.text + (result.error or "") + caplog.text
    if mode == "success":
        assert result.text == "analysis mentions [REDACTED]"
        assert original.text == f"analysis mentions {secret}"
    else:
        assert not result.success and result.text and result.error
        assert original.text == f"sidecar rejected {secret}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage,caller_name,session_id,failure,encoding",
    [
        ("prompt", "call_ai", None, "response", "raw"),
        ("prompt", "call_ai", None, "exception", "raw"),
        ("prompt", "call_ai", "existing", "response", "raw"),
        ("prompt", "call_ai", "existing", "exception", "raw"),
        ("prompt", "call_ai_once", None, "response", "url"),
        ("prompt", "call_ai_once", None, "response", "json"),
        ("prompt", "call_ai_once", None, "response", "base64"),
        ("create", "call_ai", None, "response", "raw"),
        ("create", "call_ai", None, "exception", "raw"),
        ("create", "call_ai_once", None, "response", "base64"),
        ("cleanup", "call_ai", None, "exception", "raw"),
    ],
)
async def test_real_sidecar_error_never_logs_user_key(
    make_mock_sidecar,
    caplog,
    capsys,
    mock_selected_key_generation,
    stage,
    caller_name,
    session_id,
    failure,
    encoding,
):
    secret = "review/key"  # pragma: allowlist secret
    encoded = _encode_secret(secret, encoding)
    if session_id:
        await storage.save_ai_session_source(session_id, "alice", "p", "user")

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            if stage == "create":
                if failure == "exception":
                    raise RuntimeError(f"session failed: {encoded}")
                return httpx.Response(400, json={"error": f"rejected {encoded}"})
            return httpx.Response(200, json={"session_id": "created"})
        if request.url.path.endswith("/prompt"):
            if stage == "cleanup":
                return httpx.Response(400, json={"error": "prompt failed"})
            if failure == "exception":
                raise RuntimeError(f"HTTP failure: {encoded}")
            return httpx.Response(400, json={"error": f"rejected {encoded}"})
        if stage == "cleanup" and request.method == "DELETE":
            raise RuntimeError(f"cleanup failed: {encoded}")
        return httpx.Response(204)

    _, requests = await make_mock_sidecar(
        handle, secret=secret, patch_pi=True, patch_internal=True
    )
    caller = real_call_ai if caller_name == "call_ai" else real_call_ai_once
    with capture_main_logs(caplog, logging.DEBUG, logger=_CREDENTIAL_LOGGERS):
        result = await caller(
            "prompt", ai_provider="p", ai_model="m", session_id=session_id, tools=[]
        )
        logging.getLogger(__name__).error(
            "AI failed: %s / %s", result.text, result.error
        )

    assert not result.success and "AI failed:" in caplog.text
    surface = caplog.text + capsys.readouterr().err + result.text + (result.error or "")
    assert secret not in surface and encoded not in surface
    if stage == "create" and failure == "response":
        assert result.text == result.error and result.text.startswith(
            "AI session refused:"
        )
    elif failure == "response" or stage == "create":
        assert result.text == result.error == "AI call failed"
    expected_methods = (
        ["POST"] if stage == "create" or session_id else ["POST", "POST", "DELETE"]
    )
    assert [r.method for r in requests] == expected_methods
    if stage == "create":
        assert result.session_id is None
    elif stage == "cleanup":
        assert result.session_id == "created"
    elif session_id:
        assert all(b"api_key" not in r.content for r in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "existing"])
async def test_real_sidecar_http_error_never_logs_server_key(
    monkeypatch, make_mock_sidecar, caplog, capsys, session_id
):
    """Server-keyed real ``_call_ai`` keeps the key out of logs while preserving cause."""
    secret = "server-test-key-value"  # pragma: allowlist secret
    if session_id:
        await storage.save_ai_session_source(session_id, "alice", "p", "user")

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "created"})
        if request.url.path.endswith("/prompt"):
            return httpx.Response(400, json={"error": f"sidecar rejected {secret}"})
        return httpx.Response(204)

    _, requests = await make_mock_sidecar(
        handle, secret=None, patch_pi=True, patch_internal=True
    )
    monkeypatch.setattr(
        ai_client,
        "server_provider_key_with_generation",
        AsyncMock(return_value=(secret, None)),
    )
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    monkeypatch.setattr(
        ai_client, "_collect_server_redact_keys", AsyncMock(return_value=(secret,))
    )
    with (
        _as_user("alice"),
        capture_main_logs(caplog, logging.DEBUG, logger=_CREDENTIAL_LOGGERS),
    ):
        result = await real_call_ai_once(
            "prompt", ai_provider="p", ai_model="m", session_id=session_id, tools=[]
        )
        logging.getLogger(__name__).error(
            "AI failure: %s / %s", result.text, result.error
        )
    assert not result.success and "AI failure:" in caplog.text
    assert secret not in caplog.text + capsys.readouterr().err
    assert secret not in result.text + (result.error or "")
    assert result.text != "AI call failed" and "sidecar rejected" in result.text
    assert len([r for r in requests if r.url.path == "/sessions"]) == (
        0 if session_id else 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail,expected",
    [
        ("session not found: review%2Fkey", "session not found"),
        ("not authenticated: review%2Fkey", "authentication required"),
        ("Session 3a67c516-a2ea-4cb0-869f-0c81a81932ac not found", "session not found"),
        ("boom", "AI call failed"),
    ],
)
async def test_keyed_failure_preserves_safe_signals_and_transcript_id(
    monkeypatch, detail, expected
):
    _patch_user_key(monkeypatch, "review/key")
    transcript_id = "11111111-2222-3333-4444-555555555555"

    async def failing_user_session(*args, **kwargs):
        result = AIResult(success=False, text=detail, error=detail, session_id="old")
        result.transcript_session_id = transcript_id
        return result

    monkeypatch.setattr(ai_client, "_call_user_session", failing_user_session)
    result = await real_call_ai_once("prompt", ai_provider="p", ai_model="m")
    assert result.success is False
    assert result.text == result.error == expected
    assert result.session_id != transcript_id
    assert getattr(result, "transcript_session_id", None) == transcript_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_id,error_body,expected_ok,expected_text",
    [
        (None, None, True, ""),
        ("existing", None, True, ""),
        ("existing", "authentication required", False, "authentication required"),
    ],
)
async def test_keyed_prompt_http_200_usage_never_logs_encoded_key(
    make_mock_sidecar,
    caplog,
    mock_selected_key_generation,
    session_id,
    error_body,
    expected_ok,
    expected_text,
):
    secret = "review/key"  # pragma: allowlist secret
    encoded = _encode_secret(secret, "base64")
    if session_id:
        await storage.save_ai_session_source(session_id, "alice", "p", "user")

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "created"})
        if request.url.path.endswith("/prompt"):
            payload = {
                "text": "",
                "usage": {"input_tokens": 7, "output_tokens": 3, "note": encoded},
            }
            if error_body:
                payload["error"] = f"{error_body}: {encoded}"
            return httpx.Response(200, json=payload)
        return httpx.Response(204)

    _, requests = await make_mock_sidecar(handle, secret=secret)
    with capture_main_logs(caplog, logging.DEBUG, logger=_CREDENTIAL_LOGGERS):
        result = await real_call_ai(
            "prompt", ai_provider="p", ai_model="m", session_id=session_id, tools=[]
        )
        ai_client.logger.warning("capture control reached caplog")

    assert (result.success, result.text, result.session_id) == (
        expected_ok,
        expected_text,
        session_id or "created",
    )
    if error_body:
        assert result.error == expected_text
    assert (result.usage.input_tokens, result.usage.output_tokens) == (7, 3)
    assert len([r for r in requests if r.url.path == "/sessions"]) == (
        0 if session_id else 1
    )
    assert "capture control reached caplog" in caplog.text
    assert encoded not in caplog.text and secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["raw", "url", "base64", "urlsafe", "json"])
async def test_real_sidecar_success_echo_is_not_logged_or_persisted(
    make_mock_sidecar, tmp_path, caplog, encoding, mock_selected_key_generation
):
    secret = "review/key+é"  # pragma: allowlist secret
    encoded = _encode_secret(secret, encoding)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            assert json.loads(request.content)["api_key"] == secret
            return httpx.Response(200, json={"session_id": "created"})
        if request.url.path.endswith("/prompt"):
            return httpx.Response(
                200,
                json={
                    "text": f"analysis: {encoded} done",
                    "usage": {"input_tokens": 7},
                },
            )
        return httpx.Response(204)

    _, requests = await make_mock_sidecar(handle, secret=secret)
    with capture_main_logs(caplog, logging.DEBUG, logger=_CREDENTIAL_LOGGERS):
        result = await real_call_ai_once(
            "prompt", ai_provider="p", ai_model="m", tools=[]
        )
        logging.getLogger(__name__).info("Analysis: %s", result.text)
    stored = tmp_path / "analysis.txt"
    stored.write_text(result.text)
    assert (result.success, result.text, result.session_id) == (
        True,
        "analysis: [REDACTED] done",
        None,
    )
    assert result.usage.input_tokens == 7
    assert "Analysis: analysis: [REDACTED] done" in caplog.text
    assert encoded not in caplog.text + stored.read_text()
    assert secret not in caplog.text + stored.read_text()
    assert [r.method for r in requests] == ["POST", "POST", "DELETE"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["create_http", "create_exc", "prompt_new", "prompt_resumed"]
)
async def test_failed_chat_redacts_user_key(
    tmp_path,
    monkeypatch,
    make_mock_sidecar,
    caplog,
    mock_selected_key_generation,
    mode,
):
    secret = "review/key"  # pragma: allowlist secret
    encoded = _encode_secret(secret, "base64")
    if mode == "create_exc":
        client = AsyncMock()
        client.create_session.side_effect = ValueError(secret)
        monkeypatch.setattr(chat, "get_sidecar_client", lambda: client)
        _patch_user_key(monkeypatch, secret)
        messages: list[str] = []
        monkeypatch.setattr(
            chat.logger, "warning", lambda fmt, *args: messages.append(fmt % args)
        )
        assert (
            await chat._create_chat_session(
                system_prompt="", ai_provider="p", ai_model="m"
            )
            is None
        )
        assert "_create_chat_session" in messages[0] and secret not in messages[0]
        return

    if mode == "create_http":

        def create_handle(request: httpx.Request) -> httpx.Response:
            assert (
                request.url.path == "/sessions" and secret.encode() in request.content
            )
            return httpx.Response(400, json={"error": f"rejected {encoded}"})

        await make_mock_sidecar(create_handle, secret=secret, patch_chat=True)
        with capture_main_logs(caplog, logging.DEBUG, logger=_CREDENTIAL_LOGGERS):
            assert (
                await chat._create_chat_session(
                    system_prompt="system", ai_provider="p", ai_model="m"
                )
                is None
            )
            chat.logger.warning("capture control reached caplog")
        assert "capture control reached caplog" in caplog.text
        assert encoded not in caplog.text and secret not in caplog.text
        return

    session_id = "existing" if mode == "prompt_resumed" else None
    if session_id:
        await storage.save_ai_session_source(session_id, "alice", "p", "user")

    def prompt_handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "created"})
        if request.url.path.endswith("/prompt"):
            return httpx.Response(400, json={"error": f"sidecar rejected {secret}"})
        return httpx.Response(204)

    _, requests = await make_mock_sidecar(prompt_handle, secret=secret)
    monkeypatch.setattr(chat, "call_ai", real_call_ai)
    with capture_main_logs(caplog, logging.DEBUG, logger=_CREDENTIAL_LOGGERS):
        ok, text, sid = await chat._chat_with_ai_impl(
            message="hello",
            history=[],
            ai_provider="p",
            ai_model="m",
            build_prompt_fn=lambda: "system",
            repo_path=tmp_path,
            session_id=session_id,
        )
        chat.logger.warning("capture control reached caplog")
    assert (ok, text, sid) == (False, "AI call failed", None)
    assert [r.method for r in requests] == (
        ["POST"] if session_id else ["POST", "POST", "DELETE"]
    )
    assert "capture control reached caplog" in caplog.text
    assert secret not in caplog.text + text


@pytest.mark.asyncio
async def test_resumed_session_redaction_rotation_and_lost_session_retry(monkeypatch):
    await storage.create_admin_user("alice")
    old = "old-resume-key"  # pragma: allowlist secret
    await storage.update_user_ai_credential("alice", "p", old)
    await storage.save_ai_session_source("sid", "alice", "p", "user")
    _patch_user_key(monkeypatch, old)
    prompt = AsyncMock(return_value=AIResult(success=True, text=f"echo {old}"))
    monkeypatch.setattr(ai_client, "_call_user_session", prompt)
    with _as_user("alice"):
        result = await real_call_ai(
            "next", ai_provider="p", ai_model="m", session_id="sid"
        )
        assert result.text == "echo [REDACTED]"
        await storage.update_user_ai_credential("alice", "p", "new-resume-key")
        denied = await real_call_ai(
            "next", ai_provider="p", ai_model="m", session_id="sid"
        )
    assert not denied.success and old not in denied.text and prompt.await_count == 1

    # Lost server session retries once with a fresh session.
    monkeypatch.setattr(
        storage, "can_user_use_server_providers", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        storage,
        "get_ai_session_source_with_generation",
        AsyncMock(return_value=("server", None)),
    )
    _patch_user_key(monkeypatch, None)
    sidecar = AsyncMock(
        side_effect=[
            AIResult(success=False, text="Session not found: old key"),
            AIResult(success=True, text="reply", session_id="new"),
        ]
    )
    monkeypatch.setattr(ai_client, "_call_user_session", sidecar)
    monkeypatch.setattr(ai_client, "_call_ai", sidecar)
    monkeypatch.setattr(chat, "call_ai", real_call_ai)
    with _as_user("alice"):
        ok, text, sid = await chat._chat_with_ai_impl(
            message="next",
            history=[],
            ai_provider="p",
            ai_model="m",
            build_prompt_fn=lambda: "system",
            session_id="sid",
        )
    assert (ok, text, sid) == (True, "reply", "new") and sidecar.await_count == 2


@pytest.mark.asyncio
async def test_credential_mutations_require_reviewer(monkeypatch):
    await storage.create_admin_user("alice")
    monkeypatch.setattr(main, "supported_key_providers", AsyncMock(return_value=["p"]))
    monkeypatch.setattr(ai_client, "verify_ai_key", AsyncMock(return_value="accepted"))
    for role in ("viewer", "reviewer", "operator", "admin"):
        request = SimpleNamespace(state=principal_state(username="alice", role=role))
        await main.get_user_ai_credentials(request)
        for mutation in (
            lambda request=request: main.set_user_ai_credential(
                "p",
                main.AiCredentialInput(
                    api_key="valid-value",  # pragma: allowlist secret
                    model="m",
                ),
                request,
            ),
            lambda request=request: main.delete_user_ai_credential("p", request),
        ):
            if role == "viewer":
                with pytest.raises(HTTPException) as exc:
                    await mutation()
                assert exc.value.status_code == 403
            else:
                assert (await mutation()).status_code == 200


@pytest.mark.asyncio
async def test_user_key_sent_only_on_new_session_creation_without_server_fallback(
    tmp_path, monkeypatch, make_mock_sidecar, mock_selected_key_generation
):
    secret = "secret-value"  # pragma: allowlist secret
    _, requests = await make_mock_sidecar(
        lambda _req: httpx.Response(200, json={"session_id": "sid"}),
        secret=secret,
        patch_chat=True,
    )
    assert (
        await chat._create_chat_session(
            system_prompt="system", ai_provider="p", ai_model="m", repo_path=tmp_path
        )
        == "sid"
    )
    assert secret.encode() in requests[0].content

    sidecar_call = AsyncMock(
        return_value=AIResult(success=True, text="reply", session_id="sid")
    )
    monkeypatch.setattr(ai_client, "_call_user_session", sidecar_call)
    monkeypatch.setattr(chat, "call_ai", real_call_ai)
    await real_call_ai("first", ai_provider="p", ai_model="m", session_id=None)
    assert sidecar_call.await_args.kwargs["api_key"] == secret
    await real_call_ai("second", ai_provider="p", ai_model="m", session_id="sid")
    assert "api_key" not in sidecar_call.await_args.kwargs

    ok, text, sid = await chat._chat_with_ai_impl(
        message="next",
        history=[],
        ai_provider="p",
        ai_model="m",
        build_prompt_fn=lambda: "system",
        session_id="sid",
    )
    assert (ok, text, sid) == (True, "reply", "sid")
    assert sidecar_call.await_args.kwargs["session_id"] == "sid"
    assert "api_key" not in sidecar_call.await_args.kwargs

    failing = AsyncMock(side_effect=ValueError("invalid key"))
    monkeypatch.setattr(ai_client, "_call_user_session", failing)
    with pytest.raises(ValueError, match="ValueError: sidecar call failed"):
        await real_call_ai("prompt", ai_provider="p", ai_model="m")
    failing.assert_awaited_once()
    assert failing.await_args.kwargs["api_key"] == secret


@pytest.mark.asyncio
async def test_credential_rotation_scoping_and_noop_semantics(monkeypatch):
    await storage.create_admin_user("alice")
    await storage.create_admin_user("bob")

    async def add_msg(job_id, username, provider, session_id="", **extra):
        return await storage.add_chat_message(
            job_id,
            "assistant",
            "hi",
            username=username,
            ai_provider=provider,
            ai_model="m",
            session_id=session_id,
            **extra,
        )

    # API rotation deletes sidecar session and clears stored chat session_id.
    await storage.update_user_ai_credential("alice", "p", "old")
    await storage.save_ai_session_source("sid", "alice", "p", "user")
    await add_msg("job-api", "alice", "p", "sid")
    monkeypatch.setattr(main, "supported_key_providers", AsyncMock(return_value=["p"]))
    sidecar = AsyncMock()
    monkeypatch.setattr(ai_client, "verify_ai_key", AsyncMock(return_value="accepted"))
    monkeypatch.setattr("pi_sidecar_client.get_sidecar_client", lambda: sidecar)
    request = SimpleNamespace(state=principal_state(username="alice", role="admin"))
    await main.set_user_ai_credential(
        "p",
        main.AiCredentialInput(
            api_key="new-value",  # pragma: allowlist secret
            model="m",
        ),
        request,
    )
    sidecar.delete_session.assert_awaited_once_with("sid")
    assert (await storage.get_chat_messages("job-api", username="alice"))[0][
        "session_id"
    ] == ""

    # Storage rotation invalidates only the owner's target provider sessions.
    for user, provider, sess in (
        ("alice", "p", "alice-p-sid"),
        ("alice", "other", "alice-other-sid"),
        ("bob", "p", "bob-p-sid"),
    ):
        await add_msg("job-scope", user, provider, sess)
    assert await storage.update_user_ai_credential("alice", "p", "rotated") == [
        "alice-p-sid"
    ]
    assert [
        m["session_id"]
        for m in await storage.get_chat_messages("job-scope", username="alice")
    ] == ["", "alice-other-sid"]
    assert (await storage.get_chat_messages("job-scope", username="bob"))[0][
        "session_id"
    ] == "bob-p-sid"
    assert await storage.update_user_ai_credential("alice", "other", "key") == [
        "alice-other-sid"
    ]
    assert await storage.update_user_ai_credential("alice", "other", None) == []
    assert all(
        not m["session_id"]
        for m in await storage.get_chat_messages("job-scope", username="alice")
    )

    # No-op rotation and absent-provider delete keep session and generation.
    await storage.update_user_ai_credential("alice", "p.with/slash", "key")
    gen = await storage.get_user_ai_credential_generation("alice", "p.with/slash")
    await add_msg("job-noop", "alice", "p.with/slash", "sid-slash")
    assert await storage.update_user_ai_credential("alice", "p.with/slash", "key") == []
    assert (
        await storage.get_user_ai_credential_generation("alice", "p.with/slash") == gen
    )
    assert (await storage.get_chat_messages("job-noop", username="alice"))[0][
        "session_id"
    ] == "sid-slash"
    assert await storage.update_user_ai_credential("alice", "absent", None) == []
    assert (
        await storage.get_user_ai_credential_generation("alice", "p.with/slash") == gen
    )
    assert await add_msg("job-noop", "alice", "p.with/slash", credential_generation=gen)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint,generator",
    [
        ("preview_github_issue", "generate_github_issue_content"),
        ("preview_jira_bug", "generate_jira_bug_content"),
        ("preview_feedback", "generate_feedback_preview"),
    ],
)
async def test_preview_endpoints_bind_and_reset_ai_username(
    endpoint, generator, monkeypatch
):
    monkeypatch.setattr(main, "_check_allow_list", lambda request: None)
    monkeypatch.setattr(
        main, "_load_effective_failure", AsyncMock(return_value=(object(), {}, None))
    )
    monkeypatch.setattr(main, "_build_report_context", lambda **kwargs: ("", ""))
    monkeypatch.setattr(main, "_resolve_github_repo_url", lambda settings: "")
    monkeypatch.setattr(main, "_jira_issue_creation_enabled", lambda settings: True)
    monkeypatch.setattr(main, "_require_jira_available", lambda *a, **k: None)
    monkeypatch.setattr(main, "_account_has_profile", AsyncMock(return_value=True))
    if endpoint == "preview_feedback":
        monkeypatch.setattr(
            main, "get_settings", lambda: SimpleNamespace(feedback_enabled=True)
        )
        monkeypatch.setattr(
            main, "_resolve_ai_config_values", lambda *args, **kwargs: ("p", "m")
        )
        monkeypatch.setattr(
            main, "_validate_catalog_pair", AsyncMock(return_value=("p", "m"))
        )

    async def generate(*_args, **_kwargs):
        assert ai_client.ai_username.get() == "alice"
        return {"title": "test", "body": "test"}

    monkeypatch.setattr(main, generator, generate)
    request = SimpleNamespace(
        state=principal_state(username="alice", role="reviewer"),
        is_disconnected=AsyncMock(return_value=False),
    )
    with _as_user("prior"):
        if endpoint == "preview_feedback":
            await main.preview_feedback(
                request, SimpleNamespace(ai_provider=None, ai_model=None)
            )
        else:
            settings = SimpleNamespace(
                enable_github_issues=True,
                jira_server_url="https://jira",
                jira_project_key="",
                jira_api_token=None,
                jira_pat=None,
            )
            result = await getattr(main, endpoint)(
                "job",
                main.PreviewIssueRequest(test_name="failure"),
                request,
                settings=settings,
            )
            assert result["title"] == "test"
        assert ai_client.ai_username.get() == "prior"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["corrupt", "wrong_key", "malformed_map"])
async def test_unreadable_credential_map_refuses_list_set_delete_and_preserves_data(
    monkeypatch, caplog, failure
):
    monkeypatch.setenv("ROOTCOZ_ENCRYPTION_KEY", "original-key")
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "p", "stored-secret")
    if failure == "corrupt":
        ciphertext = "enc:corrupt-secret"
    elif failure == "malformed_map":
        ciphertext = encryption.encrypt_value('["not a map"]')
    else:
        async with storage._connect_db() as db:
            ciphertext = (
                await (
                    await db.execute(
                        "SELECT ai_credentials_enc FROM users WHERE username = 'alice'"
                    )
                ).fetchone()
            )[0]
        monkeypatch.setenv("ROOTCOZ_ENCRYPTION_KEY", "different-key")
    if failure != "wrong_key":
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE users SET ai_credentials_enc = ? WHERE username = ?",
                (ciphertext, "alice"),
            )
            await db.commit()
    monkeypatch.setattr(main, "supported_key_providers", AsyncMock(return_value=["p"]))
    monkeypatch.setattr(ai_client, "verify_ai_key", AsyncMock(return_value="accepted"))
    request = SimpleNamespace(state=principal_state(username="alice", role="admin"))
    new_key = "new-value"  # pragma: allowlist secret
    with capture_main_logs(caplog, logging.WARNING, logger=_CREDENTIAL_LOGGERS):
        for operation in (
            lambda: main.get_user_ai_credentials(request),
            lambda: main.set_user_ai_credential(
                "p", main.AiCredentialInput(api_key=new_key, model="m"), request
            ),
            lambda: main.delete_user_ai_credential("p", request),
        ):
            with pytest.raises(HTTPException) as exc:
                await operation()
            assert (
                exc.value.status_code == 409 and "stored-secret" not in exc.value.detail
            )
    assert "Unreadable user AI credentials; refusing access" in caplog.text
    async with storage._connect_db() as db:
        row = await (
            await db.execute(
                "SELECT ai_credentials_enc, ai_credential_generation "
                "FROM users WHERE username = 'alice'"
            )
        ).fetchone()
    assert row[0] == ciphertext and row[1] == 1
    assert "stored-secret" not in caplog.text and "corrupt-secret" not in caplog.text
    if failure == "wrong_key":
        monkeypatch.setenv("ROOTCOZ_ENCRYPTION_KEY", "original-key")
        assert await storage.get_user_ai_credentials("alice") == {"p": "stored-secret"}


def _override_ambient_providers(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Point ``rootcoz.config.get_settings`` at a copy with the ambient list set.

    ``supported_key_providers()`` imports ``get_settings`` at call time, so
    patching the module attribute reaches it without touching the settings
    memo or process env (other consumers keep the real settings).
    """
    from rootcoz.config import get_settings

    base = get_settings().model_copy(update={"ambient_auth_providers": value})
    monkeypatch.setattr("rootcoz.config.get_settings", lambda: base)


class TestAmbientAuthProviderExclusion:
    """AMBIENT_AUTH_PROVIDERS closes the user-key flow for ADC/ambient providers (#314)."""

    @pytest.mark.asyncio
    async def test_ambient_provider_excluded_despite_sidecar_capability(
        self, monkeypatch
    ):
        """Sidecar claiming key support for an ADC provider must not leak through."""
        client = AsyncMock()
        client.get_providers.return_value = [
            {"provider": "google-vertex-claude", "supportsSessionApiKey": True},
            {"provider": "supported", "supportsSessionApiKey": True},
        ]
        monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)

        _override_ambient_providers(monkeypatch, "google-vertex-claude")
        assert await ai_client.supported_key_providers() == ["supported"]

        # Multiple entries, whitespace, and unknown IDs are tolerated
        _override_ambient_providers(monkeypatch, " a-prov , google-vertex-claude ")
        assert await ai_client.supported_key_providers() == ["supported"]

        # Empty setting disables the filter (upstream reporting trusted)
        _override_ambient_providers(monkeypatch, "")
        assert await ai_client.supported_key_providers() == [
            "google-vertex-claude",
            "supported",
        ]

    @pytest.mark.asyncio
    async def test_ambient_provider_exclusion_is_case_insensitive(self, monkeypatch):
        """A differently-cased stored ID still excludes the registered provider."""
        client = AsyncMock()
        client.get_providers.return_value = [
            {"provider": "google-vertex-claude", "supportsSessionApiKey": True},
            {"provider": "supported", "supportsSessionApiKey": True},
        ]
        monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)

        # Rows saved before the write paths canonicalised carry any spelling.
        _override_ambient_providers(monkeypatch, "Google-Vertex-Claude")

        assert await ai_client.supported_key_providers() == ["supported"]

    @pytest.mark.asyncio
    async def test_ambient_provider_credential_save_rejected(
        self, tmp_path, monkeypatch
    ):
        """Saving a key for an ambient provider 400s before any verification."""
        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "ambient-save.db")
        await storage.init_db()
        await storage.create_admin_user("alice")

        client = AsyncMock()
        client.get_providers.return_value = [
            {"provider": "google-vertex-claude", "supportsSessionApiKey": True},
        ]
        monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
        _override_ambient_providers(monkeypatch, "google-vertex-claude")

        verify = AsyncMock(return_value="accepted")
        monkeypatch.setattr(ai_client, "verify_ai_key", verify)
        request = SimpleNamespace(state=principal_state(username="alice", role="admin"))

        with pytest.raises(HTTPException) as exc_info:
            await main.set_user_ai_credential(
                "google-vertex-claude",
                main.AiCredentialInput(
                    api_key="garbage-key-123",  # pragma: allowlist secret
                    model="claude-vertex-model",
                ),
                request,
            )
        assert exc_info.value.status_code == 400
        # The verification path (which would succeed via ADC with any key)
        # must never be reached for an ambient provider.
        verify.assert_not_awaited()
        assert await storage.get_user_ai_credentials("alice") == {}

    @pytest.mark.asyncio
    async def test_stored_ambient_credential_remains_removable(
        self, tmp_path, monkeypatch
    ):
        """A key stored before the exclusion stays listed and deletable."""
        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "ambient-remove.db")
        await storage.init_db()
        await storage.create_admin_user("alice")
        await storage.update_user_ai_credential(
            "alice", "google-vertex-claude", "old-ambient-key"
        )

        client = AsyncMock()
        client.get_providers.return_value = [
            {"provider": "google-vertex-claude", "supportsSessionApiKey": True},
            {"provider": "supported", "supportsSessionApiKey": True},
        ]
        monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
        _override_ambient_providers(monkeypatch, "google-vertex-claude")

        request = SimpleNamespace(state=principal_state(username="alice", role="admin"))

        # GET unions supported | configured so the stored key stays visible,
        # flagged as no longer accepting user keys
        response = await main.get_user_ai_credentials(request)
        providers = {
            entry["provider"]: (
                entry["configured"],
                entry["supports_user_keys"],
            )
            for entry in json.loads(response.body)["providers"]
        }
        assert providers == {
            "google-vertex-claude": (True, False),
            "supported": (False, True),
        }

        # DELETE is self-service revocation and must not gate on capability
        response = await main.delete_user_ai_credential("google-vertex-claude", request)
        assert response.status_code == 200
        assert await storage.get_user_ai_credentials("alice") == {}

    @pytest.mark.asyncio
    async def test_ambient_user_source_chat_session_unavailable(
        self, tmp_path, monkeypatch
    ):
        """A chat pinned to an ambient provider's user key reports unavailable.

        The session was valid when it started; after the provider joined
        AMBIENT_AUTH_PROVIDERS the next send would 422, so availability must
        drop it first and the user is pointed at starting a new session.
        """
        monkeypatch.setattr(storage, "DB_PATH", tmp_path / "ambient-chat.db")
        monkeypatch.setenv("DB_PATH", str(tmp_path / "ambient-chat.db"))
        from rootcoz.config import clear_settings_cache

        clear_settings_cache()
        await storage.init_db()
        await storage.create_user("chatter")

        client = AsyncMock()
        client.get_providers.return_value = [
            {"provider": "google-vertex-claude", "supportsSessionApiKey": True},
            {"provider": "supported", "supportsSessionApiKey": True},
        ]
        monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
        _override_ambient_providers(monkeypatch, "google-vertex-claude")
        ai_client.clear_provider_eligibility_cache()

        # Credentials first: saving one revokes that provider's existing
        # sessions, so the messages and sources are created afterwards
        await storage.update_user_ai_credential(
            "chatter", "google-vertex-claude", "stored-ambient-key"
        )
        await storage.add_chat_message(
            "job-1",
            "assistant",
            "started",
            username="chatter",
            ai_provider="google-vertex-claude",
            ai_model="claude-vertex-model",
            session_id="sess-ambient",
        )
        await storage.save_ai_session_source(
            "sess-ambient", "chatter", "google-vertex-claude", "user"
        )

        # The stored key alone no longer makes the session usable
        assert await main._available_chat_session("job-1", "chatter") is None

        # A session on a still-supported provider keeps working
        await storage.update_user_ai_credential("chatter", "supported", "stored-key")
        await storage.add_chat_message(
            "job-2",
            "assistant",
            "started",
            username="chatter",
            ai_provider="supported",
            ai_model="supported-model",
            session_id="sess-ok",
        )
        await storage.save_ai_session_source("sess-ok", "chatter", "supported", "user")
        assert await main._available_chat_session("job-2", "chatter") == {
            "ai_provider": "supported",
            "ai_model": "supported-model",
            "credential_source": "user",
        }

        # A failed discovery is "unknown", not "unsupported": the session
        # must survive a transient sidecar outage instead of being retired
        client.get_providers.side_effect = httpx.ConnectError("sidecar down")
        ai_client.clear_provider_eligibility_cache()
        assert await main._available_chat_session("job-2", "chatter") == {
            "ai_provider": "supported",
            "ai_model": "supported-model",
            "credential_source": "user",
        }

    @pytest.mark.asyncio
    async def test_provider_eligibility_probe_is_cached_and_setting_aware(
        self, monkeypatch
    ):
        """The availability probe caches discovery and tracks setting changes."""
        client = AsyncMock()
        client.get_providers.return_value = [
            {"provider": "supported", "supportsSessionApiKey": True}
        ]
        monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
        _override_ambient_providers(monkeypatch, "")
        ai_client.clear_provider_eligibility_cache()

        assert await ai_client.provider_accepts_user_keys("supported") is True
        assert await ai_client.provider_accepts_user_keys("supported") is True
        # One discovery served both reads
        client.get_providers.assert_awaited_once()

        # A settings change invalidates the cache immediately
        _override_ambient_providers(monkeypatch, "supported")
        assert await ai_client.provider_accepts_user_keys("supported") is False
        assert client.get_providers.await_count == 2

        # The uncached save gate still fails closed on discovery errors
        client.get_providers.side_effect = httpx.ConnectError("sidecar down")
        assert await ai_client.supported_key_providers() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "catalog,requested,canonical,expected_providers",
    [
        (
            ["EnMaaS"],
            "enmaas",
            "EnMaaS",
            [{"provider": "EnMaaS", "configured": True, "supports_user_keys": True}],
        ),
        (
            ["Foo", "foo"],
            "foo",
            "foo",
            [
                {"provider": "Foo", "configured": False, "supports_user_keys": True},
                {"provider": "foo", "configured": True, "supports_user_keys": True},
            ],
        ),
    ],
)
async def test_user_credential_case_resolution_and_listing(
    monkeypatch, catalog, requested, canonical, expected_providers
):
    """Canonicalize drifted spellings while keeping case-distinct providers separate (#347)."""
    await storage.create_admin_user("alice")
    monkeypatch.setattr(
        main, "supported_key_providers", AsyncMock(return_value=catalog)
    )
    request = SimpleNamespace(state=principal_state(username="alice", role="reviewer"))

    await storage.update_user_ai_credential(
        "alice", requested, "legacy-key", registered_providers=set(catalog)
    )
    assert json.loads((await main.get_user_ai_credentials(request)).body) == {
        "providers": expected_providers
    }

    await storage.update_user_ai_credential(
        "alice", requested, None, registered_providers=set(catalog)
    )
    verify = AsyncMock(return_value="accepted")
    monkeypatch.setattr(ai_client, "verify_ai_key", verify)
    new_key = "user-canonical-key"  # pragma: allowlist secret
    response = await main.set_user_ai_credential(
        requested, main.AiCredentialInput(api_key=new_key, model="m"), request
    )
    assert response.status_code == 200
    verify.assert_awaited_once_with(canonical, "m", new_key)
    assert await storage.get_user_ai_credentials("alice") == {canonical: new_key}


@pytest.mark.asyncio
async def test_delete_credential_keeps_case_variant_key_when_registry_unknown(
    monkeypatch,
):
    """A malformed ``/providers`` payload must never delete the other spelling."""
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "MyGateway", "upper-key")
    await storage.save_ai_session_source("upper-session", "alice", "MyGateway", "user")

    client = AsyncMock()
    client.get_providers.return_value = [{"provider": "MyGateway"}, None]
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    assert await ai_client.registered_provider_ids() is None

    request = SimpleNamespace(state=principal_state(username="alice", role="admin"))
    response = await main.delete_user_ai_credential("mygateway", request)
    assert response.status_code == 200
    assert await storage.get_user_ai_credentials("alice") == {"MyGateway": "upper-key"}
    assert (
        await storage.get_ai_session_source("upper-session", "alice", "MyGateway")
        == "user"
    )
