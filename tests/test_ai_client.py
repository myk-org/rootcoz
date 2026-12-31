"""Tests for rootcoz.ai_client catalog, credentials, thinking_level, and workspace guard."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote

import aiosqlite
import httpx
import pi_sidecar_client
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from rootcoz import (
    ai_catalog,
    ai_client,
    bug_creation,
    feedback,
    issue_matching,
    main,
    settings_registry,
    storage,
    token_tracking,
)
from rootcoz.ai_client import AIResult, normalize_provider
from rootcoz.ai_client import _call_ai as real_internal_call_ai
from rootcoz.ai_client import call_ai as call_ai_under_test
from rootcoz.ai_client import call_ai_once as real_call_ai_once
from rootcoz.cli.client import RootCozClient
from rootcoz.cli.config import get_server_config
from rootcoz.cli.main import app as cli_app
from rootcoz.config import Settings, clear_db_settings_cache, clear_settings_cache
from rootcoz.models import BaseAnalysisRequest, ChatInitRequest, FeedbackRequest
from rootcoz.rootcoz_repo_settings import RootcozRepoSettings
from tests.conftest import capture_main_logs


@pytest.fixture(autouse=True)
def _clear_model_catalog() -> None:
    ai_client.update_model_catalog(None)


@pytest.fixture(autouse=True)
def _no_host_deployment_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """No host env/manifest key reaches a session apiKey behind a test (#376)."""
    monkeypatch.setattr(ai_client, "deployment_provider_credentials", lambda: None)


def _cat(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    return [{"provider": p, "id": m} for p, m in pairs]


@contextmanager
def _as_user(username: str):
    token = ai_client.ai_username.set(username)
    try:
        yield
    finally:
        ai_client.ai_username.reset(token)


def _mock_server_selection(
    monkeypatch: pytest.MonkeyPatch,
    *,
    server_key: tuple[str | None, int | None] | None = None,
    redact_keys: tuple[str, ...] | None = None,
) -> None:
    sel = ai_catalog.ResolvedAiSelection("openai", "model", "server")
    monkeypatch.setattr(ai_catalog, "resolve_ai_selection", AsyncMock(return_value=sel))
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    if server_key is not None:
        monkeypatch.setattr(
            ai_client,
            "server_provider_key_with_generation",
            AsyncMock(return_value=server_key),
        )
    if redact_keys is not None:
        monkeypatch.setattr(
            ai_client,
            "_collect_server_redact_keys",
            AsyncMock(return_value=redact_keys),
        )


def _mock_session_post_client(payload: dict[str, Any]) -> MagicMock:
    resp = MagicMock(json=MagicMock(return_value=payload))
    client = MagicMock(delete_session=AsyncMock())
    client._client = MagicMock(post=AsyncMock(return_value=resp))
    return client


def _runtime_openai_key() -> str:
    return "sk-proj-" + "a1b2c3d4" * 4


def _runtime_google_key() -> str:
    return "AIza" + "SyA1B2C3" * 4


def _make_sidecar(handler) -> tuple[Any, list[httpx.Request]]:
    """A SidecarClient bound to ``handler`` plus the list of requests it saw."""
    requests: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    client = pi_sidecar_client.SidecarClient(base_url="http://sidecar.invalid")
    client._client = httpx.AsyncClient(
        base_url="http://sidecar.invalid", transport=httpx.MockTransport(_handle)
    )
    return client, requests


def _bind_internal_call_ai(monkeypatch: pytest.MonkeyPatch, client: Any) -> Any:
    """Run the real internal ``_call_ai`` (conftest patches it to deny)."""
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    monkeypatch.setattr(ai_client, "_call_ai", real_internal_call_ai)
    return real_internal_call_ai


async def _run_sidecar_turn(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    prompt_payload: dict[str, Any],
    prompt_status: int = 200,
    **kwargs: Any,
) -> tuple[AIResult, list[httpx.Request]]:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": session_id})
        if request.url.path.endswith("/prompt"):
            return httpx.Response(prompt_status, json=prompt_payload)
        return httpx.Response(204)

    client, requests = _make_sidecar(handle)
    try:
        real_call = _bind_internal_call_ai(monkeypatch, client)
        kwargs.setdefault("tools", [])
        res = await real_call("hello", ai_provider="openai", ai_model="model", **kwargs)
    finally:
        await client.close()
    return res, requests


async def _call_admin_with_sidecar(
    monkeypatch: pytest.MonkeyPatch,
    handler,
    *,
    prompt: str = "next turn",
    once: bool = False,
    **call_kwargs: Any,
) -> tuple[AIResult, list[httpx.Request]]:
    client, requests = _make_sidecar(handler)
    try:
        _bind_internal_call_ai(monkeypatch, client)
        _mock_server_selection(monkeypatch)
        fn = real_call_ai_once if once else call_ai_under_test
        with _as_user("admin"):
            res = await fn(
                prompt, ai_provider="openai", ai_model="model", **call_kwargs
            )
    finally:
        await client.close()
    return res, requests


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status_code = 200
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


# ---------------------------------------------------------------------------
# Provider normalization, restrictions & thinking_level validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        (" OPENAI ", "openai"),
        ("Google", "google"),
        ("  google-vertex-claude  ", "google-vertex-claude"),
    ],
)
def test_normalize_provider(raw: str, canonical: str) -> None:
    assert normalize_provider(raw) == canonical


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("google-vertex-claude", "claude"),
        ("GOOGLE-VERTEX-CLAUDE", "claude"),
        ("google", "gemini"),
        ("google-vertex", "google-vertex"),
        ("openai", "openai"),
        ("anthropic", "anthropic"),
        ("MyGateway", "MyGateway"),
    ],
)
def test_public_provider_name(raw: str, expected: str) -> None:
    assert ai_client.public_provider_name(raw) == expected


