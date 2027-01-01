"""Key-scoped catalog, session-support marks, and rejected-key fallback."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from rootcoz import ai_catalog, ai_client, main, storage
from rootcoz.config import clear_settings_cache
from tests.conftest import principal_state

FLAGGED = "EnMaaS"
DECLARED = "rits/zai-org/glm-5-3"
UNDECLARED = "gemini-3.1-pro-preview"
LIMITS = {"inputTokenLimit": 1000, "outputTokenLimit": 100}


def _m(provider: str, model_id: str, **extra) -> dict:
    return {"provider": provider, "id": model_id, **extra}


def _listing(models: list[dict], supported: bool = True) -> dict:
    return {"modelListingSupported": supported, "models": models}


def _caps(inp, out=None) -> dict:
    return {
        "inputTokenLimit": inp,
        **({} if out is None else {"outputTokenLimit": out}),
    }


@pytest.fixture
def discovery(monkeypatch):
    """Wire catalog + optional user-key discovery mocks in one place."""

    def _configure(
        provider: str | None = None,
        response: dict | None = None,
        *,
        catalog: list[dict] = (),
        key: str = "secret",
        error: Exception | None = None,
    ) -> AsyncMock | None:
        monkeypatch.setattr(
            ai_client, "_get_model_catalog", AsyncMock(return_value=list(catalog))
        )
        if provider is None:
            return None
        monkeypatch.setattr(
            storage, "get_user_ai_credentials", AsyncMock(return_value={provider: key})
        )
        monkeypatch.setattr(
            ai_client, "supported_key_providers", AsyncMock(return_value=[provider])
        )
        mock = (
            AsyncMock(side_effect=error) if error else AsyncMock(return_value=response)
        )
        monkeypatch.setattr(ai_client, "models_for_api_key", mock)
        return mock

    return _configure


@pytest.fixture
async def keyed_db(tmp_path, monkeypatch):
    db_path = tmp_path / "scoped-models.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    clear_settings_cache()
    await storage.init_db()


def _use_manifest(
    monkeypatch,
    tmp_path,
    models: list[dict],
    api_key: str = "$ENMAAS_API_KEY",
    unflagged: dict[str, list[dict]] | None = None,
) -> None:
    agent_dir = tmp_path / "pi-sidecar-agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    providers = {
        FLAGGED: {
            "trustKeyScopedListing": True,
            "apiKey": api_key,
            "baseUrl": "https://gw.example/v1",
            "models": models,
        },
        **{name: {"models": declared} for name, declared in (unflagged or {}).items()},
    }
    (agent_dir / "models.json").write_text(json.dumps({"providers": providers}))
    monkeypatch.setenv("PI_SIDECAR_AGENT_DIR", str(agent_dir))


def _capture_server(monkeypatch, rows: list[tuple]) -> None:
    captured = [
        {"provider": p, "model": m, "name": m, "capabilities": c} for p, m, c in rows
    ]
    monkeypatch.setattr(
        storage, "list_server_provider_key_models", AsyncMock(return_value=captured)
    )


async def _list_ai_models(monkeypatch, provider: str = "", username: str = "alice"):
    monkeypatch.setattr(main, "_require_authenticated", lambda request: None)
    if not isinstance(storage.get_user_ai_credentials, AsyncMock):
        monkeypatch.setattr(
            storage, "get_user_ai_credentials", AsyncMock(return_value={})
        )
    state = principal_state(username=username, is_admin=False)
    return await main.list_ai_models(
        type("Req", (), {"state": state})(), provider=provider
    )


def _http_err(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        str(status),
        request=httpx.Request("POST", "http://sidecar/models/for-api-key"),
        response=httpx.Response(status),
    )


def _assert_support(by_id: dict[str, dict], expected: dict[str, bool | None]) -> None:
    for model_id, want in expected.items():
        entry = by_id[model_id]
        if want is None:
            assert "session_supported" not in entry
            assert "session_unsupported_reason" not in entry
        elif want is True:
            assert entry["session_supported"] is True
            assert "session_unsupported_reason" not in entry
        else:
            assert entry["session_supported"] is False
            assert (
                entry["session_unsupported_reason"]
                == ai_client.SESSION_UNSUPPORTED_REASON
            )


@pytest.mark.asyncio
async def test_key_discovery_keeps_only_session_limits(monkeypatch):
    raw = _m("google", "m1", name="M1", capabilities={**LIMITS, "extra": "hidden"})
    sidecar = SimpleNamespace(
        get_models_for_api_key=AsyncMock(return_value=_listing([raw]))
    )
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: sidecar)
    expected = _m(
        "google", "m1", name="M1", source="listing", capabilities=dict(LIMITS)
    )
    assert await ai_client.models_for_api_key("google", "secret") == _listing(
        [expected]
    )


@pytest.mark.asyncio
async def test_scoped_discovery_and_fail_closed(discovery):
    secret = "private-key-do-not-return"  # pragma: allowlist secret
    discovery(
        "openai",
        _listing(
            [_m("openai", "shared", name="S"), _m("openai", "user-only", name="U")]
        ),
        catalog=[_m("openai", "shared", name="S"), _m("anthropic", "claude", name="C")],
        key=secret,
    )
    with ai_catalog.scoped_ai_context("alice"):
        models = await ai_client.scoped_models()
        assert [
            (e["id"], e["credential_sources"], e["verified"]) for e in models["openai"]
        ] == [
            ("shared", ["user", "server"], True),
            ("user-only", ["user"], True),
        ]
        assert all(e["can_use_server_providers"] is False for e in models["openai"])
        assert "xai" not in models and secret not in str(models)
        # Key-listed models without capabilities remain usable even off-catalog.
        assert await ai_client.resolve_catalog_pair("openai", "user-only") == (
            "openai",
            "user-only",
        )
        for bad in ("not-listed-anywhere", "claude"):
            with pytest.raises(
                ValueError, match="Unknown Pi-sidecar provider/model pair"
            ):
                await ai_client.resolve_catalog_pair("openai", bad)


@pytest.mark.asyncio
async def test_key_listing_limits_filter_and_distinct_model_count(discovery):
    """Absent or valid limits pass; malformed declared limits are dropped and deduped."""
    discovery(
        "google",
        _listing(
            [
                _m("google", "no-caps", name="No limits"),
                _m("google", "no-caps", name="Duplicate ID"),
                _m("google", "good", capabilities=dict(LIMITS)),
                _m("google", "partial", capabilities=_caps(1000)),
                _m("google", "bool", capabilities=_caps(True, 100)),
                _m("google", "neg", capabilities=_caps(1000, -1)),
                _m("google", "big", capabilities=_caps(2**53, 1)),
            ]
        ),
    )
    with ai_catalog.scoped_ai_context("alice"):
        catalog = await ai_catalog.load_scoped_catalog("alice")
        assert [e["id"] for e in catalog.providers["google"]] == ["no-caps", "good"]
        assert all(e["verified"] is True for e in catalog.providers["google"])
        status = catalog.provider_status["google"]
        assert status["has_api_key"] is True and status["model_count"] == 2
        assert await ai_client.resolve_catalog_pair("google", "good") == (
            "google",
            "good",
        )
        for rejected in ("partial", "bool", "neg", "big"):
            with pytest.raises(
                ValueError, match="Unknown Pi-sidecar provider/model pair"
            ):
                await ai_client.resolve_catalog_pair("google", rejected)

    assert ai_client._entry_limits({"capabilities": {}}) is None
    assert ai_client._entry_limits({"capabilities": _caps(1000)}) is None
    assert ai_client._entry_limits({"capabilities": _caps(2**53, 1)}) is None
    assert ai_client._entry_limits({"capabilities": dict(LIMITS)}) == (1000, 100)
    assert not ai_client._listing_entry_usable({"capabilities": _caps(2**53, 1)})


@pytest.mark.asyncio
async def test_manual_only_provider_allows_manual_entry_and_hides_key(
    monkeypatch, discovery
):
    secret = "x-manual-secret"  # pragma: allowlist secret
    mock_discover = discovery("mystery", _listing([], supported=False), key=secret)
    with ai_catalog.scoped_ai_context("alice"):
        catalog = await ai_catalog.load_scoped_catalog("alice")
        assert catalog.providers["mystery"] == []
        status = catalog.provider_status["mystery"]
        assert status["modelListingSupported"] is False and status["model_count"] == 0
        assert await ai_catalog.resolve_ai_selection(
            "mystery", "typed-by-hand"
        ) == ai_catalog.ResolvedAiSelection("mystery", "typed-by-hand", "user")
        for bad_pair in (("openai", "typed-by-hand"), ("mystery", "  ")):
            with pytest.raises(ValueError):
                await ai_client.resolve_catalog_pair(*bad_pair)
        assert mock_discover.await_args.args == ("mystery", secret)

    data = await _list_ai_models(monkeypatch, provider="mystery")
    assert data["models"] == [] and data["modelListingSupported"] is False
    assert secret not in str(data)


@pytest.mark.asyncio
async def test_unavailable_upstream_discovery_fails_closed_without_guessing(
    monkeypatch, discovery
):
    discovery("openai", error=_http_err(404))
    with ai_catalog.scoped_ai_context("alice"):
        catalog = await ai_catalog.load_scoped_catalog("alice")
        assert catalog.providers == {}
        assert catalog.provider_status["openai"]["unavailable"] is True
        with pytest.raises(ValueError, match="Key-scoped model discovery unavailable"):
            await ai_client.resolve_catalog_pair("openai", "made-up")

        monkeypatch.setattr(
            ai_client,
            "_get_model_catalog",
            AsyncMock(return_value=[_m("openai", "shared")]),
        )
        with pytest.raises(ValueError, match="Server provider access"):
            await ai_client.resolve_catalog_pair("openai", "shared")

        data = await _list_ai_models(monkeypatch, provider="openai")
        assert data["modelListingSupported"] is True and data["unavailable"] is True
        assert [m["id"] for m in data["models"]] == ["shared"]

        monkeypatch.setattr(
            ai_client,
            "models_for_api_key",
            AsyncMock(return_value=_listing([], supported=False)),
        )
        assert await ai_client.resolve_catalog_pair("openai", "manual") == (
            "openai",
            "manual",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manifest_models", "provider", "captured", "catalog", "expected"),
    [
        (
            [{"id": DECLARED}],
            FLAGGED,
            [(FLAGGED, DECLARED, None), (FLAGGED, UNDECLARED, None)],
            [_m(FLAGGED, DECLARED)],
            {DECLARED: True, UNDECLARED: False},
        ),
        (
            [{"id": DECLARED, "contextWindow": 1048576, "maxTokens": 393216}],
            FLAGGED,
            [(FLAGGED, DECLARED, None)],
            [_m(FLAGGED, DECLARED)],
            {DECLARED: True},
        ),
        (
            [{"id": DECLARED}],
            FLAGGED,
            [(FLAGGED, "with-limits", dict(LIMITS)), (FLAGGED, UNDECLARED, {})],
            [_m(FLAGGED, DECLARED)],
            {"with-limits": True, UNDECLARED: False},
        ),
        (
            None,
            "openai",
            [("openai", "gpt-5.6-luna", None)],
            [_m("openai", "gpt-5.6-luna")],
            {"gpt-5.6-luna": None},
        ),
        (
            [{"id": DECLARED}],
            FLAGGED,
            [],
            [_m(FLAGGED, "catalog-only")],
            {"catalog-only": None},
        ),
        (
            [],
            FLAGGED,
            [(FLAGGED, UNDECLARED, None)],
            [_m(FLAGGED, UNDECLARED)],
            {UNDECLARED: None},
        ),
    ],
)
async def test_server_session_support_matrix(
    monkeypatch,
    tmp_path,
    discovery,
    manifest_models,
    provider,
    captured,
    catalog,
    expected,
):
    if manifest_models is not None:
        _use_manifest(monkeypatch, tmp_path, manifest_models)
    _capture_server(monkeypatch, captured)
    discovery(catalog=catalog)
    payload = await _list_ai_models(monkeypatch, provider=provider)
    _assert_support({m["id"]: m for m in payload["models"]}, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_provider", "resp", "server_capture", "catalog", "expected"),
    [
        (
            "enmaas",
            _listing([_m("enmaas", DECLARED), _m("enmaas", UNDECLARED)]),
            [],
            [],
            {DECLARED: True, UNDECLARED: False},
        ),
        (
            FLAGGED.lower(),
            _listing(
                [
                    _m(FLAGGED.lower(), DECLARED),
                    _m(FLAGGED.lower(), UNDECLARED, capabilities=dict(LIMITS)),
                ]
            ),
            [(FLAGGED, UNDECLARED, None)],
            [],
            {DECLARED: True, UNDECLARED: True},
        ),
        ("deepseek", _listing([], supported=False), [], [], "unmarked_nonempty"),
        (
            FLAGGED,
            _listing([], supported=False),
            [],
            [_m("openai", "shared")],
            "empty_sentinel",
        ),
    ],
)
async def test_user_key_session_support_matrix(
    monkeypatch,
    tmp_path,
    discovery,
    user_provider,
    resp,
    server_capture,
    catalog,
    expected,
):
    _use_manifest(monkeypatch, tmp_path, [{"id": DECLARED}])
    if server_capture:
        _capture_server(monkeypatch, server_capture)
    discovery(user_provider, resp, catalog=catalog)
    with ai_catalog.scoped_ai_context("alice"):
        scoped = await ai_client.scoped_models()
    if expected == "unmarked_nonempty":
        assert scoped[user_provider]
        assert all("session_supported" not in e for e in scoped[user_provider])
    elif expected == "empty_sentinel":
        assert scoped[user_provider] == []
        assert [e["id"] for e in scoped["openai"]] == ["shared"]
    else:
        _assert_support({e["id"]: e for e in scoped[user_provider]}, expected)


@pytest.mark.asyncio
async def test_flagged_provider_payload_carries_no_manifest_values(
    monkeypatch, tmp_path, discovery
):
    secret = "sk-manifest-secret-not-a-response-field"  # pragma: allowlist secret
    _use_manifest(monkeypatch, tmp_path, [{"id": DECLARED}], api_key=secret)
    _capture_server(
        monkeypatch, [(FLAGGED, DECLARED, None), (FLAGGED, UNDECLARED, None)]
    )
    discovery(catalog=[_m(FLAGGED, DECLARED), _m("openai", "gpt-5.6-luna")])
    payload = await _list_ai_models(monkeypatch, provider="")
    _assert_support(
        {m["id"]: m for m in payload["providers"][FLAGGED]},
        {DECLARED: True, UNDECLARED: False},
    )
    assert all("session_supported" not in e for e in payload["providers"]["openai"])

    serialised = json.dumps(payload)
    for banned in (
        secret,
        "https://gw.example/v1",
        "trustKeyScopedListing",
        "contextWindow",
    ):
        assert banned not in serialised
    for entry in payload["providers"][FLAGGED]:
        assert not ({"apiKey", "baseUrl", "models"} & entry.keys())


@pytest.mark.asyncio
async def test_rejected_personal_key_fallback_and_no_secret_leak(
    keyed_db, monkeypatch, discovery
):
    """#592: rejected personal key respects free-pair gate and never leaks the secret."""
    from rootcoz import config

    secret = "personal-key-must-not-leak"  # pragma: allowlist secret
    monkeypatch.setattr(
        config,
        "get_settings",
        lambda: SimpleNamespace(enable_free_models=True, active_server_providers=""),
    )
    discovery(
        "enmaas",
        catalog=[_m("enmaas", "free-model"), _m("enmaas", "paid-model")],
        key=secret,
        error=_http_err(401),
    )
    await storage.create_user("reporter", role="reviewer")
    await storage.set_free_ai_models([("enmaas", "free-model")], "admin")

    with ai_catalog.scoped_ai_context("reporter"):
        assert await ai_catalog.resolve_ai_selection(
            "enmaas", "free-model"
        ) == ai_catalog.ResolvedAiSelection("enmaas", "free-model", "server")
        with pytest.raises(ValueError, match="administrator grant"):
            await ai_client.resolve_catalog_pair("enmaas", "paid-model")
        with pytest.raises(ValueError) as exc_info:
            await ai_client.resolve_catalog_pair("enmaas", "gone-model")
    detail = str(exc_info.value)
    assert "enmaas" in detail and "rejected" in detail.lower()
    assert "unknown" not in detail.lower() and secret not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live", "declared", "stored", "expected"),
    [
        (False, None, None, False),
        (True, False, False, True),
        (False, True, True, False),
        (None, True, False, True),
        (None, False, True, False),
        (None, None, True, True),
        (None, None, False, False),
    ],
)
async def test_reasoning_follows_what_a_session_runs_with(
    keyed_db, monkeypatch, tmp_path, discovery, live, declared, stored, expected
):
    """Live catalog, then models.json, then the stored listing (#902).

    The live catalog leaves out a provider whose only key is stored in RootCoz.
    """
    entry = {"id": DECLARED}
    _use_manifest(
        monkeypatch,
        tmp_path,
        [entry if declared is None else {**entry, "reasoning": declared}],
    )
    await storage.set_server_provider_key_models(
        FLAGGED, [entry if stored is None else {**entry, "reasoning": stored}]
    )
    discovery(
        catalog=[_m("openai", "other")]
        if live is None
        else [_m(FLAGGED, DECLARED, reasoning=live)]
    )
    scoped = await ai_catalog.load_scoped_catalog("")
    assert [(m["id"], m["reasoning"]) for m in scoped.providers[FLAGGED]] == [
        (DECLARED, expected)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "unflagged", "catalog"),
    [
        # A built-in provider with a stored key needs no trustKeyScopedListing.
        ("openai", {"openai": True}, []),
        # Two providers that differ only in case keep their own flags.
        (FLAGGED, {FLAGGED: True, FLAGGED.lower(): False}, []),
        (FLAGGED, {}, [(FLAGGED, True), (FLAGGED.lower(), False)]),
    ],
)
async def test_reasoning_belongs_to_the_exact_provider(
    keyed_db, monkeypatch, tmp_path, discovery, provider, unflagged, catalog
):
    _use_manifest(
        monkeypatch,
        tmp_path,
        [],
        unflagged={
            name: [{"id": DECLARED, "reasoning": flag}]
            for name, flag in unflagged.items()
        },
    )
    await storage.set_server_provider_key_models(
        provider, [{"id": DECLARED, "reasoning": False}]
    )
    discovery(catalog=[_m(name, DECLARED, reasoning=flag) for name, flag in catalog])
    scoped = await ai_catalog.load_scoped_catalog("")
    assert [m["reasoning"] for m in scoped.providers[provider]] == [True]