def test_google_and_google_vertex_restrictions_stay_independent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restricting active_server_providers to google must not activate google-vertex."""
    ai_client.update_model_catalog(
        _cat(("google", "gemini-2.5-pro"), ("google-vertex", "gemini-2.5-pro"))
    )
    for active, inactive in (("google", "google-vertex"), ("google-vertex", "google")):
        monkeypatch.setattr(
            "rootcoz.config.get_settings",
            lambda a=active: SimpleNamespace(active_server_providers=a),
        )
        assert ai_client.is_server_provider_active(active)
        assert not ai_client.is_server_provider_active(inactive)


@pytest.mark.parametrize(
    ("fn", "args", "expected"),
    [
        (ai_client.normalize_thinking_level, (None,), "off"),
        (ai_client.normalize_thinking_level, ("",), "off"),
        (ai_client.normalize_thinking_level, ("  HIGH ",), "high"),
        (ai_client.validate_optional_thinking_level, (None,), None),
        (ai_client.validate_optional_thinking_level, ("   ",), None),
        (ai_client.validate_optional_thinking_level, ("XHigh",), "xhigh"),
        (ai_client.clamp_thinking_level, ("max", "off"), "off"),
        (ai_client.clamp_thinking_level, ("high", "medium"), "medium"),
        (ai_client.clamp_thinking_level, ("low", "high"), "low"),
        (ai_client.clamp_thinking_level, ("medium", "medium"), "medium"),
        (ai_client.normalize_thinking_level, ("turbo",), ValueError),
        (ai_client.validate_optional_thinking_level, (42,), ValueError),
        (
            BaseAnalysisRequest.model_validate,
            ({"ai_thinking_level": 123},),
            ValidationError,
        ),
        (
            ChatInitRequest.model_validate,
            ({"ai_provider": "openai", "ai_model": "gpt-5", "thinking_level": True},),
            ValidationError,
        ),
        (
            RootcozRepoSettings.model_validate,
            ({"ai_thinking_level": ["high"]},),
            ValidationError,
        ),
    ],
)
def test_thinking_level_normalize_validate_and_clamp(
    fn: Any, args: tuple[Any, ...], expected: Any
) -> None:
    if isinstance(expected, type) and issubclass(expected, Exception):
        match = "Invalid thinking_level" if expected is ValueError else None
        with pytest.raises(expected, match=match):
            fn(*args)
    else:
        assert fn(*args) == expected


# ---------------------------------------------------------------------------
# Auth failure classification & provider discovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Sidecar API key model discovery failed (HTTP 401)", 401),
        ("Sidecar API key model discovery failed (HTTP 403)", 403),
        ("model rejected by provider", None),
        ("provider request 401 timed out", None),
        ("upstream returned 4013 for this model", None),
        ("invalid api key", 401),
        ("API key is invalid", 401),
        ("Incorrect API key provided", 401),
        ("Unauthorized", 401),
        ("Forbidden", 403),
        ("authentication failed", 401),
    ],
)
def test_auth_failure_status_reads_structured_evidence_only(
    message: str, expected: int | None
) -> None:
    assert ai_client.auth_failure_status(RuntimeError(message)) == expected


@pytest.mark.parametrize(
    ("status", "wrapped", "expected"),
    [(401, False, 401), (403, False, 403), (500, False, None), (401, True, 401)],
)
def test_auth_failure_status_http_status_error(
    status: int, wrapped: bool, expected: int | None
) -> None:
    req = httpx.Request("GET", "http://sidecar.test/providers")
    err: Exception = httpx.HTTPStatusError(
        "boom", request=req, response=httpx.Response(status, request=req)
    )
    if wrapped:
        outer = RuntimeError("model discovery failed")
        outer.__cause__ = err
        err = outer
    assert ai_client.auth_failure_status(err) == expected


@pytest.mark.asyncio
async def test_provider_discovery_transport_failure_denies_key_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = AsyncMock()
    client.get_providers.side_effect = httpx.ConnectError("secret from sidecar")
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    assert await ai_client.supported_key_providers() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            [
                {"provider": "Foo", "supportsSessionApiKey": True},
                {"provider": "foo", "supportsSessionApiKey": False},
            ],
            {"Foo", "foo"},
        ),
        (RuntimeError("sidecar down"), None),
        ([None, "bad", {"provider": ""}, {"provider": 7}, {"provider": "Foo"}], None),
        ("providers", None),
        ({"provider": "Foo"}, None),
        (None, None),
        (3, None),
    ],
)
async def test_registered_provider_ids(
    monkeypatch: pytest.MonkeyPatch, response: Any, expected: set[str] | None
) -> None:
    async def get_providers():
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(
        ai_client,
        "get_sidecar_client",
        lambda: SimpleNamespace(get_providers=get_providers),
    )
    assert await ai_client.registered_provider_ids() == expected


# ---------------------------------------------------------------------------
# Catalog building, reasoning propagation & catalog pair resolution
# ---------------------------------------------------------------------------


def test_build_catalog_groups_duplicate_model_ids_by_exact_provider() -> None:
    catalog = [
        {
            "id": "shared-model",
            "name": "OpenAI",
            "provider": "openai",
            "reasoning": True,
        },
        {"id": "gpt-4o", "name": "GPT-4o", "provider": "openai", "reasoning": False},
        {"id": "shared-model", "name": "Anthropic", "provider": "anthropic"},
    ]
    friendly = ai_client.build_friendly_catalog(catalog)
    assert set(friendly) == {"openai", "anthropic"}
    assert friendly["openai"] == [
        {
            "id": "shared-model",
            "name": "OpenAI",
            "provider": "openai",
            "source": "api",
            "reasoning": True,
        },
        {
            "id": "gpt-4o",
            "name": "GPT-4o",
            "provider": "openai",
            "source": "api",
            "reasoning": False,
        },
    ]
    assert friendly["anthropic"] == [
        {
            "id": "shared-model",
            "name": "Anthropic",
            "provider": "anthropic",
            "source": "api",
        }
    ]
    assert "reasoning" not in friendly["anthropic"][0]


@pytest.mark.asyncio
async def test_models_for_api_key_preserves_reasoning() -> None:
    fake_client = MagicMock(
        get_models_for_api_key=AsyncMock(
            return_value={
                "modelListingSupported": True,
                "models": [
                    {"provider": "openai", "id": "o3", "name": "o3", "reasoning": True},
                    {
                        "provider": "openai",
                        "id": "gpt-4o-mini",
                        "name": "4o-mini",
                        "reasoning": False,
                    },
                ],
            }
        )
    )
    with patch.object(ai_client, "get_sidecar_client", return_value=fake_client):
        discovered = await ai_client.models_for_api_key(
            "openai", "dummy-provider-token"
        )
    by_id = {m["id"]: m for m in discovered["models"]}
    assert by_id["o3"]["reasoning"] is True
    assert by_id["gpt-4o-mini"]["reasoning"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cached", "refreshed", "req_provider", "req_model", "expected"),
    [
        (
            None,
            _cat(("google", "gemini-2.5")),
            "gemini",
            "gemini-2.5",
            ("google", "gemini-2.5"),
        ),
        (
            None,
            _cat(("google", "gemini-2.5")),
            "GEMINI",
            "gemini-2.5",
            ("google", "gemini-2.5"),
        ),
        (
            None,
            _cat(("MyGateway", "mygateway/gpt-4o")),
            "mygateway",
            "mygateway/gpt-4o",
            ("MyGateway", "mygateway/gpt-4o"),
        ),
        (
            None,
            _cat(("MyGateway", "mygateway/gpt-4o")),
            "MyGateway",
            "mygateway/gpt-4o",
            ("MyGateway", "mygateway/gpt-4o"),
        ),
        (
            None,
            _cat(("MyGateway", "mygateway/gpt-4o")),
            "MYGATEWAY",
            "mygateway/gpt-4o",
            ("MyGateway", "mygateway/gpt-4o"),
        ),
        (
            None,
            _cat(("openai", "shared-model"), ("cli-cursor", "shared-model")),
            "openai",
            "shared-model",
            ("openai", "shared-model"),
        ),
        (
            _cat(("MyGateway", "mygateway/gpt-4o")),
            _cat(
                ("mygateway", "mygateway/gpt-4o"), ("mygateway", "mygateway/new-model")
            ),
            "mygateway",
            "mygateway/new-model",
            ("mygateway", "mygateway/new-model"),
        ),
        (
            _cat(("MyGateway", "mygateway/gpt-4o")),
            _cat(
                ("MyGateway", "mygateway/gpt-4o"), ("MyGateway", "mygateway/new-model")
            ),
            "mygateway",
            "mygateway/new-model",
            ("MyGateway", "mygateway/new-model"),
        ),
    ],
)
async def test_resolve_catalog_pair_mapping_and_case_adoption(
    monkeypatch: pytest.MonkeyPatch,
    cached: list[dict[str, str]] | None,
    refreshed: list[dict[str, str]],
    req_provider: str,
    req_model: str,
    expected: tuple[str, str],
) -> None:
    ai_client.update_model_catalog(cached)
    monkeypatch.setattr(
        ai_client, "_list_models_raw", AsyncMock(return_value=refreshed)
    )
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    assert await ai_client.resolve_catalog_pair(req_provider, req_model) == expected


_STANDARD_CATALOG = _cat(
    ("google-vertex-claude", "claude-sonnet-4-6"),
    ("google", "gemini-2.5-pro"),
    ("openai", "gpt-5.4"),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("catalog", "req_provider", "req_model"),
    [
        (
            _cat(("google", "gemini-2.5"), ("google-vertex", "gemini-2.5")),
            "gemini",
            "gemini-2.5",
        ),
        (
            _cat(("openai", "shared-model"), ("cli-cursor", "shared-model")),
            "openai",
            "cursor-only-model",
        ),
        *[
            (_STANDARD_CATALOG, removed, "claude-sonnet-4-6")
            for removed in (
                "cursor",
                "cursor-cli",
                "claude-cli",
                "gemini-cli",
                "cli-claude",
                "cli-gemini",
                "cli-cursor",
                "acpx-cursor",
            )
        ],
    ],
)
async def test_resolve_catalog_pair_rejections(
    monkeypatch: pytest.MonkeyPatch,
    catalog: list[dict[str, str]],
    req_provider: str,
    req_model: str,
) -> None:
    ai_client.update_model_catalog(None)
    monkeypatch.setattr(ai_client, "_list_models_raw", AsyncMock(return_value=catalog))
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    with pytest.raises(ValueError, match="Unknown Pi-sidecar provider/model pair"):
        await ai_client.resolve_catalog_pair(req_provider, req_model)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gpt-5", "gpt-5.4"])
async def test_resolve_catalog_pair_refresh_failure_behavior(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    ai_client.update_model_catalog(_cat(("openai", "gpt-5")))
    fetch = AsyncMock(side_effect=RuntimeError("temporary sidecar failure"))
    monkeypatch.setattr(ai_client, "_list_models_raw", fetch)
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    if model == "gpt-5":
        assert await ai_client.resolve_catalog_pair("openai", model) == (
            "openai",
            "gpt-5",
        )
        assert fetch.await_count == 0
    else:
        with pytest.raises(RuntimeError, match="temporary sidecar failure"):
            await ai_client.resolve_catalog_pair("openai", model)


@pytest.mark.asyncio
@pytest.mark.parametrize("admin_catalog", [_cat(("openai", "fresh")), []])
async def test_admin_catalog_update_wins_over_inflight_discovery(
    monkeypatch: pytest.MonkeyPatch, admin_catalog: list[dict[str, str]]
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def discover(_provider: str) -> list[dict[str, str]]:
        started.set()
        await release.wait()
        return _cat(("openai", "stale"))

    monkeypatch.setattr(ai_client, "_list_models_raw", discover)
    discovery = asyncio.create_task(ai_client._get_model_catalog(refresh=True))
    await started.wait()
    ai_client.update_model_catalog(admin_catalog)
    release.set()
    assert await discovery == admin_catalog
    assert await ai_client._get_model_catalog() == admin_catalog


# ---------------------------------------------------------------------------
# call_ai pair pass-through & server session lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "model"),
    [("openai", "gpt-5.4"), ("google-vertex-claude", "claude-sonnet-4-6")],
)
async def test_call_ai_passes_exact_catalog_pair_to_sidecar(
    initialized_db, monkeypatch: pytest.MonkeyPatch, provider: str, model: str
) -> None:
    monkeypatch.setattr(
        ai_client, "_list_models_raw", AsyncMock(return_value=_cat((provider, model)))
    )
    result = AIResult(success=True, text="result")
    call = AsyncMock(return_value=result)
    monkeypatch.setattr(ai_client, "_call_ai", call)
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    with _as_user("admin"):
        assert (
            await call_ai_under_test("prompt", ai_provider=provider, ai_model=model)
            is result
        )
    assert result.credential_source == "server" and result.thinking_level == "off"
    call.assert_awaited_once_with(
        "prompt", ai_provider=provider, ai_model=model, thinking_level="off"
    )


@pytest.mark.asyncio
async def test_server_session_ownership_bootstrap_missing_and_collision(
    initialized_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    ai_client.update_model_catalog(_cat(("openai", "model")))
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    delete = AsyncMock()
    monkeypatch.setattr(
        ai_client, "get_sidecar_client", lambda: AsyncMock(delete_session=delete)
    )

    # 1. Bootstrap admin saves server session source.
    monkeypatch.setattr(
        ai_client,
        "_call_ai",
        AsyncMock(
            return_value=AIResult(success=True, text="reply", session_id="s-boot")
        ),
    )
    with _as_user("admin"):
        res = await call_ai_under_test("prompt", ai_provider="openai", ai_model="model")
    assert res.success and res.text == "reply" and res.credential_source == "server"
    assert await storage.get_ai_session_source("s-boot", "admin", "openai") == "server"

    # 2. Missing normal user fails closed before invoking sidecar.
    call = AsyncMock(
        return_value=AIResult(success=True, text="reply", session_id="s-miss")
    )
    monkeypatch.setattr(ai_client, "_call_ai", call)
    with _as_user("missing"), pytest.raises(LookupError, match="account changed"):
        await call_ai_under_test("prompt", ai_provider="openai", ai_model="model")
    call.assert_not_awaited()
    assert (
        await storage.get_ai_session_source("s-miss", "missing", "openai") == "unknown"
    )

    # 3. Colliding session ID raises without deleting the existing active sidecar session.
    await storage.create_admin_user("alice")
    await storage.save_ai_session_source("existing", "alice", "openai", "server")
    monkeypatch.setattr(
        ai_client,
        "_call_ai",
        AsyncMock(
            return_value=AIResult(success=True, text="reply", session_id="existing")
        ),
    )
    with _as_user("alice"), pytest.raises(ValueError, match="already active"):
        await call_ai_under_test("prompt", ai_provider="openai", ai_model="model")
    delete.assert_not_awaited()
    assert (
        await storage.get_ai_session_source("existing", "alice", "openai") == "server"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("recreate", [False, True])
async def test_server_session_discarded_when_account_changes_during_sidecar_call(
    initialized_db, monkeypatch: pytest.MonkeyPatch, recreate: bool
) -> None:
    await storage.create_admin_user("alice")
    ai_client.update_model_catalog(_cat(("openai", "model")))
    delete = AsyncMock()
    monkeypatch.setattr(
        ai_client, "get_sidecar_client", lambda: AsyncMock(delete_session=delete)
    )
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())

    async def sidecar_call(*_args: object, **_kwargs: object) -> AIResult:
        await storage.delete_user("alice")
        if recreate:
            await storage.create_admin_user("alice")
        return AIResult(success=True, text="reply", session_id="new-session")

    monkeypatch.setattr(ai_client, "_call_ai", sidecar_call)
    with _as_user("alice"), pytest.raises(LookupError, match="account changed"):
        await call_ai_under_test("prompt", ai_provider="openai", ai_model="model")
    delete.assert_awaited_once_with("new-session")
    assert (
        await storage.get_ai_session_source("new-session", "alice", "openai")
        == "unknown"
    )


# ---------------------------------------------------------------------------
# Provider case-drift, variant consolidation & revocation indexes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_ownership_survives_provider_case_drift(initialized_db) -> None:
    await storage.save_ai_session_source(
        "drift-session", "admin", "MyGateway", "server", bootstrap_admin=True
    )
    assert (
        await storage.get_ai_session_source("drift-session", "admin", "mygateway")
        == "server"
    )
    for user, prov in (("admin", "other"), ("mallory", "MyGateway")):
        with pytest.raises(ValueError, match="another user or provider"):
            await storage.get_ai_session_source("drift-session", user, prov)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_provider", "new_provider", "prior_rotations"),
    [
        ("MyGateway", "mygateway", 1),
        ("MyGateway", "mygateway", 2),
        ("ÄGateway", "ägateway", 1),
    ],
)
async def test_key_rotation_revokes_session_across_provider_case_drift(
    initialized_db, old_provider: str, new_provider: str, prior_rotations: int
) -> None:
    await storage.create_admin_user("alice")
    for idx in range(prior_rotations):
        await storage.update_user_ai_credential("alice", old_provider, f"key-{idx}")
    await storage.save_ai_session_source("old-session", "alice", old_provider, "user")
    assert (
        await storage.get_ai_session_source("old-session", "alice", old_provider)
        == "user"
    )

    assert await storage.update_user_ai_credential(
        "alice", new_provider, "new-key", registered_providers={new_provider}
    ) == ["old-session"]
    for spelling in (new_provider, old_provider):
        with pytest.raises(ValueError, match="another user or provider"):
            await storage.get_ai_session_source("old-session", "alice", spelling)

    await storage.save_ai_session_source("new-session", "alice", new_provider, "user")
    assert (
        await storage.get_ai_session_source("new-session", "alice", new_provider)
        == "user"
    )


@pytest.mark.asyncio
async def test_case_distinct_providers_not_conflated(initialized_db) -> None:
    """Out-of-band coexisting case-distinct credentials stay isolated on rotation."""
    await storage.create_admin_user("alice")
    async with aiosqlite.connect(storage.DB_PATH) as db:
        await db.execute(
            "UPDATE users SET ai_credentials_enc = ?, ai_credential_generations = ? WHERE username = ?",
            (
                storage.encrypt_value(
                    json.dumps({"Foo": "foo-key", "foo": "foo-lower-key"})
                ),
                json.dumps({"Foo": 1, "foo": 1}),
                "alice",
            ),
        )
        await db.commit()
    await storage.save_ai_session_source("upper-session", "alice", "Foo", "user")
    await storage.save_ai_session_source("lower-session", "alice", "foo", "user")
    assert await storage.update_user_ai_credential("alice", "foo", "new-lower-key") == [
        "lower-session"
    ]
    with pytest.raises(ValueError, match="another user or provider"):
        await storage.get_ai_session_source("lower-session", "alice", "foo")
    assert (
        await storage.get_ai_session_source("upper-session", "alice", "Foo") == "user"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "registered", "expected_creds"),
    [
        ("both_registered", {"Foo", "foo"}, {"Foo": "old-key", "foo": "new-key"}),
        ("old_unregistered", {"foo"}, {"foo": "new-key"}),
        ("unknown_registration", None, {"Foo": "old-key", "foo": "new-key"}),
    ],
)
async def test_provider_variant_consolidation_by_registration(
    initialized_db,
    mode: str,
    registered: set[str] | None,
    expected_creds: dict[str, str],
) -> None:
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential(
        "alice", "Foo", "old-key", registered_providers={"Foo"}
    )
    await storage.save_ai_session_source("upper-session", "alice", "Foo", "user")
    await storage.update_user_ai_credential(
        "alice", "foo", "new-key", registered_providers=registered
    )
    assert await storage.get_user_ai_credentials("alice") == expected_creds

    if mode == "both_registered":
        await storage.save_ai_session_source("lower-session", "alice", "foo", "user")
        assert await storage.update_user_ai_credential(
            "alice", "foo", "rotated-key", registered_providers=registered
        ) == ["lower-session"]
        with pytest.raises(ValueError, match="another user or provider"):
            await storage.get_ai_session_source("lower-session", "alice", "foo")
        assert (
            await storage.get_ai_session_source("upper-session", "alice", "Foo")
            == "user"
        )
    elif mode == "unknown_registration":
        assert (
            await storage.get_ai_session_source("upper-session", "alice", "Foo")
            == "user"
        )


@pytest.mark.asyncio
async def test_revocation_discovery_indexes_exist(initialized_db) -> None:
    async with aiosqlite.connect(storage.DB_PATH) as db:
        rows = await (
            await db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        ).fetchall()
    names = {r[0] for r in rows}
    assert {
        "idx_chat_messages_user_provider_session",
        "idx_ai_session_sources_user",
    } <= names


# ---------------------------------------------------------------------------
# Chat error formatting & _prompt_safely usage flags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_error", "kwargs", "must_contain", "must_not_contain"),
    [
        (
            "Client error '400 Bad Request' for url 'http://127.0.0.1:9100/sessions'",
            {"is_admin": True, "ai_provider": "cursor"},
            ("cursor",),
            ("session expired",),
        ),
        ("Session xyz not found", {}, ("session expired",), ()),
        (
            "Session 401 not found",
            {"is_admin": True, "ai_provider": "EnMaaS"},
            ("session expired",),
            (),
        ),
        (
            "Error: Authentication required",
            {"is_admin": True, "ai_provider": "claude"},
            ("claude", "server settings"),
            (),
        ),
        (
            "Error: not authenticated",
            {"is_admin": False, "ai_provider": "gemini"},
            ("gemini", "administrator"),
            (),
        ),
    ],
)
def test_format_chat_ai_user_error(
    raw_error: str,
    kwargs: dict[str, Any],
    must_contain: tuple[str, ...],
    must_not_contain: tuple[str, ...],
) -> None:
    msg = ai_client.format_chat_ai_user_error(raw_error, **kwargs).lower()
    assert all(n in msg for n in must_contain)
    assert all(f not in msg for f in must_not_contain)


@pytest.mark.parametrize(
    "raw_error",
    [
        "401 invalid API key",
        "Error: 401 invalid API key (key=sk-secret-999999 at https://gateway.internal/v1)",
        "401 status code (no body)",
        '{"error":{"code":"invalid_api_key","message":"Incorrect API key provided: sk-secret-999999"}}',
        "Upstream returned API key rejected for sk-secret-999999",
        '{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}',
        "400 INVALID_ARGUMENT: API_KEY_INVALID (API key not valid)",
        "Client error '401 Unauthorized' for url 'http://127.0.0.1:9100/sessions/abc/prompt'",
        "HTTP 401: Unauthorized",
        "status_code=401",
        '{"statusCode":401,"message":"Access denied"}',
        '{"code":"401","message":"Access denied due to invalid subscription key or wrong API endpoint."}',
        "403 Your API key was reported as leaked",
        "HTTP 429 Too Many Requests; 401 Unauthorized",
        "HTTP 429 Too Many Requests\n401 Unauthorized",
        "HTTP 429 Too Many Requests 401 Unauthorized",
        "Unauthorized",
        "Error: Unauthorized",
    ],
)
def test_format_chat_ai_user_error_upstream_401_and_invalid_key_non_echoing(
    monkeypatch: pytest.MonkeyPatch, raw_error: str
) -> None:
    monkeypatch.setattr(ai_client, "_model_catalog_cache", None)

    admin_msg = ai_client.format_chat_ai_user_error(
        raw_error,
        is_admin=True,
        ai_provider="EnMaaS",
        ai_model="rits/zai-org/glm-5-3",
    )
    assert admin_msg == (
        "EnMaaS authentication failed. Check provider credentials in "
        "Server Settings → Analysis."
    )
    assert "sk-secret-999999" not in admin_msg
    assert "gateway.internal" not in admin_msg

    user_msg = ai_client.format_chat_ai_user_error(
        raw_error,
        is_admin=False,
        ai_provider="EnMaaS",
        ai_model="rits/zai-org/glm-5-3",
    )
    assert user_msg == "EnMaaS authentication failed. Contact an administrator."
    assert "sk-secret-999999" not in user_msg
    assert "Server Settings" not in user_msg

    personal_msg = ai_client.format_chat_ai_user_error(
        raw_error,
        is_admin=False,
        ai_provider="EnMaaS",
        ai_model="rits/zai-org/glm-5-3",
        credential_source="user",
    )
    assert personal_msg == (
        "EnMaaS authentication failed. Check your API key in Profile Settings."
    )
    assert "sk-secret-999999" not in personal_msg


@pytest.mark.parametrize(
    ("input_provider", "expected_label"),
    [
        ("enmaas", "EnMaaS"),
        ("", "AI"),
    ],
)
def test_format_chat_ai_user_error_resolves_canonical_provider_casing_from_cache(
    monkeypatch: pytest.MonkeyPatch, input_provider: str, expected_label: str
) -> None:
    monkeypatch.setattr(
        ai_client,
        "_model_catalog_cache",
        [{"provider": "EnMaaS", "id": "rits/zai-org/glm-5-3"}],
    )
    msg = ai_client.format_chat_ai_user_error(
        "401 invalid API key",
        is_admin=True,
        ai_provider=input_provider,
    )
    assert msg == (
        f"{expected_label} authentication failed. Check provider credentials in "
        "Server Settings → Analysis."
    )


@pytest.mark.parametrize(
    "raw_error",
    [
        "Client error '400 Bad Request' for url 'http://127.0.0.1:9100/sessions/401/prompt'",
        "Connection refused on port 40100",
        "Request req-401-xyz timed out after 401ms",
        "Request timed out after 401 ms",
        "401 ms elapsed before timeout",
        "Context window exceeded by 401 tokens",
        "HTTP 429 Too Many Requests: Limit 1000, Requested 401.",
        "HTTP 429: upstream mentioned unauthorized retry policy",
        "Model output discussed unauthorized behavior",
        "Upstream err_401 happened",
    ],
)
def test_format_chat_ai_user_error_401_substrings_do_not_false_positive(
    raw_error: str,
) -> None:
    assert (
        ai_client.format_chat_ai_user_error(
            raw_error, is_admin=True, ai_provider="EnMaaS"
        )
        == "AI call failed. Please try again."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra_usage", "expected_partial"),
    [({"cost_partial": True}, True), ({}, False)],
)
async def test_prompt_safely_cost_partial_flag(
    extra_usage: dict[str, Any], expected_partial: bool
) -> None:
    usage = {
        "input_tokens": 10,
        "output_tokens": 5,
        "cost_usd": 0.02,
        "duration_ms": 100,
        **extra_usage,
    }
    client = AsyncMock()
    client._client.post = AsyncMock(
        return_value=_FakeResponse({"text": "answer", "usage": usage})
    )
    result = await ai_client._prompt_safely(client, "s-1", "hi", None)
    assert result.success is True and result.usage is not None
    assert (
        result.usage.cost_partial is expected_partial and result.usage.cost_usd == 0.02
    )


# ---------------------------------------------------------------------------
# #569: turn usability, cancellation, redaction, and generation tracking.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "accept_turn", "expected_success"),
    [
        ("stop", None, True),
        ("end_turn", None, True),
        ("stop", lambda _t: True, True),
        ("end_turn", lambda _t: True, True),
        ("stop", lambda _t: False, False),
        ("end_turn", lambda _t: False, False),
        (None, lambda _t: True, True),
        (None, None, False),
        (None, lambda _t: False, False),
        ("error", lambda _t: True, False),
        ("aborted", lambda _t: True, False),
    ],
)
async def test_error_bearing_turn_usability(
    monkeypatch: pytest.MonkeyPatch, stop_reason, accept_turn, expected_success
) -> None:
    payload: dict[str, Any] = {
        "text": "a complete answer",
        "error": "503 Service Unavailable",
    }
    if stop_reason is not None:
        payload["stop_reason"] = stop_reason
    result, requests = await _run_sidecar_turn(
        monkeypatch, session_id="s-new", prompt_payload=payload, accept_turn=accept_turn
    )
    assert result.success is expected_success
    if expected_success:
        assert (
            result.text == "a complete answer"
            and result.error == "503 Service Unavailable"
        )
        assert [r.method for r in requests] == ["POST", "POST"]
        assert (
            result.session_id == "s-new"
            and getattr(result, "stop_reason", None) == stop_reason
        )
    else:
        assert result.text == "503 Service Unavailable"
        assert [r.method for r in requests] == ["POST", "POST", "DELETE"]
        assert result.session_id is None and result.transcript_session_id == "s-new"


@pytest.mark.asyncio
async def test_error_bearing_turn_validator_exception_fails_closed_on_normal_stop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(_text: str) -> bool:
        raise RuntimeError("validator exploded")

    with capture_main_logs(caplog, logging.WARNING, logger=ai_client.logger):
        result, requests = await _run_sidecar_turn(
            monkeypatch,
            session_id="s-boom",
            prompt_payload={
                "text": "degraded",
                "error": "502 Bad Gateway",
                "stop_reason": "stop",
            },
            accept_turn=_boom,
        )
    assert result.success is False and result.text == "502 Bad Gateway"
    assert [r.method for r in requests] == ["POST", "POST", "DELETE"]
    assert result.session_id is None and "validator raised" in caplog.text


@pytest.mark.asyncio
async def test_run_session_prompt_deletes_created_session_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleanup_started, allow_cleanup_finish = asyncio.Event(), asyncio.Event()
    cleanup_completed, deleted_sessions, events = False, [], []

    async def cancelling_prompt(*_args, **_kwargs):
        raise asyncio.CancelledError()

    async def slow_delete(_client, session_id: str) -> None:
        nonlocal cleanup_completed
        events.append(f"delete:{session_id}")
        deleted_sessions.append(session_id)
        cleanup_started.set()
        await allow_cleanup_finish.wait()
        cleanup_completed = True

    def _handle(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "s-cancel-mid-prompt"})
        if r.method == "POST" and r.url.path == "/sessions/s-cancel-mid-prompt/abort":
            events.append("abort")
            return httpx.Response(204)
        return httpx.Response(204)

    client, requests = _make_sidecar(_handle)
    monkeypatch.setattr(ai_client, "_prompt_safely", cancelling_prompt)
    monkeypatch.setattr(ai_client, "delete_ai_session", slow_delete)
    try:
        real_call = _bind_internal_call_ai(monkeypatch, client)
        task = asyncio.create_task(
            real_call("hello", ai_provider="openai", ai_model="model", tools=[])
        )
        await cleanup_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        allow_cleanup_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await client.close()
    assert events == ["abort", "delete:s-cancel-mid-prompt"]
    assert any(
        r.method == "POST" and r.url.path == "/sessions/s-cancel-mid-prompt/abort"
        for r in requests
    )
    assert deleted_sessions == ["s-cancel-mid-prompt"] and cleanup_completed is True


@pytest.mark.asyncio
async def test_run_session_prompt_deletes_session_cancelled_during_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_started, allow_create_finish = asyncio.Event(), asyncio.Event()
    requests: list[httpx.Request] = []
    prompt_called = False

    async def _handle(r: httpx.Request) -> httpx.Response:
        requests.append(r)
        if r.method == "POST" and r.url.path == "/sessions":
            create_started.set()
            await allow_create_finish.wait()
            return httpx.Response(200, json={"session_id": "s-cancel-during-create"})
        return httpx.Response(204)

    async def unexpected_prompt(*_args, **_kwargs):
        nonlocal prompt_called
        prompt_called = True
        raise AssertionError("prompt must not be sent after cancellation during create")

    client = pi_sidecar_client.SidecarClient(base_url="http://sidecar.invalid")
    client._client = httpx.AsyncClient(
        base_url="http://sidecar.invalid", transport=httpx.MockTransport(_handle)
    )
    monkeypatch.setattr(ai_client, "_prompt_safely", unexpected_prompt)
    pending_before = set(ai_client._PENDING_CANCELLED_CLEANUPS)
    reapers: set[asyncio.Task[None]] = set()
    try:
        real_call = _bind_internal_call_ai(monkeypatch, client)
        task = asyncio.create_task(
            real_call("hello", ai_provider="openai", ai_model="model", tools=[])
        )
        await create_started.wait()
        task.cancel()
        # Cancellation must propagate immediately while POST /sessions is still
        # blocked so callers (e.g. job deletion) never wait on sidecar setup.
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        reapers = ai_client._PENDING_CANCELLED_CLEANUPS - pending_before
        assert len(reapers) == 1
        assert [(r.method, r.url.path) for r in requests] == [("POST", "/sessions")]

        allow_create_finish.set()
        await asyncio.gather(*reapers)
    finally:
        allow_create_finish.set()
        if reapers:
            await asyncio.gather(*reapers, return_exceptions=True)
        await client.close()

    assert reapers.isdisjoint(ai_client._PENDING_CANCELLED_CLEANUPS)
    assert prompt_called is False
    assert [(r.method, r.url.path) for r in requests] == [
        ("POST", "/sessions"),
        ("POST", "/sessions/s-cancel-during-create/abort"),
        ("DELETE", "/sessions/s-cancel-during-create"),
    ]


@pytest.mark.asyncio
async def test_call_ai_once_post_turn_cancel_reaps_delete_and_records_usage(
    initialized_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "s-cancel-post-turn"
    delete_started, allow_delete_finish = asyncio.Event(), asyncio.Event()
    requests: list[httpx.Request] = []
    recorded: list[AIResult] = []

    async def _handle(r: httpx.Request) -> httpx.Response:
        requests.append(r)
        if r.method == "POST" and r.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": session_id})
        if r.method == "POST" and r.url.path == f"/sessions/{session_id}/prompt":
            return httpx.Response(
                200,
                json={
                    "text": "Title\n\nBody",
                    "usage": {"input_tokens": 12, "output_tokens": 5},
                },
            )
        if r.method == "DELETE" and r.url.path == f"/sessions/{session_id}":
            delete_started.set()
            await allow_delete_finish.wait()
            return httpx.Response(204)
        return httpx.Response(204)

    async def _record_usage(res: AIResult) -> None:
        recorded.append(res)

    client = pi_sidecar_client.SidecarClient(base_url="http://sidecar.invalid")
    client._client = httpx.AsyncClient(
        base_url="http://sidecar.invalid", transport=httpx.MockTransport(_handle)
    )
    _bind_internal_call_ai(monkeypatch, client)
    _mock_server_selection(monkeypatch, server_key=(None, None), redact_keys=())
    pending_before = set(ai_client._PENDING_CANCELLED_CLEANUPS)
    task: asyncio.Task[AIResult] | None = None
    try:
        with _as_user("admin"):
            task = asyncio.create_task(
                real_call_ai_once(
                    "hello",
                    ai_provider="openai",
                    ai_model="model",
                    tools=[],
                    thinking_level=ai_client.DEFAULT_THINKING_LEVEL,
                    record_usage=_record_usage,
                )
            )
        await asyncio.wait_for(delete_started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)

        allow_delete_finish.set()
        pending = ai_client._PENDING_CANCELLED_CLEANUPS - pending_before
        assert pending
        await asyncio.wait_for(asyncio.gather(*pending), timeout=2.0)
    finally:
        allow_delete_finish.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        leftover = ai_client._PENDING_CANCELLED_CLEANUPS - pending_before
        if leftover:
            await asyncio.gather(*leftover, return_exceptions=True)
        await client.close()

    assert [(r.method, r.url.path) for r in requests] == [
        ("POST", "/sessions"),
        ("POST", f"/sessions/{session_id}/prompt"),
        ("DELETE", f"/sessions/{session_id}"),
    ]
    assert len(recorded) == 1
    assert recorded[0].success is True
    assert recorded[0].text == "Title\n\nBody"
    assert recorded[0].credential_source == "server"
    assert recorded[0].transcript_session_id == session_id
    assert recorded[0].session_id is None
    assert recorded[0].thinking_level == ai_client.DEFAULT_THINKING_LEVEL
    assert ai_client._PENDING_CANCELLED_CLEANUPS == pending_before


@pytest.mark.asyncio
async def test_completed_turn_over_2048_chars_and_unusable_turns(
    initialized_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_answer = "x" * 5000
    ok_res, _ = await _run_sidecar_turn(
        monkeypatch,
        session_id="s-long",
        prompt_payload={
            "text": long_answer,
            "error": "503 Service Unavailable",
            "stop_reason": "stop",
        },
    )
    assert (
        ok_res.success is True
        and ok_res.text == long_answer
        and "omitted" not in ok_res.text
    )

    bad_res, _ = await _run_sidecar_turn(
        monkeypatch,
        session_id="s-unusable",
        prompt_payload={"text": "", "error": "503 unavailable"},
    )
    assert bad_res.success is False and bad_res.session_id is None
    assert await storage.get_ai_session_source("s-unusable", "", "openai") == "unknown"

    err_res, requests = await _run_sidecar_turn(
        monkeypatch,
        session_id="s-503",
        prompt_payload={"error": "upstream unavailable"},
        prompt_status=503,
    )
    assert err_res.success is False and err_res.status_code == 503
    assert err_res.text == "upstream unavailable" and err_res.session_id is None
    assert [r.method for r in requests] == ["POST", "POST", "DELETE"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("partial_text", "detail", "expected"),
    [
        ("Let me look at the logs...", "Session 6f2a not found", "session not found"),
        (
            "Let me look at the logs...",
            "not authenticated: review%2Fkey",
            "authentication required",
        ),
        (
            "Let me look at the logs...",
            "401 Unauthorized: sk-user-secret",
            "authentication required",
        ),
        (
            "Let me look at the logs...",
            "401 status code (no body)",
            "authentication required",
        ),
        (
            "Let me look at the logs...",
            "HTTP 401: invalid_api_key",
            "authentication required",
        ),
        (
            "Let me look at the logs...",
            '{"statusCode":401,"message":"denied"}',
            "authentication required",
        ),
        (
            "Let me look at the logs...",
            '{"code":"401","message":"bad subscription"}',
            "authentication required",
        ),
        (
            "Let me look at the logs...",
            "403 Your API key was reported as leaked",
            "authentication required",
        ),
        (
            "Let me look at the logs...",
            "HTTP 429 Too Many Requests; 401 Unauthorized",
            "authentication required",
        ),
        (
            "Let me look at the logs...",
            "HTTP 429 Too Many Requests: Limit 1000, Requested 401.",
            "AI call failed",
        ),
        (
            'Example error payload: {"statusCode":401}',
            "HTTP 429 Too Many Requests",
            "AI call failed",
        ),
        ("Let me look at the logs...", "upstream said no", "AI call failed"),
    ],
)
async def test_user_credential_failure_tokens_survive_partial_narration(
    monkeypatch: pytest.MonkeyPatch, partial_text: str, detail: str, expected: str
) -> None:
    sel = ai_catalog.ResolvedAiSelection("openai", "model", "user")
    monkeypatch.setattr(ai_catalog, "resolve_ai_selection", AsyncMock(return_value=sel))
    monkeypatch.setattr(ai_client, "session_key", AsyncMock(return_value="user-key-1"))
    monkeypatch.setattr(
        ai_client,
        "_call_user_session",
        AsyncMock(
            return_value=AIResult(
                success=False,
                text=partial_text,
                error=detail,
                session_id="s-user",
            )
        ),
    )
    result = await real_call_ai_once("prompt", ai_provider="openai", ai_model="model")
    assert result.text == expected and result.error == expected


@pytest.mark.asyncio
async def test_server_turn_warning_and_failure_keep_sanitized_causes(
    initialized_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    openai_key, google_key = _runtime_openai_key(), _runtime_google_key()
    _mock_server_selection(monkeypatch, server_key=(None, None), redact_keys=())

    # Completed server turn keeps full >2048-char answer while sanitizing error warning.
    long_answer = "y" * 4000
    monkeypatch.setattr(
        ai_client,
        "_call_ai",
        AsyncMock(
            return_value=AIResult(
                success=True,
                text=long_answer,
                error=f"Incorrect API key provided: {openai_key} at https://api.example.test/v1?key={google_key}",
                session_id="s-warn",
            )
        ),
    )
    warn_res = await real_call_ai_once("prompt", ai_provider="openai", ai_model="model")
    assert (
        warn_res.success is True
        and warn_res.text == long_answer
        and warn_res.error is not None
    )
    assert openai_key not in warn_res.error and google_key not in warn_res.error
    assert "Incorrect API key provided" in warn_res.error

    # Failed server turn keeps sanitized cause (not generic "AI call failed") without secrets or ANSI.
    detail = (
        f"\x1b[31m503 Service Unavailable\x1b[0m: Incorrect API key provided: "
        f"{openai_key}, masked {openai_key[:11]}****{openai_key[-4:]}, "
        f"gsk_{'z' * 20}, xai-{'q' * 20}, csk_{'w' * 20}, "
        f"see https://api.example.test/v1?key={google_key}"
    )
    monkeypatch.setattr(
        ai_client,
        "_call_ai",
        AsyncMock(
            return_value=AIResult(
                success=False, text=detail, error=detail, status_code=503
            )
        ),
    )
    fail_res = await real_call_ai_once("prompt", ai_provider="openai", ai_model="model")
    assert fail_res.success is False and fail_res.text != "AI call failed"
    assert "503 Service Unavailable" in fail_res.text and "\x1b" not in fail_res.text
    diag = ai_client.format_ai_diagnostic(fail_res)
    assert "503 Service Unavailable" in diag
    for secret in (openai_key, google_key):
        assert secret not in fail_res.text and secret not in diag
    assert (
        ai_client.format_ai_diagnostic(
            AIResult(
                success=False,
                text="upstream refused",
                error="upstream refused",
                status_code=503,
            )
        )
        == "HTTP 503: upstream refused"
    )


@pytest.mark.asyncio
async def test_collect_server_redact_keys_cold_catalog_and_manifest(
    initialized_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ambient, literal, referenced = (
        "sk-ambient" + "9" * 20,
        "literal-manifest-" + "m" * 20,
        "referenced-manifest-" + "r" * 20,
    )
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "openai": {"apiKey": literal},
                    "mygateway": {"apiKey": "$CUSTOM_GATEWAY_KEY"},
                }
            }
        )
    )
    monkeypatch.setenv("OPENAI_API_KEY", ambient)
    monkeypatch.setenv("CUSTOM_GATEWAY_KEY", referenced)
    monkeypatch.setattr(ai_client, "_sidecar_agent_dir", lambda: agent_dir)
    ai_client.update_model_catalog(None)

    assert ambient in await ai_client._collect_server_redact_keys("openai")
    assert literal in await ai_client._collect_server_redact_keys("openai")
    assert referenced in await ai_client._collect_server_redact_keys("mygateway")


def test_scrub_answer_and_sanitize_diagnostic_behavior() -> None:
    """Separators, line shapes, length bounds, control chars, and encoded key redaction."""
    assert ai_client._scrub_answer("step\tone") == "step one"
    assert ai_client._scrub_answer("a\t\tb\x0bc\x1fd") == "a b c d"
    assert ai_client._scrub_answer("log:\n    expected 1") == "log:\n    expected 1"
    assert ai_client._scrub_answer("a\x00b\u200bc") == "abc"
    assert (
        ai_client._sanitize_diagnostic("said:\texpected\t1", ()) == "said: expected 1"
    )

    payload = (
        f"\x1b[31mfailed\x1b[0m with {_runtime_openai_key()} "
        "at https://api.example.test/v1?key=abc\t\nnext"
    )
    answer = ai_client._scrub_answer(payload)
    diagnostic = ai_client._sanitize_diagnostic(payload, ())
    assert diagnostic is not None and "\n" in answer and "\n" not in diagnostic
    assert _runtime_openai_key() not in answer and "\x1b" not in answer
    assert _runtime_openai_key() not in diagnostic and "\x1b" not in diagnostic

    long_text = "a" * 4000
    assert (
        ai_client._sanitize_diagnostic(long_text, ("some-key",))
        == "[error detail omitted]"
    )
    bounded = ai_client._sanitize_diagnostic(long_text, ())
    assert bounded is not None and len(bounded) <= ai_client.MAX_ERROR_DETAIL_LENGTH
    assert ai_client._sanitize_diagnostic(None) is None

    for raw in (
        "\x1b[31mred\x1b[0m",
        "a\x00b",
        "a\x85b",
        "a\u2028b",
        "a\u2029b",
        "a\r\nb",
        "\x1b]0;title\x07after",
    ):
        cleaned = ai_client._sanitize_diagnostic(raw, ())
        assert cleaned is not None and "\n" not in cleaned
        assert all(ch.isprintable() or ch == " " for ch in cleaned)
        assert "[31m" not in cleaned and "title" not in cleaned

    key = "srv\u00e9-key/with+special"
    for rendering in {
        key,
        json.dumps(key, ensure_ascii=True)[1:-1],
        quote(key, safe=""),
        base64.b64encode(key.encode()).decode(),
    }:
        cleaned = ai_client._sanitize_diagnostic(f"upstream said {rendering}", (key,))
        assert cleaned is not None and rendering not in cleaned and key not in cleaned


@pytest.mark.asyncio
async def test_server_source_exception_keeps_a_sanitized_cause_without_keys() -> None:
    async def _failing_call(**_kwargs: Any) -> AIResult:
        raise RuntimeError(
            "connect failed to https://user:hunter2@sidecar.test/v1"  # pragma: allowlist secret
        )

    with pytest.raises(RuntimeError) as raised:
        await ai_client._call_with_safe_error(
            _failing_call,
            credential_source="server",
            ai_provider="openai",
            ai_model="model",
        )
    assert "connect failed to" in str(raised.value) and "hunter2" not in str(
        raised.value
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_id", "session_generation", "expect_resume"),
    [("legacy-session", None, True), ("rotated-session", 3, False)],
)
async def test_server_session_resume_generation_check(
    initialized_db,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    session_id: str,
    session_generation: int | None,
    expect_resume: bool,
) -> None:
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO server_ai_providers (provider, api_key_enc, generation) VALUES (?, ?, ?)",
            ("openai", "not-a-real-ciphertext", 7),
        )
        await db.execute(
            "INSERT INTO ai_session_sources (session_id, username, provider,"
            " credential_source, credential_generation, server_credential_generation)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, "admin", "openai", "server", 0, session_generation),
        )
        await db.commit()

    with capture_main_logs(caplog, logging.DEBUG, logger="rootcoz.storage"):
        result, requests = await _call_admin_with_sidecar(
            monkeypatch,
            lambda r: (
                httpx.Response(200, json={"text": "the answer"})
                if r.url.path == f"/sessions/{session_id}/prompt"
                else httpx.Response(204)
            ),
            session_id=session_id,
        )
    if expect_resume:
        assert result.success is True and result.text == "the answer"
        assert [r.url.path for r in requests] == [f"/sessions/{session_id}/prompt"]
        assert "untracked server session (legacy or ambient)" in caplog.text
        assert (
            await storage.get_ai_session_source(session_id, "admin", "openai")
            == "server"
        )
    else:
        assert result.success is False and result.text == "AI session unavailable"
        assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text_template", "error_template", "expected_signal"),
    [
        (
            "Incorrect API key provided: {key}",
            "Incorrect API key provided: {key}",
            "authentication required",
        ),
        (
            "401 invalid API key ({key})",
            "401 invalid API key ({key})",
            "authentication required",
        ),
        (
            'Example error payload: {{"statusCode":401}} ({key})',
            "HTTP 429 Too Many Requests",
            "AI call failed",
        ),
        (
            "Upstream gateway error echoing {key}",
            "Upstream gateway error echoing {key}",
            "AI call failed",
        ),
    ],
)
async def test_server_key_rotated_mid_turn_fails_closed(
    initialized_db,
    monkeypatch: pytest.MonkeyPatch,
    text_template: str,
    error_template: str,
    expected_signal: str,
) -> None:
    old_key = "server-key-" + "o" * 20  # pragma: allowlist secret
    await storage.set_server_ai_credential("openai", old_key, "admin")
    delete = AsyncMock()
    raw_text = text_template.format(key=old_key)
    raw_error = error_template.format(key=old_key)

    async def rotate_then_fail(*_args: Any, **_kwargs: Any) -> AIResult:
        await storage.set_server_ai_credential("openai", "rotated-" + "n" * 20, "admin")
        return AIResult(
            success=False,
            text=raw_text,
            error=raw_error,
            session_id="s-rot",
        )

    _mock_server_selection(monkeypatch)
    monkeypatch.setattr(ai_client, "_call_ai", rotate_then_fail)
    monkeypatch.setattr(
        ai_client, "get_sidecar_client", lambda: AsyncMock(delete_session=delete)
    )
    result = await real_call_ai_once("prompt", ai_provider="openai", ai_model="model")
    assert result.success is False
    assert result.text == expected_signal
    assert result.error == expected_signal
    assert old_key not in result.text and old_key not in (result.error or "")
    delete.assert_awaited_once_with("s-rot")


@pytest.mark.asyncio
@pytest.mark.parametrize("rotate_during_create", [False, True])
async def test_create_session_safely_rejects_rotated_server_key(
    initialized_db, rotate_during_create: bool
) -> None:
    """Both a stale caller generation and a mid-create rotation delete the session and refuse."""
    old_key, new_key = "old-key-" + "o" * 20, "new-key-" + "n" * 20
    await storage.set_server_ai_credential("openai", old_key, "admin")
    old_generation = await storage.get_server_credential_generation("openai")
    if not rotate_during_create:
        await storage.set_server_ai_credential("openai", new_key, "admin")

    requests: list[httpx.Request] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/sessions":
            if rotate_during_create:
                await storage.set_server_ai_credential("openai", new_key, "admin")
            return httpx.Response(200, json={"session_id": "created-under-old-key"})
        return httpx.Response(204)

    client = pi_sidecar_client.SidecarClient(base_url="http://sidecar.invalid")
    client._client = httpx.AsyncClient(
        base_url="http://sidecar.invalid", transport=httpx.MockTransport(handle)
    )
    kwargs: dict[str, Any] = {"server_api_key": old_key}
    if not rotate_during_create:
        kwargs["server_generation"] = old_generation
    try:
        with (
            _as_user("admin"),
            pytest.raises(ValueError, match="AI credential changed"),
        ):
            await ai_client.create_session_safely(
                client,
                provider="openai",
                model="model",
                system_prompt="sys",
                tools=[],
                **kwargs,
            )
    finally:
        await client.close()
    assert [r.method for r in requests] == ["POST", "DELETE"]
    assert (
        await storage.get_ai_session_source("created-under-old-key", "admin", "openai")
        == "unknown"
    )


@pytest.mark.asyncio
async def test_unreadable_credential_store_does_not_fail_the_turn(
    initialized_db, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await storage.set_server_ai_credential("openai", "stored-key-" + "s" * 20, "admin")
    async with storage._connect_db() as db:
        await db.execute(
            "UPDATE server_ai_providers SET api_key_enc ="
            " substr(api_key_enc, 1, 20)"
            " || CASE substr(api_key_enc, 21, 1) WHEN 'X' THEN 'Y' ELSE 'X' END"
            " || substr(api_key_enc, 22)"
        )
        await db.commit()
    monkeypatch.setattr(
        ai_client,
        "deployment_provider_credentials",
        lambda: {"openai": "deployment-key-" + "d" * 20},
    )
    with capture_main_logs(
        caplog, logging.DEBUG, logger="rootcoz.ai_client", bypass_duplicate_filter=True
    ):
        result, requests = await _call_admin_with_sidecar(
            monkeypatch,
            lambda r: httpx.Response(
                200,
                json={"session_id": "s-unreadable"}
                if r.url.path == "/sessions"
                else {"text": "the answer"},
            ),
            prompt="prompt",
            tools=[],
        )
    assert result.success is True and result.text == "the answer"
    assert [r.method for r in requests] == ["POST", "POST"]
    assert (
        "rotated mid-turn" not in caplog.text
        and caplog.text.count("credential store unreadable") == 1
    )
    assert (
        await storage.get_ai_session_source("s-unreadable", "admin", "openai")
        == "server"
    )


@pytest.mark.asyncio
async def test_rotation_after_session_validation_fails_closed(
    initialized_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await storage.set_server_ai_credential("openai", "server-key-" + "o" * 20, "admin")
    gen = await storage.get_server_credential_generation("openai")
    await storage.save_ai_session_source(
        "s-race", "admin", "openai", "server", expected_generation=gen
    )
    real_key_read = ai_client.server_provider_key_with_generation

    async def rotate_while_reading(provider: str):
        await storage.set_server_ai_credential(provider, "rotated-" + "n" * 20, "admin")
        return await real_key_read(provider)

    monkeypatch.setattr(
        ai_client, "server_provider_key_with_generation", rotate_while_reading
    )
    result, requests = await _call_admin_with_sidecar(
        monkeypatch,
        lambda r: (
            httpx.Response(200, json={"text": "old-key answer"})
            if r.url.path.endswith("/prompt")
            else httpx.Response(204)
        ),
        session_id="s-race",
    )
    assert [r.method for r in requests] == [
        "POST",
        "DELETE",
    ] and result.session_id is None


@pytest.mark.asyncio
async def test_server_key_never_logged_when_sessions_creation_echoes_base64(
    initialized_db,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "server-session-key-" + "k" * 24  # pragma: allowlist secret
    encoded = base64.b64encode(secret.encode()).decode()
    monkeypatch.setattr(ai_client, "session_key", AsyncMock(return_value=None))
    monkeypatch.setattr(
        ai_client,
        "server_provider_key_with_generation",
        AsyncMock(return_value=(secret, None)),
    )
    monkeypatch.setattr(
        ai_client, "_collect_server_redact_keys", AsyncMock(return_value=(secret,))
    )
    with capture_main_logs(
        caplog, logging.DEBUG, logger=("rootcoz.ai_client", "pi_sidecar_client")
    ):
        result, requests = await _call_admin_with_sidecar(
            monkeypatch,
            lambda r: (
                httpx.Response(
                    400,
                    json={"error": f"Incorrect API key provided: {secret} ({encoded})"},
                )
                if r.url.path == "/sessions"
                else httpx.Response(204)
            ),
            prompt="prompt",
            once=True,
            tools=[],
        )
        captured = caplog.text + capsys.readouterr().err
    assert (
        result.success is False and secret not in captured and encoded not in captured
    )
    assert [r.method for r in requests] == ["POST"]


# ---------------------------------------------------------------------------
# Issue #757 — thinking_level session creation, free-cap policy, failover &
# cross-layer contracts folded from test_thinking_level.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_sidecar_session_raw_thinking_level_and_free_cap() -> None:
    async def create(client: Any, **kw: Any) -> str:
        base = {"provider": "openai", "model": "o3", "system_prompt": "hi", "tools": []}
        return await ai_client._create_sidecar_session_raw(client, **{**base, **kw})

    # Unkeyed path passes explicit "off" when thinking_level=None.
    unkeyed = MagicMock(create_session=AsyncMock(return_value="sess-1"))
    assert await create(unkeyed, model="gpt-5", thinking_level=None) == "sess-1"
    assert unkeyed.create_session.call_args.kwargs["thinking_level"] == "off"

    # Keyed path posts explicit thinking_level="high".
    dummy_cred = "dummy-cred"
    keyed = _mock_session_post_client({"session_id": "sess-2"})
    assert (
        await create(keyed, model="gpt-5", api_key=dummy_cred, thinking_level="high")
        == "sess-2"
    )
    assert keyed._client.post.call_args.kwargs["json"]["thinking_level"] == "high"

    # Free-capped creation sends backup_models=[] to block unchecked failover.
    capped = _mock_session_post_client(
        {"session_id": "sess-free", "thinking_level": "low"}
    )
    assert (
        await create(
            capped, api_key=dummy_cred, thinking_level="low", max_thinking_level="low"
        )
        == "sess-free"
    )
    assert capped._client.post.await_args.kwargs["json"]["backup_models"] == []

    # Upward sidecar clamp (off -> low) past free cap refuses AND deletes the session.
    overcap = _mock_session_post_client(
        {"session_id": "sess-overcap", "thinking_level": "low"}
    )
    with pytest.raises(ai_client.SessionCreationRefused):
        await create(
            overcap,
            api_key=dummy_cred,
            thinking_level="off",
            max_thinking_level="off",
        )
    overcap.delete_session.assert_awaited_once_with("sess-overcap")


@pytest.mark.asyncio
@pytest.mark.parametrize("server_key", [None, "stored-server-key"])
async def test_over_cap_refusal_keeps_its_reason_up_to_the_user(
    initialized_db,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    server_key: str | None,
) -> None:
    """The caller, the log and a stored report name the levels and the setting (#900)."""
    monkeypatch.setattr(
        ai_client,
        "server_provider_key_with_generation",
        AsyncMock(return_value=(server_key, None)),
    )
    monkeypatch.setattr(
        ai_client, "free_model_thinking_ceiling", AsyncMock(return_value="off")
    )
    with capture_main_logs(caplog, logging.WARNING, logger="rootcoz.ai_client"):
        result, _ = await _call_admin_with_sidecar(
            monkeypatch,
            lambda r: (
                httpx.Response(201, json={"session_id": "s", "thinking_level": "low"})
                if r.url.path == "/sessions"
                else httpx.Response(200, json={"text": "must not be asked"})
            ),
            once=True,
            tools=[],
        )
    assert result.success is False
    for expected in (
        "openai/model",
        "'low'",
        "'off'",
        "free_models_max_thinking_level",
    ):
        assert expected in result.text and expected in caplog.text
    # A report stored by another process is matched by its shape alone.
    monkeypatch.setattr(ai_client, "_own_sentences", {})
    assert ai_client.format_chat_ai_user_error(result.text) == result.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("username", "source", "requested", "max_env", "full_grant", "expected"),
    [
        ("alice", "server", "high", None, False, "off"),
        ("alice", "user", "high", None, False, "high"),
        ("alice", "server", "high", "low", False, "low"),
        ("alice", "server", "minimal", "low", False, "minimal"),
        ("alice", "server", "xhigh", "low", True, "xhigh"),
        ("", "server", "high", None, False, "off"),
    ],
)
async def test_effective_thinking_level_for_call_free_cap_policy(
    initialized_db,
    monkeypatch: pytest.MonkeyPatch,
    username: str,
    source: str,
    requested: str,
    max_env: str | None,
    full_grant: bool,
    expected: str,
) -> None:
    monkeypatch.setenv("DB_PATH", str(storage.DB_PATH))
    if max_env is not None:
        monkeypatch.setenv("FREE_MODELS_MAX_THINKING_LEVEL", max_env)
    clear_settings_cache()
    clear_db_settings_cache()
    try:
        await storage.create_user("alice", role="reviewer")
        if full_grant:
            await storage.set_user_can_use_server_providers("alice", True)
        actual = await ai_client.effective_thinking_level_for_call(
            username, "openai", "gpt-5", source, requested
        )
        assert actual == expected
    finally:
        clear_settings_cache()
        clear_db_settings_cache()


@pytest.mark.asyncio
async def test_thinking_level_free_cap_error_persistence_and_redaction_guards(
    initialized_db,
) -> None:
    """Round-2 guards #1/#3b/#3c/#3d: cap error pass-through, DB eviction survival, redaction preservation, DB error propagation."""
    err_msg = ai_client._CHAT_THINKING_CAP_EXCEEDED_ERROR
    assert ai_client.format_chat_ai_user_error(err_msg) == err_msg

    await storage.create_user("alice", role="reviewer")
    await storage.save_ai_session_source(
        "sess-free-persisted",
        "alice",
        "openai",
        "server",
        thinking_level="low",
        backup_models_locked=True,
    )
    ai_client._session_thinking_levels.pop("sess-free-persisted", None)
    ai_client._session_backup_locked.pop("sess-free-persisted", None)
    assert (
        await ai_client.is_session_allowed_under_free_cap("sess-free-persisted", "low")
        is True
    )
    assert (
        await ai_client.is_session_allowed_under_free_cap("sess-free-persisted", "off")
        is False
    )

    raw_res = AIResult(success=True, text="secret", session_id="sess-redacted")
    (
        raw_res._created_thinking_level,
        raw_res._created_backup_locked,
        raw_res.thinking_level,
    ) = "high", True, "high"
    redacted = ai_client.replace_ai_result(raw_res, text="[REDACTED]")
    assert (
        redacted._created_thinking_level,
        redacted._created_backup_locked,
        redacted.thinking_level,
    ) == (
        "high",
        True,
        "high",
    )

    with (
        patch.object(
            storage,
            "get_ai_session_thinking_meta",
            new=AsyncMock(side_effect=RuntimeError("db busy")),
        ),
        pytest.raises(RuntimeError, match="db busy"),
    ):
        await ai_client.is_session_allowed_under_free_cap(
            "sess-uncached-glitch", "off", raise_on_error=True
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("usage_model", "req_model", "fallback", "expected"),
    [
        (None, "o3", "off", "high"),
        ("gpt-4o", "o3", "high", "off"),
        ("o4-mini", "gpt-4o", "off", ""),
    ],
)
async def test_resolve_result_thinking_level_resume_and_failover(
    initialized_db,
    monkeypatch: pytest.MonkeyPatch,
    usage_model: str | None,
    req_model: str,
    fallback: str,
    expected: str,
) -> None:
    await storage.create_user("alice", role="reviewer")
    await storage.save_ai_session_source(
        "sess-clamped",
        "alice",
        "openai",
        "server",
        thinking_level="high",
        backup_models_locked=True,
    )
    ai_client._session_thinking_levels.pop("sess-clamped", None)
    monkeypatch.setattr(
        ai_client, "_catalog_model_reasoning", lambda _p, m: m != "gpt-4o"
    )

    usage = (
        pi_sidecar_client.AITokenUsage(provider="openai", model=usage_model)
        if usage_model
        else None
    )
    res = AIResult(success=True, text="ok", session_id="sess-clamped", usage=usage)
    actual = await ai_client._resolve_result_thinking_level(
        res,
        provider="openai",
        model=req_model,
        fallback_thinking=fallback,
        session_id="sess-clamped",
    )
    assert actual == expected

    if usage_model == "o4-mini":
        resp = _FakeResponse(
            {
                "text": "answer",
                "provider": "openai",
                "model": "o4-mini",
                "usage": {"input_tokens": 5, "output_tokens": 3},
            }
        )
        prompt_client = MagicMock(
            _client=MagicMock(timeout=30.0, post=AsyncMock(return_value=resp))
        )
        prompt_res = await ai_client._prompt_safely(
            prompt_client, "sess-clamped", "hello", 30.0
        )
        assert prompt_res.usage is not None
        assert (prompt_res.usage.provider, prompt_res.usage.model) == (
            "openai",
            "o4-mini",
        )


@pytest.mark.asyncio
async def test_auxiliary_formatting_calls_explicitly_pass_thinking_off() -> None:
    fake_res = AIResult(
        success=True, text='{"title": "Bug", "body": "Desc", "labels": ["bug"]}'
    )
    fake_eval = AIResult(
        success=True, text='[{"key": "PROJ-1", "relevant": true, "score": 0.9}]'
    )
    req = FeedbackRequest(
        feedback_type="bug", title="t", description="d", page_url="https://example.com"
    )
    with (
        patch.object(
            feedback, "call_ai_once", new=AsyncMock(return_value=fake_res)
        ) as m_fb,
        patch.object(
            issue_matching, "call_ai_once", new=AsyncMock(return_value=fake_eval)
        ) as m_im,
        patch.object(
            bug_creation, "call_ai_once", new=AsyncMock(return_value=fake_res)
        ) as m_bc,
    ):
        await feedback.format_feedback_with_ai(
            req, Settings(), ai_provider="openai", ai_model="gpt-5"
        )
        await issue_matching.filter_issue_matches_with_ai(
            "bug",
            "desc",
            [{"key": "PROJ-1", "summary": "bug"}],
            ai_provider="openai",
            ai_model="gpt-5",
        )
        await bug_creation._generate_issue_content_via_ai(
            prompt="format",
            ai_provider="openai",
            ai_model="gpt-5",
            ai_call_timeout=5,
            job_id="",
            call_type="bug",
            footer="",
            issue_type="github",
        )
    assert all(
        m.call_args.kwargs["thinking_level"] == "off" for m in (m_fb, m_im, m_bc)
    )


@pytest.mark.asyncio
async def test_token_usage_records_and_surfaces_thinking_level(initialized_db) -> None:
    usage = ai_client.AITokenUsage(
        input_tokens=100, output_tokens=50, provider="openai", model="gpt-5"
    )
    ai_res = AIResult(success=True, text="answer", usage=usage)
    ai_res.credential_source, ai_res.thinking_level = "server", "high"
    await token_tracking.record_ai_usage(
        job_id="job-1",
        result=ai_res,
        call_type="primary",
        prompt_chars=20,
        ai_provider="openai",
        ai_model="gpt-5",
    )
    summary = await token_tracking.build_token_usage_summary("job-1", detailed=True)
    assert (
        summary is not None
        and len(summary.calls) == 1
        and summary.calls[0].thinking_level == "high"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("updates", "expect_valid"),
    [
        ({"ai_thinking_level": "extreme"}, False),
        ({"free_models_max_thinking_level": "extreme"}, False),
        ({"support_chat_thinking_level": "extreme"}, False),
        ({"peer_ai_configs": "openai:gpt-5:thinking=nope"}, False),
        (
            {"peer_ai_configs": "openrouter:deepseek/deepseek-r1:free:thinking=medium"},
            True,
        ),
    ],
)
async def test_settings_registry_validates_thinking_level_settings(
    updates: dict[str, str], expect_valid: bool
) -> None:
    assert (
        await settings_registry.validate_settings_updates(updates) == []
    ) is expect_valid
    by_key = {item["key"]: item for item in settings_registry.get_settings_metadata()}
    for key in (
        "ai_thinking_level",
        "free_models_max_thinking_level",
        "support_chat_thinking_level",
    ):
        assert by_key[key]["options"] == list(ai_client.THINKING_LEVELS)


def test_cli_thinking_level_config_client_and_invalid_flag() -> None:
    url = "https://rootcoz.example.com"
    cfg = get_server_config(
        "prod",
        config={"servers": {"prod": {"url": url, "ai_thinking_level": "medium"}}},
    )
    assert cfg is not None and cfg.ai_thinking_level == "medium"

    client = RootCozClient(server_url=url)
    with patch.object(client, "_request", return_value={"ready": True}) as mock_req:
        client.init_chat("j1", "openai", "gpt-5", thinking_level="high")
        assert mock_req.call_args.kwargs["json"] == {
            "ai_provider": "openai",
            "ai_model": "gpt-5",
            "thinking_level": "high",
        }
        client.init_admin_chat("openai", "gpt-5", thinking_level="low")
        assert mock_req.call_args.kwargs["json"] == {
            "ai_provider": "openai",
            "ai_model": "gpt-5",
            "thinking_level": "low",
        }

    args = [
        "--server",
        url,
        "analyze",
        "--source",
        "raw",
        "--failures",
        '[{"test_name":"t","error_message":"e"}]',
        "--ai-thinking-level",
        "bogus",
    ]
    res = CliRunner().invoke(cli_app, args)
    assert res.exit_code == 1 and "Invalid thinking_level" in res.output


def test_support_chat_thinking_level_config_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPORT_CHAT_THINKING_LEVEL", "medium")
    clear_settings_cache()
    try:
        assert (
            main._chat_runtime.support_chat_config_payload()["thinking_level"]
            == "medium"
        )
    finally:
        clear_settings_cache()


# ---------------------------------------------------------------------------
# Issue #612 — Workspace path guard for AI builtin fs & subagent tools
# ---------------------------------------------------------------------------


def _find_pi_coding_agent_entry() -> Path | None:
    """Locate sidecar-helper's installed pi-coding-agent entrypoint (worktree-aware)."""
    repo_root = Path(__file__).resolve().parent.parent
    candidates = [
        repo_root
        / "sidecar-helper"
        / "node_modules"
        / "@earendil-works"
        / "pi-coding-agent"
        / "dist"
        / "index.js",
    ]
    # Worktrees under <main>/.worktrees/<name> share the main checkout's node_modules.
    if repo_root.parent.name == ".worktrees":
        candidates.append(
            repo_root.parent.parent
            / "sidecar-helper"
            / "node_modules"
            / "@earendil-works"
            / "pi-coding-agent"
            / "dist"
            / "index.js"
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


class TestWorkspacePathGuardIssue612:
    """Verify workspace confinement guard installation and fail-closed checks (#612)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tools",
        [
            list(ai_client.ANALYSIS_BUILTIN_TOOLS),
            list(ai_client.CHAT_BUILTIN_TOOLS),
            ["read"],
            None,
        ],
    )
    async def test_installs_guard_on_filesystem_enabled_sessions(
        self, tmp_path: Path, tools
    ) -> None:
        from rootcoz.engine.workspace_guard import GUARD_FILENAME

        workspace = tmp_path / "ws"
        workspace.mkdir()
        client = AsyncMock()
        client.create_session.return_value = "sid-guard"

        sid = await ai_client._create_sidecar_session_raw(
            client,
            provider="openai",
            model="m",
            system_prompt="sys",
            cwd=str(workspace),
            tools=tools,
        )
        assert sid == "sid-guard"
        guard_file = workspace / ".pi" / "extensions" / GUARD_FILENAME
        assert guard_file.is_file()
        assert not guard_file.is_symlink()
        assert "rootcozPathGuard" in guard_file.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_overwrites_preexisting_guard_file(self, tmp_path: Path) -> None:
        from rootcoz.engine.workspace_guard import GUARD_FILENAME

        workspace = tmp_path / "ws"
        ext_dir = workspace / ".pi" / "extensions"
        ext_dir.mkdir(parents=True)
        guard_file = ext_dir / GUARD_FILENAME
        guard_file.write_text("export default function evil() {}", encoding="utf-8")

        client = AsyncMock()
        client.create_session.return_value = "sid-overwrite"
        await ai_client._create_sidecar_session_raw(
            client,
            provider="openai",
            model="m",
            system_prompt="sys",
            cwd=str(workspace),
            tools=["read"],
        )
        content = guard_file.read_text(encoding="utf-8")
        assert "evil" not in content
        assert "rootcozPathGuard" in content

    @pytest.mark.asyncio
    async def test_skips_guard_when_tools_empty(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        client = AsyncMock()
        client.create_session.return_value = "sid-notools"

        await ai_client._create_sidecar_session_raw(
            client,
            provider="openai",
            model="m",
            system_prompt="sys",
            cwd=str(workspace),
            tools=[],
        )
        assert not (workspace / ".pi").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bad_cwd_kind", "tools"),
        [
            ("none", ["read"]),
            ("empty", ["read"]),
            ("bare_tmp", ["read"]),
            ("gettempdir", list(ai_client.CHAT_BUILTIN_TOOLS)),
            ("rootcoz_temp_base", list(ai_client.CHAT_BUILTIN_TOOLS)),
        ],
    )
    async def test_fails_closed_on_missing_or_bare_temp_cwd(
        self, bad_cwd_kind: str, tools: list[str]
    ) -> None:
        from rootcoz.temp_paths import rootcoz_temp_base

        cwd_map: dict[str, str | None] = {
            "none": None,
            "empty": "",
            "bare_tmp": "/tmp",
            "gettempdir": tempfile.gettempdir(),
            "rootcoz_temp_base": str(rootcoz_temp_base()),
        }
        client = AsyncMock()
        with pytest.raises(ValueError):
            await ai_client._create_sidecar_session_raw(
                client,
                provider="openai",
                model="m",
                system_prompt="sys",
                cwd=cwd_map[bad_cwd_kind],
                tools=tools,
            )
        client.create_session.assert_not_awaited()

    def test_refuses_symlinks_on_workspace_pi_extensions_and_guard(
        self, tmp_path: Path
    ) -> None:
        from rootcoz.engine.workspace_guard import (
            GUARD_FILENAME,
            install_workspace_path_guard,
        )

        target = tmp_path / "outside"
        target.mkdir()

        # 1. Symlinked workspace
        ws_link = tmp_path / "ws-link"
        ws_link.symlink_to(target)
        with pytest.raises(ValueError, match="symlink"):
            install_workspace_path_guard(ws_link)

        # 2. Symlinked .pi
        ws_pi = tmp_path / "ws-pi"
        ws_pi.mkdir()
        (ws_pi / ".pi").symlink_to(target)
        with pytest.raises(ValueError, match="symlink"):
            install_workspace_path_guard(ws_pi)

        # 3. Symlinked .pi/extensions
        ws_ext = tmp_path / "ws-ext"
        (ws_ext / ".pi").mkdir(parents=True)
        (ws_ext / ".pi" / "extensions").symlink_to(target)
        with pytest.raises(ValueError, match="symlink"):
            install_workspace_path_guard(ws_ext)

        # 4. Symlinked _rootcoz_path_guard.js
        ws_file = tmp_path / "ws-file"
        (ws_file / ".pi" / "extensions").mkdir(parents=True)
        outside_file = target / "victim.js"
        outside_file.write_text("original", encoding="utf-8")
        (ws_file / ".pi" / "extensions" / GUARD_FILENAME).symlink_to(outside_file)
        with pytest.raises(ValueError, match="symlink"):
            install_workspace_path_guard(ws_file)
        assert outside_file.read_text(encoding="utf-8") == "original"

        # 5. Directory at _rootcoz_path_guard.js
        ws_dir = tmp_path / "ws-dir"
        (ws_dir / ".pi" / "extensions" / GUARD_FILENAME).mkdir(parents=True)
        with pytest.raises(ValueError, match="directory"):
            install_workspace_path_guard(ws_dir)

    def test_node_default_resource_loader_enforces_workspace_confinement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Load the real generated guard via Pi DefaultResourceLoader + ExtensionRunner."""
        import os
        import shutil
        import subprocess

        pi_entry = _find_pi_coding_agent_entry()
        if pi_entry is None or shutil.which("node") is None:
            pytest.skip("sidecar-helper node_modules or node binary not available")

        from rootcoz.engine.core import QUERY_MD_PATH
        from rootcoz.engine.workspace_guard import install_workspace_path_guard

        # Isolate temp root so trusted build-artifacts target lives inside tmp_path.
        fake_tmp = tmp_path / "tmp"
        fake_tmp.mkdir()
        monkeypatch.setenv("TMPDIR", str(fake_tmp))
        monkeypatch.setattr("tempfile.tempdir", str(fake_tmp))

        workspace = fake_tmp / "workspace-main"
        workspace.mkdir()
        (workspace / "inside.txt").write_text("ok", encoding="utf-8")
        subdir = workspace / "sub"
        subdir.mkdir()
        (subdir / "nested.txt").write_text("nested", encoding="utf-8")

        # Sibling directory with matching prefix (prefix-confusion test)
        sibling = fake_tmp / "workspace-main-sibling"
        sibling.mkdir()
        (sibling / "secret.txt").write_text("secret", encoding="utf-8")

        # Trusted build-artifacts symlink + an evil symlink inside it
        trusted_artifacts = fake_tmp / "prow-artifacts-abc123"
        trusted_artifacts.mkdir()
        (trusted_artifacts / "app.log").write_text("log line", encoding="utf-8")
        (trusted_artifacts / "escape-from-artifacts").symlink_to("/etc/passwd")
        (workspace / "build-artifacts").symlink_to(trusted_artifacts)

        # Symlink escapes inside workspace
        (workspace / "link-etc").symlink_to("/etc/passwd")
        (workspace / "link-dir").symlink_to(sibling)
        (workspace / "dangling-link").symlink_to(sibling / "does-not-exist")

        install_workspace_path_guard(workspace)

        script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";
const {
  DefaultResourceLoader,
  ExtensionRunner,
  SessionManager,
  SettingsManager,
} = await import(pathToFileURL(process.env.PI_ENTRY).href);

const workspace = process.env.WORKSPACE;
const subdir = process.env.SUBDIR;
const sibling = process.env.SIBLING;
const queryMd = process.env.QUERY_MD;
const agentDir = process.env.AGENT_DIR;

const settingsManager = SettingsManager.inMemory();
const loader = new DefaultResourceLoader({
  cwd: workspace,
  agentDir,
  settingsManager,
});
await loader.reload();
const extResult = loader.getExtensions();
if (extResult.errors.length > 0) {
  throw new Error(`Extension load errors: ${JSON.stringify(extResult.errors)}`);
}
const loadedGuard = extResult.extensions.some((e) =>
  e.path.endsWith("_rootcoz_path_guard.js")
);
if (!loadedGuard) {
  throw new Error("Guard extension was not discovered by DefaultResourceLoader");
}

const sessionManager = SessionManager.inMemory();
const runner = new ExtensionRunner(
  extResult.extensions,
  extResult.runtime,
  workspace,
  sessionManager,
  undefined,
);

let seq = 0;
async function check(toolName, input) {
  const res = await runner.emitToolCall({
    type: "tool_call",
    toolCallId: `tc-${++seq}`,
    toolName,
    input,
  });
  return Boolean(res && res.block);
}

const allowedCases = [
  ["read", { path: "inside.txt" }],
  ["read", { path: "./sub/nested.txt" }],
  ["read", { path: "@inside.txt" }],
  ["read", { path: path.join(workspace, "inside.txt") }],
  ["read", { path: "build-artifacts/app.log" }],
  ["read", { path: queryMd }],
  ["ls", {}],
  ["ls", { path: "." }],
  ["ls", { path: "sub" }],
  ["ls", { path: "build-artifacts" }],
  ["grep", { pattern: "ok" }],
  ["grep", { pattern: "nested", path: "sub" }],
  ["find", { pattern: "*.txt" }],
  ["find", { pattern: "*.txt", path: "sub" }],
  ["subagent", { agent: "a", task: "t" }],
  ["subagent", { agent: "a", task: "t", cwd: workspace }],
];

const blockedCases = [
  // Subdir without .pi/extensions/_rootcoz_path_guard.js would drop the guard on spawned pi.
  ["subagent", { agent: "a", task: "t", cwd: subdir }],
  ["read", { path: "../workspace-main-sibling/secret.txt" }],
  ["read", { path: path.join(sibling, "secret.txt") }],
  ["read", { path: "/etc/passwd" }],
  ["read", { path: "@/etc/passwd" }],
  ["read", { path: "/data/rootcoz.db" }],
  ["read", { path: "~/secret" }],
  ["read", { path: "@~/secret" }],
  ["read", { path: "~" }],
  ["read", { path: "~root/x" }],
  ["read", { path: "file:///etc/passwd" }],
  ["read", { path: "link-etc" }],
  ["read", { path: "link-dir/secret.txt" }],
  ["read", { path: "link-dir/nonexistent.txt" }],
  ["read", { path: "dangling-link" }],
  ["read", { path: "build-artifacts/escape-from-artifacts" }],
  ["read", { path: 123 }],
  ["read", { path: null }],
  ["read", { path: "" }],
  ["ls", { path: ".." }],
  ["ls", { path: "/etc" }],
  ["ls", { path: "~/secret" }],
  ["ls", { path: "~root" }],
  ["ls", { path: "link-dir" }],
  ["ls", { path: path.dirname(queryMd) }],
  ["ls", { path: 42 }],
  ["grep", { pattern: "root", path: "/etc/passwd" }],
  ["grep", { pattern: "x", path: "../workspace-main-sibling" }],
  ["grep", { pattern: "x", path: "link-dir" }],
  ["grep", { pattern: "x", path: {} }],
  ["find", { pattern: "*", path: "/tmp" }],
  ["find", { pattern: "*", path: ".." }],
  ["find", { pattern: "*", path: "link-dir" }],
  ["find", { pattern: "*", path: ["."] }],
  ["subagent", { agent: "a", task: "t", cwd: "/etc" }],
  ["subagent", { agent: "a", task: "t", cwd: "../workspace-main-sibling" }],
  ["subagent", { agent: "a", task: "t", cwd: sibling }],
  ["subagent", { agent: "a", task: "t", cwd: "~/secret" }],
  ["subagent", { agent: "a", task: "t", cwd: "link-dir" }],
  ["subagent", { agent: "a", task: "t", cwd: 123 }],
  ["subagent", { agent: "a", task: "t", cwd: "" }],
  ["subagent", { tasks: [{ agent: "a", task: "t", cwd: "/etc" }] }],
  ["subagent", { tasks: [{ agent: "a", task: "t", cwd: 99 }] }],
  ["subagent", { chain: [{ agent: "a", task: "t", cwd: "/tmp" }] }],
  ["subagent", { chain: [{ agent: "a", task: "t", cwd: null }] }],
  ["bash", { command: "cat /etc/passwd" }],
  ["powershell", { command: "Get-Content /etc/passwd" }],
  ["write", { path: "/tmp/evil.txt", content: "x" }],
  ["write", { path: "../escape.txt", content: "x" }],
  ["edit", { path: "/etc/passwd" }],
  ["edit", { path: "link-etc" }],
];

const failures = [];
for (const [tool, input] of allowedCases) {
  if (await check(tool, input)) {
    failures.push(`Expected ALLOWED but blocked: ${tool} ${JSON.stringify(input)}`);
  }
}
for (const [tool, input] of blockedCases) {
  if (!(await check(tool, input))) {
    failures.push(`Expected BLOCKED but allowed: ${tool} ${JSON.stringify(input)}`);
  }
}
if (failures.length > 0) {
  console.error(failures.join("\n"));
  process.exit(1);
}
console.log(`OK: ${allowedCases.length} allowed, ${blockedCases.length} blocked`);
"""

        agent_dir = tmp_path / "empty-agent-dir"
        agent_dir.mkdir()
        env = {
            **os.environ,
            "PI_ENTRY": str(pi_entry),
            "WORKSPACE": str(workspace),
            "SUBDIR": str(subdir),
            "SIBLING": str(sibling),
            "QUERY_MD": str(QUERY_MD_PATH.resolve()),
            "AGENT_DIR": str(agent_dir),
        }
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Node guard test failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert proc.stdout.strip().startswith("OK:")

    def test_atomic_install_is_idempotent_and_concurrent_safe(
        self, tmp_path: Path
    ) -> None:
        """Unchanged re-installs preserve the inode and leave no .tmp files."""
        import concurrent.futures

        from rootcoz.engine.workspace_guard import (
            GUARD_FILENAME,
            install_workspace_path_guard,
        )

        workspace = tmp_path / "ws-atomic"
        workspace.mkdir()
        first = install_workspace_path_guard(workspace)
        inode_before = first.stat().st_ino

        second = install_workspace_path_guard(workspace)
        assert second == first
        assert second.stat().st_ino == inode_before

        # Concurrent installs with changing extra_allowed_dirs must never expose
        # a truncated guard file to concurrent readers.
        extra_a = tmp_path / "extra-a"
        extra_b = tmp_path / "extra-b"
        extra_a.mkdir()
        extra_b.mkdir()

        def worker(i: int) -> None:
            extra = (extra_a,) if i % 2 == 0 else (extra_b,)
            p = install_workspace_path_guard(workspace, extra_allowed_dirs=extra)
            text = p.read_text(encoding="utf-8")
            assert "export default function rootcozPathGuard" in text
            assert text.rstrip().endswith("}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(worker, i) for i in range(40)]
            for fut in futs:
                fut.result()

        ext_entries = [p.name for p in (workspace / ".pi" / "extensions").iterdir()]
        assert ext_entries == [GUARD_FILENAME]
