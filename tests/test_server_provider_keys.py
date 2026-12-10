"""Admin-managed server provider credentials and model selection (#347).

Covers encrypted storage, admin CRUD/seeding endpoints, key-scoped model
discovery, generation-gated race protection, deployment/ambient manifest
resolution, scoped-model server pool enforcement, and store-deployment-key.
"""

import json
import logging
import sqlite3
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from pi_sidecar_client import AIResult

from rootcoz import ai_catalog, ai_client, storage
from rootcoz import main as rootcoz_main
from rootcoz.ai_client import call_ai as real_call_ai
from rootcoz.ai_client import call_ai_once as real_call_ai_once
from rootcoz.config import clear_settings_cache
from rootcoz.engine import chat
from rootcoz.main import app
from tests.conftest import capture_main_logs

SECRET = "server-test-key-123"  # pragma: allowlist secret
USER_KEY = "user-key-value-9"  # pragma: allowlist secret
LITERAL_KEY = "plain-manifest-key"  # pragma: allowlist secret
DEPLOYMENT_KEY = "deployment-key-7d1f"  # pragma: allowlist secret
DEPLOYMENT_ENV = "MYGATEWAY_API_KEY"
AMBIENT_KEY = "sk-ambient-4f9c2"  # pragma: allowlist secret gitleaks:allow
FALLBACK_KEY = "google-ambient-71ba"  # pragma: allowlist secret gitleaks:allow
_REAL_PRELOAD = rootcoz_main._safe_preload_sidecar_models

CATALOG = [
    {"provider": "google", "id": "gemini-2.5-pro", "name": "Gemini Pro"},
    {"provider": "google", "id": "gemini-2.5-flash"},
    {"provider": "openai", "id": "gpt-5.6-luna"},
]
ALL_GOOGLE = {"gemini-2.5-pro", "gemini-2.5-flash"}


@pytest.fixture
async def db(tmp_path, monkeypatch):
    db_path = tmp_path / "sp.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    await storage.init_db()
    return db_path


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "server-providers.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("ADMIN_KEY", "sp-bootstrap-key")
    monkeypatch.setenv("SECURE_COOKIES", "false")
    monkeypatch.setenv("DB_PATH", str(db_path))

    async def _hermetic_discovery(provider, api_key):
        return {"modelListingSupported": False, "models": []}

    monkeypatch.setattr(ai_client, "models_for_api_key", _hermetic_discovery)
    monkeypatch.delenv("PI_SIDECAR_AGENT_DIR", raising=False)
    monkeypatch.setattr("rootcoz.main._deployment_listing_state", None)
    monkeypatch.setattr("rootcoz.main._safe_preload_sidecar_models", AsyncMock())
    clear_settings_cache()
    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


@pytest.fixture(autouse=True)
def _hermetic_deployment_env(monkeypatch):
    monkeypatch.setattr(ai_client, "_model_catalog_cache", [])
    for var in (
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
        "XAI_API_KEY",
        "MISTRAL_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    yield


def _hdrs():
    return {"Authorization": "Bearer sp-bootstrap-key"}


def _providers(client):
    res = client.get("/api/admin/server-providers", headers=_hdrs())
    assert res.status_code == 200
    return {p["provider"]: p for p in res.json()["providers"]}


def _add_key(client, provider="google", api_key=SECRET, model="gemini-2.5-pro"):
    body = {"provider": provider, "api_key": api_key}
    if model is not None:
        body["verification_model"] = model
    return client.post("/api/admin/server-providers", headers=_hdrs(), json=body)


def _rotate_key(client, provider="google", api_key=SECRET, model="gemini-2.5-pro"):
    body = {"provider": provider, "api_key": api_key}
    if model is not None:
        body["verification_model"] = model
    return client.post(
        f"/api/admin/server-providers/{provider}/rotate-key",
        headers=_hdrs(),
        json=body,
    )


def _refresh(client, provider="google"):
    return client.post(
        f"/api/admin/server-providers/{provider}/refresh-models", headers=_hdrs()
    )


def _put_models(client, provider, models):
    return client.put(
        f"/api/admin/server-providers/{provider}/models",
        headers=_hdrs(),
        json={"models": models},
    )


def _delete_prov(client, provider="google"):
    return client.delete(f"/api/admin/server-providers/{provider}", headers=_hdrs())


def _store_dep_key(client, provider, model="gpt-5.6-luna"):
    return client.post(
        f"/api/admin/server-providers/{provider}/store-deployment-key",
        headers=_hdrs(),
        json={} if model is None else {"verification_model": model},
    )


def _fake_catalog(mp, catalog):
    async def fake(refresh: bool = False):
        return catalog

    mp.setattr(ai_client, "_get_model_catalog", fake)


def _mock_supported(mp, providers):
    async def fake():
        return providers

    mp.setattr("rootcoz.main.supported_key_providers", fake)


def _mock_verify(mp, outcome):
    verified = []

    async def fake(provider, model, key):
        verified.append((provider, model, key))
        return outcome

    mp.setattr(ai_client, "verify_ai_key", fake)
    return verified


def _mock_discovery(mp, models, *, listing=True, on_call=None):
    calls = []

    async def fake(provider, key):
        calls.append((provider, key))
        if on_call is not None:
            await on_call(provider, key)
        if isinstance(models, Exception):
            raise models
        return {
            "modelListingSupported": listing,
            "models": [
                {
                    "id": e["id"],
                    "name": e.get("name") or e["id"],
                    "provider": provider,
                    "source": e.get("source", "listing"),
                    "capabilities": e.get("capabilities", {}),
                }
                for e in models
            ],
        }

    mp.setattr(ai_client, "models_for_api_key", fake)
    return calls


def _forbid_discovery(mp):
    async def _boom(provider, key):
        raise AssertionError(f"models_for_api_key called for provider={provider}")

    mp.setattr(ai_client, "models_for_api_key", _boom)


def _add_google(client, mp, models, *, listing=True):
    _fake_catalog(mp, CATALOG)
    _mock_supported(mp, ["google"])
    _mock_verify(mp, "accepted")
    _mock_discovery(mp, models, listing=listing)
    res = _add_key(client)
    assert res.status_code == 200 and res.json()["ok"] is True
    return res


def _write_manifest(mp, tmp_path, text: str):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(exist_ok=True)
    (agent_dir / "models.json").write_text(text)
    mp.setenv("PI_SIDECAR_AGENT_DIR", str(agent_dir))
    return agent_dir


def _point_agent_dir(mp, tmp_path, providers):
    return _write_manifest(mp, tmp_path, json.dumps({"providers": providers}))


def _dep_provider(api_key=f"${DEPLOYMENT_ENV}"):
    return {"apiKey": api_key, "trustKeyScopedListing": True}


def _register_providers(mp, *providers):
    mp.setattr(
        ai_client,
        "_model_catalog_cache",
        [{"provider": p, "id": f"{p}/model"} for p in providers],
    )


def _setup_gateway(mp, tmp_path, models=None, *, catalog_id="mygateway/gpt-4o"):
    agent_dir = _point_agent_dir(mp, tmp_path, {"mygateway": _dep_provider()})
    mp.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
    _mock_supported(mp, ["mygateway"])
    _fake_catalog(
        mp, [{"provider": "mygateway", "id": catalog_id}] if catalog_id else []
    )
    calls = _mock_discovery(mp, models) if models is not None else None
    return agent_dir, calls


@contextmanager
def _as_user(username="admin"):
    token = ai_client.ai_username.set(username)
    try:
        yield
    finally:
        ai_client.ai_username.reset(token)


def _mock_selection(mp, provider="p", model="m", source="server"):
    sel = ai_catalog.ResolvedAiSelection(provider, model, source)
    mp.setattr(ai_catalog, "resolve_ai_selection", AsyncMock(return_value=sel))


async def _key_pairs():
    rows = await storage.list_server_provider_key_models()
    return [(r["provider"], r["model"]) for r in rows]


async def _sel_pairs():
    rows = await storage.list_server_provider_models()
    return [(r["provider"], r["model"]) for r in rows]


async def _free_pairs():
    return [(r["provider"], r["model"]) for r in await storage.list_free_ai_models()]


# --- Storage & encryption ---


async def test_storage_roundtrip_encrypted(db):
    await storage.set_server_ai_credential("Google", SECRET, "admin")
    assert await storage.get_server_ai_credential("google") == SECRET
    assert await storage.get_server_ai_credential("openai") is None
    assert b"server-test-key" not in db.read_bytes()

    await storage.set_server_ai_credential("google", "rotated-key-1", "admin")
    listed = await storage.list_server_ai_providers()
    assert [row["provider"] for row in listed] == ["Google"]
    assert "api_key" not in listed[0] and "api_key_enc" not in listed[0]
    assert await storage.get_server_ai_credential("google") == "rotated-key-1"

    await storage.set_server_provider_models(
        "Google", [{"id": "gemini-2.5-pro", "free": True}], "admin"
    )
    assert await storage.delete_server_ai_provider("google") == {
        "selected_models": ["gemini-2.5-pro"],
        "free_models": ["gemini-2.5-pro"],
    }
    assert await storage.get_server_ai_credential("google") is None
    assert await storage.list_server_ai_providers() == []
    assert await _sel_pairs() == [] and await _free_pairs() == []


async def test_corrupt_ciphertext_never_becomes_an_api_key(db, caplog):
    """Corrupt ciphertext surfaces as unreadable and never reaches the sidecar."""
    await storage.set_server_ai_credential("google", SECRET, "admin")
    async with storage._connect_db() as conn:
        await conn.execute(
            "UPDATE server_ai_providers SET api_key_enc ="
            " substr(api_key_enc, 1, 20)"
            " || CASE substr(api_key_enc, 21, 1) WHEN 'X' THEN 'Y' ELSE 'X' END"
            " || substr(api_key_enc, 22)"
        )
        await conn.commit()

    with (
        capture_main_logs(caplog, logging.WARNING, logger=storage.logger),
        pytest.raises(storage.UnreadableAiCredentialsError),
    ):
        await storage.get_server_ai_credential("google")
    assert "refusing access" in caplog.text
    assert await ai_client.server_provider_key("google") is None


async def test_model_selection_free_pair_sync_and_case_replacement(db):
    await storage.set_server_provider_models(
        "Google",
        [{"id": "gemini-2.5-pro", "free": True}, {"id": "gemini-2.5-flash"}],
        "admin",
    )
    assert set(await _sel_pairs()) == {
        ("Google", "gemini-2.5-pro"),
        ("Google", "gemini-2.5-flash"),
    }
    assert await _free_pairs() == [("Google", "gemini-2.5-pro")]

    await storage.set_free_ai_models([("other", "m1")], "admin")
    await storage.set_server_provider_models(
        "google", [{"id": "gemini-2.5-flash", "free": False}], "admin"
    )
    assert await _free_pairs() == [("other", "m1")]
    assert await _sel_pairs() == [("google", "gemini-2.5-flash")]


async def test_key_scoped_models_storage_roundtrip(db):
    """Key-scoped rows preserve capabilities/reasoning, dedupe IDs, and clear cleanly."""
    caps = {"inputTokenLimit": 1000000, "outputTokenLimit": 65536}
    ok = await storage.set_server_provider_key_models(
        "google",
        [
            {"id": "g-pro", "name": "Pro", "capabilities": caps, "reasoning": True},
            {"id": "g-flash", "reasoning": False},
            {"id": "g-3"},
            {"id": "g-3"},
        ],
    )
    assert ok is True
    by_id = {r["model"]: r for r in await storage.list_server_provider_key_models()}
    assert sorted(by_id) == ["g-3", "g-flash", "g-pro"]
    assert by_id["g-pro"]["name"] == "Pro" and by_id["g-pro"]["capabilities"] == caps
    assert by_id["g-pro"]["reasoning"] is True
    assert by_id["g-flash"]["reasoning"] is False
    assert by_id["g-3"]["capabilities"] is None and by_id["g-3"]["reasoning"] is None

    await storage.set_server_provider_key_models("Google", [{"id": "g-flash"}])
    assert [(p.lower(), m) for p, m in await _key_pairs()] == [("google", "g-flash")]
    await storage.set_server_provider_key_models("google", [])
    assert await _key_pairs() == []
    await storage.set_server_provider_key_models("google", [{"id": "g-pro"}])
    await storage.set_server_ai_credential("google", SECRET, "admin")
    await storage.delete_server_ai_provider("google")
    assert await _key_pairs() == []


async def test_guarded_write_skips_when_a_credential_is_stored(db):
    await storage.set_server_ai_credential("openai", SECRET, "admin")
    await storage.set_server_provider_key_models(
        "openai", [{"id": "ambient-model"}], status="supported"
    )
    assert not await storage.set_server_provider_key_models(
        "openai",
        [{"id": "deployment-model"}],
        status="supported",
        only_without_stored_credential=True,
    )
    assert await _key_pairs() == [("openai", "ambient-model")]
    assert (await storage.list_server_ai_providers())[0][
        "key_capture_status"
    ] == "supported"

    await storage.delete_server_ai_provider("openai")
    assert await storage.set_server_provider_key_models(
        "openai",
        [{"id": "deployment-model"}],
        status="supported",
        only_without_stored_credential=True,
    )


async def test_stale_capture_write_and_cas_are_generation_gated(db):
    """Monotonic generations gate stale captures, re-adds, and CAS credential writes."""
    first = await storage.set_server_ai_credential("google", SECRET, "admin")
    with pytest.raises(storage.ServerCredentialConflictError):
        await storage.set_server_ai_credential(
            "google", "fresh-add-key", "admin", expect_absent=True
        )
    second = await storage.set_server_ai_credential("google", SECRET, "admin")
    assert second == first + 1
    assert await storage.get_server_credential_generation("google") == second
    with pytest.raises(storage.ServerCredentialConflictError):
        await storage.set_server_ai_credential(
            "google", "stale-rot-key", "admin", expected_generation=first
        )
    assert not await storage.set_server_provider_key_models(
        "google", [{"id": "m"}], expected_generation=first
    )
    assert await _key_pairs() == []

    other = await storage.set_server_ai_credential("openai", SECRET, "admin")
    await storage.delete_server_ai_provider("google")
    assert not await storage.set_server_provider_key_models(
        "google", [{"id": "m"}], expected_generation=second
    )
    readded = await storage.set_server_ai_credential("google", SECRET, "admin")
    assert readded > other
    assert not await storage.set_server_provider_key_models(
        "google", [{"id": "m"}], expected_generation=second
    )

    assert await storage.set_server_provider_key_models(
        "google", [{"id": "m"}], expected_generation=readded, status="supported"
    )
    assert await storage.set_server_provider_key_capture_status(
        "google", "unavailable", expected_generation=readded
    )
    assert await _key_pairs() == [("google", "m")]
    provs = {p["provider"]: p for p in await storage.list_server_ai_providers()}
    assert provs["google"]["key_capture_status"] == "unavailable"


# --- Admin auth & CRUD / seeding endpoints ---


def test_endpoints_require_admin(client):
    assert client.get("/api/admin/server-providers").status_code == 403
    key = client.post(
        "/api/admin/users/create",
        headers=_hdrs(),
        json={"username": "plain-user", "role": "operator"},
    ).json()["api_key"]
    for method, path in (
        ("get", "/api/admin/server-providers"),
        ("post", "/api/admin/server-providers"),
        ("put", "/api/admin/server-providers/google/models"),
        ("delete", "/api/admin/server-providers/google"),
        ("post", "/api/admin/server-providers/google/rotate-key"),
        ("post", "/api/admin/server-providers/google/store-deployment-key"),
    ):
        res = getattr(client, method)(path, headers={"Authorization": f"Bearer {key}"})
        assert res.status_code == 403, (method, path)


async def test_add_and_rotate_key_validation_and_lifecycle(client, monkeypatch):
    _fake_catalog(monkeypatch, CATALOG)
    _mock_supported(monkeypatch, ["google"])

    assert _add_key(client, "openai", SECRET, "m").status_code == 400
    assert (
        _add_key(client, "google", "short", "m").status_code == 400
    )  # pragma: allowlist secret
    assert _rotate_key(client, "google", SECRET, "m").status_code == 404

    verified = _mock_verify(monkeypatch, "rejected")
    rejected = _add_key(client)
    assert rejected.status_code == 200 and not rejected.json()["ok"]
    assert rejected.json()["outcome"] == "rejected"
    assert verified == [("google", "gemini-2.5-pro", SECRET)]
    assert await storage.list_server_ai_providers() == []

    _mock_verify(monkeypatch, "accepted")
    accepted = _add_key(client)
    assert accepted.status_code == 200 and accepted.json() == {
        "outcome": "accepted",
        "ok": True,
    }
    assert SECRET not in accepted.text
    assert [r["provider"] for r in await storage.list_server_ai_providers()] == [
        "google"
    ]
    assert _add_key(client).status_code == 409

    rotated_key = "rotated-key-value-222"
    verified = _mock_verify(monkeypatch, "accepted")
    _mock_discovery(monkeypatch, [{"id": "gemini-3-pro"}])
    rotated = _rotate_key(client, "google", rotated_key)
    assert rotated.status_code == 200 and rotated.json()["ok"] is True
    assert verified == [("google", "gemini-2.5-pro", rotated_key)]
    assert await storage.get_server_ai_credential("google") == rotated_key
    events = (await storage.list_audit_events(action="provider.key.rotate"))["events"]
    assert len(events) == 1 and events[0]["outcome"] == "success"


@pytest.mark.parametrize(
    "sup,pre,posted,status,stored",
    [
        (["EnMaaS"], None, "enmaas", 200, "EnMaaS"),
        (["Foo", "foo"], None, "foo", 200, "foo"),
        (["EnMaaS"], "enmaas", "EnMaaS", 409, "enmaas"),
        (["google"], "Google", "google", 409, "Google"),
    ],
)
async def test_add_provider_case_matching(
    client, monkeypatch, sup, pre, posted, status, stored
):
    _fake_catalog(monkeypatch, [{"provider": p, "id": "m"} for p in sup])
    _mock_supported(monkeypatch, sup)
    verified = _mock_verify(monkeypatch, "accepted")
    if pre is not None:
        await storage.set_server_ai_credential(pre, SECRET, "admin")

    res = _add_key(client, posted, SECRET, "m")
    assert res.status_code == status
    assert [r["provider"] for r in await storage.list_server_ai_providers()] == [stored]
    if status == 200:
        assert verified == [(stored, "m", SECRET)]
        entry = _providers(client)[stored]
        assert entry["has_key"] and entry["supports_key"]
    else:
        assert _delete_prov(client, posted).status_code == 200
        assert await storage.list_server_ai_providers() == []


@pytest.mark.parametrize(
    "cat,models,listing,status,selected,audit",
    [
        (CATALOG, [], False, 200, ALL_GOOGLE, "success"),
        (None, [{"id": "gemini-3-pro"}], True, 200, {"gemini-3-pro"}, "success"),
        (CATALOG, RuntimeError("down"), True, 200, ALL_GOOGLE, "success"),
        (None, RuntimeError("down"), True, 503, set(), "failure"),
    ],
)
async def test_add_seeding_matrix(
    client, monkeypatch, cat, models, listing, status, selected, audit
):
    cat_mock = AsyncMock(return_value=None) if cat is None else None
    if cat_mock is not None:
        monkeypatch.setattr(rootcoz_main, "bounded_model_catalog", cat_mock)
    else:
        _fake_catalog(monkeypatch, cat)
    _mock_supported(monkeypatch, ["google"])
    _mock_verify(monkeypatch, "accepted")
    _mock_discovery(monkeypatch, models, listing=listing)
    if status == 200 and not listing:
        await storage.set_free_ai_models([("google", "gemini-2.5-flash")], "admin")

    assert _add_key(client).status_code == status
    assert {m for _, m in await _sel_pairs()} == selected
    events = (await storage.list_audit_events(action="provider.key.store"))["events"]
    assert len(events) == 1 and events[0]["outcome"] == audit
    assert SECRET not in json.dumps(events[0])

    if status == 503:
        assert await storage.list_server_ai_providers() == []
        assert events[0]["details"] == {"reason": "http_503", "provider": "google"}
    else:
        assert await storage.get_server_ai_credential("google") == SECRET
        if cat_mock is not None:
            cat_mock.assert_not_awaited()
        if not listing:
            assert await _free_pairs() == [("google", "gemini-2.5-flash")]
            await ai_client.require_selected_server_pair("google", "gemini-2.5-flash")
            assert not _providers(client)["google"]["key_scoped"]


async def test_existing_selection_survives_add_and_rotate_without_catalog(
    client, monkeypatch
):
    monkeypatch.setattr(
        rootcoz_main, "bounded_model_catalog", AsyncMock(return_value=None)
    )
    _mock_supported(monkeypatch, ["google"])
    _mock_verify(monkeypatch, "accepted")
    _mock_discovery(monkeypatch, RuntimeError("down"))
    await storage.set_server_ai_credential("google", "old-key-value-2", "admin")
    await storage.set_server_provider_models(
        "google", [{"id": "gemini-2.5-pro"}], "admin"
    )

    assert _rotate_key(client).status_code == 200
    assert await storage.get_server_ai_credential("google") == SECRET
    assert await _sel_pairs() == [("google", "gemini-2.5-pro")]
    events = (await storage.list_audit_events(action="provider.key.rotate"))["events"]
    assert events[0]["outcome"] == "success"

    await storage.delete_server_ai_provider("google")
    await storage.set_server_provider_models(
        "google", [{"id": "gemini-2.5-pro"}], "admin"
    )
    _fake_catalog(monkeypatch, CATALOG)
    assert _add_key(client).status_code == 200
    assert await _sel_pairs() == [("google", "gemini-2.5-pro")]


@pytest.mark.parametrize("empty", [False, True])
async def test_add_key_scoped_capture_and_empty_listing(client, monkeypatch, empty):
    caps = {"inputTokenLimit": 2000000, "outputTokenLimit": 65536}
    discovered = (
        []
        if empty
        else [
            {"id": "gemini-2.5-pro", "name": "Gemini Pro"},
            {"id": "gemini-3-pro", "capabilities": caps},
            {"id": "manifest-only", "source": "manifest"},
        ]
    )
    _add_google(client, monkeypatch, discovered)
    want = [] if empty else ["gemini-2.5-pro", "gemini-3-pro"]
    assert [m for _, m in await _key_pairs()] == ([""] if empty else want)

    providers = _providers(client)
    assert providers["google"]["key_scoped"] and not providers["openai"]["key_scoped"]
    assert [m["id"] for m in providers["google"]["models"]] == want

    scoped = await ai_client.scoped_models()
    if empty:
        assert "google" not in scoped
    else:
        assert [m["id"] for m in scoped["google"]] == want
        g3 = next(m for m in scoped["google"] if m["id"] == "gemini-3-pro")
        assert g3["verified"] is True and g3["capabilities"] == caps
        await ai_client.require_selected_server_pair("google", "gemini-3-pro")


async def test_rotate_and_refresh_models_lifecycle(client, monkeypatch):
    _add_google(
        client, monkeypatch, [{"id": "gemini-2.5-pro"}, {"id": "gemini-2.5-flash"}]
    )
    _put_models(
        client,
        "google",
        [
            {"id": "gemini-2.5-pro", "included": True, "free": False},
            {"id": "gemini-2.5-flash", "included": False, "free": False},
        ],
    )
    _mock_verify(monkeypatch, "accepted")
    _mock_discovery(monkeypatch, [{"id": "gemini-2.5-pro"}])
    assert _rotate_key(client).status_code == 200
    assert await _key_pairs() == [("google", "gemini-2.5-pro")]
    assert await _sel_pairs() == [("google", "gemini-2.5-pro")]

    _mock_discovery(monkeypatch, [{"id": "gemini-2.5-pro"}, {"id": "gemini-3-pro"}])
    assert _refresh(client).json() == {
        "ok": True,
        "status": "supported",
        "model_count": 2,
    }
    assert set(await _key_pairs()) == {
        ("google", "gemini-2.5-pro"),
        ("google", "gemini-3-pro"),
    }
    assert await _sel_pairs() == [("google", "gemini-2.5-pro")]

    _put_models(
        client, "google", [{"id": "gemini-2.5-pro", "included": False, "free": False}]
    )
    assert _refresh(client).status_code == 200
    assert await _sel_pairs() == [] and "google" not in await ai_client.scoped_models()

    _mock_discovery(monkeypatch, httpx.ConnectError("down"))
    assert _refresh(client).json()["status"] == "unavailable"
    provs = _providers(client)
    assert provs["google"]["key_scoped"]
    assert provs["google"]["key_scoped_status"] == "unavailable"
    assert provs["openai"]["key_scoped_status"] is None

    _mock_discovery(monkeypatch, [], listing=False)
    _refresh(client)
    g = _providers(client)["google"]
    assert not g["key_scoped"] and g["key_scoped_status"] == "unsupported"

    _mock_supported(monkeypatch, ["google", "openai"])
    assert _refresh(client, "openai").status_code == 404
    assert _refresh(client, "nosuch").status_code == 400


async def test_models_and_free_models_endpoints_sync_and_validate(client, monkeypatch):
    _add_google(client, monkeypatch, [{"id": "gemini-2.5-pro"}, {"id": "gemini-3-pro"}])
    bad = _put_models(client, "google", [{"id": "no-such", "included": True}])
    assert bad.status_code == 400
    assert bad.json()["detail"]["unknown"] == [
        {"provider": "google", "model": "no-such"}
    ]

    saved = _put_models(
        client,
        "google",
        [
            {"id": "gemini-2.5-pro", "included": False, "free": True},
            {"id": "gemini-3-pro", "included": True},
        ],
    )
    assert saved.status_code == 200
    by_id = {m["id"]: m for m in saved.json()["models"]}
    assert by_id["gemini-2.5-pro"] == {
        "id": "gemini-2.5-pro",
        "included": True,
        "free": True,
    }
    assert not by_id["gemini-3-pro"]["free"]
    assert await _free_pairs() == [("google", "gemini-2.5-pro")]

    _put_models(client, "google", [{"id": "gemini-2.5-pro", "included": True}])
    assert await _free_pairs() == []

    ver = client.get("/api/admin/free-models", headers=_hdrs()).json()["version"]
    free_put = client.put(
        "/api/admin/free-models",
        headers=_hdrs(),
        json={
            "models": [
                {"provider": "google", "model": "gemini-3-pro"},
                {"provider": "openai", "model": "gpt-5.6-luna"},
            ],
            "expected_version": ver,
        },
    )
    assert free_put.status_code == 200
    assert set(await _sel_pairs()) == {
        ("google", "gemini-2.5-pro"),
        ("google", "gemini-3-pro"),
    }
    scoped_g = {m["id"]: m for m in (await ai_client.scoped_models())["google"]}
    card_g = {m["id"]: m for m in _providers(client)["google"]["models"]}
    assert scoped_g["gemini-3-pro"]["free"] and card_g["gemini-3-pro"]["free"]


@pytest.mark.parametrize("free_only", [False, True])
async def test_delete_endpoint_warnings_and_404(client, monkeypatch, free_only):
    _fake_catalog(monkeypatch, CATALOG)
    if free_only:
        await storage.set_free_ai_models([("google", "gemini-2.5-pro")], "admin")
        want_sel = []
    else:
        await storage.set_server_ai_credential("google", SECRET, "admin")
        await storage.set_server_provider_models(
            "google", [{"id": "gemini-2.5-pro", "free": True}], "admin"
        )
        want_sel = ["gemini-2.5-pro"]

    res = _delete_prov(client)
    assert res.status_code == 200 and res.json() == {
        "ok": True,
        "warnings": {"selected_models": want_sel, "free_models": ["gemini-2.5-pro"]},
    }
    assert await storage.list_server_ai_providers() == []
    assert await _sel_pairs() == [] and await _free_pairs() == []
    assert _delete_prov(client).status_code == 404


# --- Scoped model pool, session integration & deselected model blocking ---


async def test_scoped_models_pool_filtering(client, monkeypatch):
    _fake_catalog(monkeypatch, CATALOG)
    _mock_supported(monkeypatch, [])
    assert [m["id"] for m in (await ai_client.scoped_models())["google"]] == [
        "gemini-2.5-pro",
        "gemini-2.5-flash",
    ]

    await storage.set_server_ai_credential("google", SECRET, "admin")
    await storage.set_server_provider_key_models(
        "google",
        [
            {"id": "gemini-2.5-pro"},
            {"id": "gemini-3-pro"},
            {"id": "broken-limits", "capabilities": {"inputTokenLimit": 1000000}},
        ],
    )
    assert "google" not in await ai_client.scoped_models()

    await storage.set_server_provider_models(
        "google", [{"id": "gemini-2.5-pro"}, {"id": "broken-limits"}], "admin"
    )
    await storage.set_server_ai_credential("MyGateway", SECRET, "admin")
    await storage.set_server_provider_key_models(
        "MyGateway", [{"id": "gw-model", "name": "Gateway Model"}]
    )
    await storage.set_server_provider_models("MyGateway", [{"id": "gw-model"}], "admin")

    scoped = await ai_client.scoped_models()
    assert [m["id"] for m in scoped["google"]] == ["gemini-2.5-pro"]
    assert [m["id"] for m in scoped["openai"]] == ["gpt-5.6-luna"]
    assert "MyGateway" in scoped and "mygateway" not in scoped
    assert scoped["MyGateway"][0]["verified"] is True
    listed = _providers(client)
    assert "MyGateway" in listed and "mygateway" not in listed


async def test_deselected_model_and_empty_selection_not_exposed(client, monkeypatch):
    _fake_catalog(monkeypatch, CATALOG)
    res = _put_models(
        client,
        "google",
        [
            {"id": "gemini-2.5-pro", "included": True},
            {"id": "gemini-2.5-flash", "included": False},
        ],
    )
    assert res.status_code == 200
    assert await _sel_pairs() == [("google", "gemini-2.5-pro")]
    assert [m["id"] for m in (await ai_client.scoped_models())["google"]] == [
        "gemini-2.5-pro"
    ]
    g_models = {m["id"]: m for m in _providers(client)["google"]["models"]}
    assert not g_models["gemini-2.5-flash"]["included"]

    await storage.set_server_ai_credential("google", SECRET, "admin")
    assert _put_models(client, "google", []).status_code == 200
    assert await _sel_pairs() == []
    scoped = await ai_client.scoped_models()
    assert scoped.get("google", []) == []
    assert [m["id"] for m in scoped["openai"]] == ["gpt-5.6-luna"]


@pytest.mark.parametrize("mode", ["server_key", "ambient", "call_ai_once"])
async def test_call_ai_server_key_and_ambient_flow(db, monkeypatch, mode):
    if mode != "ambient":
        await storage.set_server_ai_credential("p", SECRET, "admin")
        await storage.set_server_provider_models("p", [{"id": "m"}], "admin")
    _mock_selection(monkeypatch)
    sidecar = AsyncMock(return_value=AIResult(success=True, text="ok", session_id="s1"))
    monkeypatch.setattr(ai_client, "_call_ai", sidecar)
    mock_client = MagicMock(delete_session=AsyncMock())
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: mock_client)

    with _as_user("admin"):
        if mode == "call_ai_once":
            res = await real_call_ai_once("prompt", ai_provider="p", ai_model="m")
            assert res.success and res.credential_source == "server"
            assert sidecar.call_args.kwargs["api_key"] == SECRET
            mock_client.delete_session.assert_awaited_once_with("s1")
            assert res.session_id is None
        else:
            res = await real_call_ai("prompt", ai_provider="p", ai_model="m")
            assert res.success and res.credential_source == "server"
            if mode == "server_key":
                assert sidecar.call_args.kwargs["api_key"] == SECRET
                assert (
                    await storage.get_ai_session_source("s1", "admin", "p") == "server"
                )
            else:
                assert "api_key" not in sidecar.call_args.kwargs


@pytest.mark.parametrize("excluded", [False, True])
async def test_user_key_wins_over_server_key_and_ignores_exclusions(
    db, monkeypatch, excluded
):
    await storage.create_user("alice")
    await storage.update_user_ai_credential("alice", "p", USER_KEY)
    await storage.set_server_ai_credential("p", SECRET, "admin")
    if excluded:
        await storage.set_server_provider_models("p", [{"id": "other"}], "admin")
    _mock_selection(monkeypatch, source="user")
    monkeypatch.setattr(
        ai_client, "supported_key_providers", AsyncMock(return_value=["p"])
    )
    sidecar = AsyncMock(return_value=AIResult(success=True, text="ok", session_id="s4"))
    monkeypatch.setattr(ai_client, "_call_user_session", sidecar)

    with _as_user("alice"):
        res = await real_call_ai("prompt", ai_provider="p", ai_model="m")
    assert res.success and res.credential_source == "user"
    assert sidecar.call_args.kwargs["api_key"] == USER_KEY


@pytest.mark.parametrize("surface", ["call_ai", "call_ai_once", "chat"])
async def test_deselected_model_blocked_on_server_credentials(
    db, tmp_path, monkeypatch, surface
):
    await storage.set_server_ai_credential("p", SECRET, "admin")
    await storage.set_server_provider_models(
        "p", [] if surface == "call_ai_once" else [{"id": "other"}], "admin"
    )
    _mock_selection(monkeypatch)
    sidecar = AsyncMock(return_value=AIResult(success=True, text="ok"))
    monkeypatch.setattr(ai_client, "_call_ai", sidecar)
    create = AsyncMock(return_value="chat-sid")
    monkeypatch.setattr(ai_client, "session_key", AsyncMock(return_value=None))
    monkeypatch.setattr(
        ai_client,
        "server_provider_key_with_generation",
        AsyncMock(return_value=(SECRET, None)),
    )
    monkeypatch.setattr(chat, "create_session_safely", create)
    monkeypatch.setattr(chat, "get_sidecar_client", lambda: object())

    with _as_user("admin"):
        if surface == "call_ai":
            with pytest.raises(ai_client.ExcludedServerModelError) as exc:
                await real_call_ai("prompt", ai_provider="p", ai_model="m")
            assert "'m'" in str(exc.value) and "'p'" in str(exc.value)
            sidecar.assert_not_called()
            await storage.set_server_provider_models("p", [{"id": "m"}], "admin")
            restored = await real_call_ai("prompt", ai_provider="p", ai_model="m")
            assert restored.success and restored.credential_source == "server"
        elif surface == "call_ai_once":
            with pytest.raises(ai_client.ExcludedServerModelError, match="'m'"):
                await real_call_ai_once("prompt", ai_provider="p", ai_model="m")
            sidecar.assert_not_called()
        else:
            res = await chat._create_chat_session(
                system_prompt="hi", ai_provider="p", ai_model="m", repo_path=tmp_path
            )
            assert res is None and create.await_count == 0


async def test_chat_session_uses_server_key_with_server_source(
    db, tmp_path, monkeypatch
):
    create = AsyncMock(return_value="chat-sid")
    _mock_selection(monkeypatch, "openai", "m", "server")
    monkeypatch.setattr(ai_client, "session_key", AsyncMock(return_value=None))
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    monkeypatch.setattr(
        ai_client,
        "server_provider_key_with_generation",
        AsyncMock(return_value=(SECRET, 5)),
    )
    monkeypatch.setattr(chat, "create_session_safely", create)
    monkeypatch.setattr(chat, "get_sidecar_client", lambda: object())
    sid = await chat._create_chat_session(
        system_prompt="hi", ai_provider="openai", ai_model="m", repo_path=tmp_path
    )
    assert sid == "chat-sid"
    kw = create.call_args.kwargs
    assert kw["server_api_key"] == SECRET and kw["server_generation"] == 5
    assert "api_key" not in kw

    seen = {}

    async def sidecar(req):
        if req.url.path == "/sessions":
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"session_id": "server-keyed-sid"})
        return httpx.Response(200, json={"text": "reply"})

    sc = ai_client.SidecarClient.__new__(ai_client.SidecarClient)
    sc._client = httpx.AsyncClient(
        transport=httpx.MockTransport(sidecar), base_url="http://sidecar"
    )
    try:
        with _as_user("admin"):
            sid = await ai_client.create_session_safely(
                sc,
                provider="openai",
                model="m",
                system_prompt="test",
                tools=[],
                server_api_key=SECRET,
            )
        assert sid == "server-keyed-sid" and seen["body"]["api_key"] == SECRET
        src = await storage.get_ai_session_source("server-keyed-sid", "admin", "openai")
        assert src == "server"
    finally:
        await sc._client.aclose()


# --- Generation-gating & concurrent capture races ---


@pytest.mark.parametrize(
    "endpoint,side_effect,status",
    [
        ("/api/admin/server-providers", [[], [{"provider": "google"}]], 409),
        (
            "/api/admin/server-providers/google/rotate-key",
            [[{"provider": "google"}], []],
            404,
        ),
    ],
)
async def test_concurrent_verification_recheck_races(
    client, monkeypatch, endpoint, side_effect, status
):
    _fake_catalog(monkeypatch, CATALOG)
    _mock_supported(monkeypatch, ["google"])
    verified = _mock_verify(monkeypatch, "accepted")
    stored = AsyncMock()
    monkeypatch.setattr(storage, "set_server_ai_credential", stored)
    monkeypatch.setattr(
        storage, "list_server_ai_providers", AsyncMock(side_effect=side_effect)
    )
    body = {
        "provider": "google",
        "api_key": SECRET,
        "verification_model": "gemini-2.5-pro",
    }
    res = client.post(endpoint, headers=_hdrs(), json=body)
    assert res.status_code == status
    assert verified == [("google", "gemini-2.5-pro", SECRET)]
    stored.assert_not_awaited()


async def test_overlapping_cas_add_and_rotate_races(client, monkeypatch):
    _fake_catalog(monkeypatch, CATALOG)
    _mock_supported(monkeypatch, ["google"])
    _mock_verify(monkeypatch, "accepted")
    _mock_discovery(monkeypatch, [{"id": "gemini-2.5-pro"}])
    with monkeypatch.context() as mp:
        mp.setattr(
            rootcoz_main, "_has_stored_server_key", AsyncMock(return_value=False)
        )
        first = _add_key(client, "google", SECRET)
        raced = _add_key(
            client, "google", "second-admin-key-value"
        )  # pragma: allowlist secret
    assert first.status_code == 200 and raced.status_code == 409
    assert "concurrently" in raced.json()["detail"]
    assert await storage.get_server_ai_credential("google") == SECRET
    events = (await storage.list_audit_events(action="provider.key.store"))["events"]
    assert sorted(e["outcome"] for e in events) == ["failure", "success"]
    assert next(e for e in events if e["outcome"] == "failure")["details"] == {
        "reason": "conflict",
        "provider": "google",
    }
    assert SECRET not in json.dumps(events)

    rows_before = await storage.list_server_provider_key_models()
    winner = "winning-key-value-111"

    async def winner_lands(provider, key):
        await storage.set_server_ai_credential(provider, winner, "other-admin")

    _mock_discovery(monkeypatch, [{"id": "gemini-9-stale"}], on_call=winner_lands)
    loser = _rotate_key(
        client, "google", "older-rotation-key-value"
    )  # pragma: allowlist secret
    assert loser.status_code == 409 and "concurrently" in loser.json()["detail"]
    assert await storage.get_server_ai_credential("google") == winner
    assert await storage.list_server_provider_key_models() == rows_before


@pytest.mark.parametrize("rotated_key", ["newer-key-value-9", SECRET])
async def test_concurrent_rotation_supersedes_stale_add_capture(
    client, monkeypatch, rotated_key
):
    _fake_catalog(monkeypatch, CATALOG)
    _mock_supported(monkeypatch, ["google"])
    _mock_verify(monkeypatch, "accepted")
    calls = _mock_discovery(monkeypatch, [{"id": "gemini-2.5-pro"}])
    real_set = storage.set_server_ai_credential

    async def set_then_rotate(provider, key, updated_by, **kwargs):
        gen = await real_set(provider, key, updated_by, **kwargs)
        await real_set(provider, rotated_key, "other-admin")
        return gen

    monkeypatch.setattr(storage, "set_server_ai_credential", set_then_rotate)
    added = _add_key(client)
    assert added.status_code == 200 and added.json()["ok"] is True
    assert await storage.get_server_ai_credential("google") == rotated_key
    assert await _key_pairs() == [] and calls == [("google", SECRET)]


async def test_rotate_with_failing_discovery_clears_previous_key_rows(
    client, monkeypatch
):
    _add_google(client, monkeypatch, [{"id": "gemini-2.5-pro"}, {"id": "gemini-3-pro"}])
    assert "gemini-3-pro" in [
        m["id"] for m in (await ai_client.scoped_models())["google"]
    ]

    _mock_verify(monkeypatch, "accepted")
    _mock_discovery(monkeypatch, httpx.ConnectError("down"))
    rotated = _rotate_key(
        client,
        "google",
        "new-key-with-failing-discovery-1",  # pragma: allowlist secret
    )
    assert rotated.status_code == 200 and rotated.json()["ok"] is True
    assert await _key_pairs() == []
    entry = _providers(client)["google"]
    assert not entry["key_scoped"] and entry["key_scoped_status"] == "unavailable"
    assert [m["id"] for m in (await ai_client.scoped_models())["google"]] == [
        "gemini-2.5-pro"
    ]

    _mock_discovery(monkeypatch, [{"id": "gemini-2.5-pro"}])
    assert _refresh(client).json()["status"] == "supported"
    _mock_discovery(monkeypatch, httpx.ConnectError("down"))
    assert _refresh(client).json()["status"] == "unavailable"
    assert await _key_pairs() == [("google", "gemini-2.5-pro")]


@pytest.mark.parametrize(
    "mode", ["rot_rows", "rot_status", "del_discovery", "del_gen_read"]
)
async def test_refresh_mid_capture_races(client, monkeypatch, mode):
    _add_google(client, monkeypatch, [{"id": "gemini-2.5-pro"}])
    real_set_cred = storage.set_server_ai_credential

    def _wrap(target, attr, before):
        orig = getattr(target, attr)

        async def _hook(*args, **kwargs):
            await before(args[0])
            return await orig(*args, **kwargs)

        monkeypatch.setattr(target, attr, _hook)

    hooks = {
        "rot_rows": (
            storage,
            "set_server_provider_key_models",
            lambda p: real_set_cred(p, "rot-1", "admin"),
        ),
        "rot_status": (
            storage,
            "set_server_provider_key_capture_status",
            lambda p: real_set_cred(p, "rot-2", "admin"),
        ),
        "del_discovery": (
            ai_client,
            "models_for_api_key",
            storage.delete_server_ai_provider,
        ),
        "del_gen_read": (
            storage,
            "get_server_ai_credential_with_generation",
            storage.delete_server_ai_provider,
        ),
    }
    if mode == "rot_status":
        _mock_discovery(monkeypatch, httpx.ConnectError("down"))
    _wrap(*hooks[mode])

    res = _refresh(client)
    if mode == "del_gen_read":
        assert res.status_code == 404
        assert res.json()["detail"] == "Provider 'google' has no stored key"
        assert await _key_pairs() == []
    else:
        assert res.status_code == 200 and res.json()["status"] == "superseded"
        if mode == "del_discovery":
            assert await _key_pairs() == []
            assert await storage.get_server_ai_credential("google") is None
        elif mode == "rot_status":
            status = (await storage.list_server_ai_providers())[0]["key_capture_status"]
            assert status == "supported"
        else:
            assert res.json()["model_count"] == 0
            assert await _key_pairs() == [("google", "gemini-2.5-pro")]


# --- Admin card listing & provider merging ---


async def test_list_reports_key_managed_unmanaged_and_deployment_flags(
    client, monkeypatch
):
    _register_providers(monkeypatch, "google", "openai", "mistral")
    _fake_catalog(
        monkeypatch, CATALOG + [{"provider": "mistral", "id": "mistral-large"}]
    )
    _mock_supported(monkeypatch, ["google", "openai", "mistral"])
    _mock_discovery(monkeypatch, [], listing=False)
    monkeypatch.setenv("GEMINI_API_KEY", AMBIENT_KEY)
    await storage.set_server_ai_credential("mistral", SECRET, "admin")
    await storage.set_server_provider_models(
        "mistral", [{"id": "mistral-large", "free": True}], "admin"
    )

    res = client.get("/api/admin/server-providers", headers=_hdrs())
    assert res.status_code == 200 and SECRET not in res.text
    providers = {p["provider"]: p for p in res.json()["providers"]}

    m = providers["mistral"]
    assert m["has_key"] and m["verified"] and m["managed"] and m["can_refresh_models"]
    assert not m["has_deployment_credential"] and m["key_scoped_source"] is None
    assert m["models"][0] == {
        "id": "mistral-large",
        "name": "mistral-large",
        "included": True,
        "free": True,
    }
    assert providers["google"]["has_deployment_credential"]
    assert providers["google"]["key_scoped_source"] is None

    o = providers["openai"]
    assert (
        not o["managed"]
        and not o["has_deployment_credential"]
        and o["models"][0]["included"]
    )
    draft = [
        {"id": x["id"], "included": x["included"], "free": x["free"]}
        for x in o["models"]
    ]
    assert _put_models(client, "openai", draft).status_code == 200
    assert [x["id"] for x in (await ai_client.scoped_models())["openai"]] == [
        "gpt-5.6-luna"
    ]


@pytest.mark.parametrize(
    "supported,stored_key,expected",
    [
        (["google"], "Google", ["google", "openai"]),
        (["google", "openai", "deepseek"], None, ["deepseek", "google", "openai"]),
        (["google", "openai"], "google", ["google", "openai"]),
    ],
)
async def test_list_merges_catalog_registry_and_stored_key_casing(
    client, monkeypatch, supported, stored_key, expected
):
    _fake_catalog(monkeypatch, CATALOG)
    _mock_supported(monkeypatch, supported)
    if stored_key:
        await storage.set_server_ai_credential(stored_key, SECRET, "admin")

    providers = _providers(client)
    assert sorted(providers) == sorted(expected)
    if stored_key:
        assert providers["google"]["has_key"] and providers["google"]["supports_key"]
        assert [m["id"] for m in providers["google"]["models"]] == [
            "gemini-2.5-pro",
            "gemini-2.5-flash",
        ]
    if "deepseek" in providers:
        d = providers["deepseek"]
        assert d["models"] == [] and d["supports_key"] and not d["has_key"]
        assert not d["can_refresh_models"]


async def test_picker_and_card_agree_on_membership_and_manifest_reads(
    client, monkeypatch, tmp_path, caplog
):
    agent_dir = _point_agent_dir(
        monkeypatch,
        tmp_path,
        {"sidecaronly": {"apiKey": LITERAL_KEY}, "mygateway": _dep_provider()},
    )
    monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
    monkeypatch.setenv("OPENAI_API_KEY", AMBIENT_KEY)
    _register_providers(monkeypatch, "mygateway", "openai", "catalogonly")
    cat_provs = ("mygateway", "openai", "catalogonly", "storedonly")
    _fake_catalog(monkeypatch, [{"provider": p, "id": f"{p}/m"} for p in cat_provs])
    _mock_supported(monkeypatch, [*cat_provs, "sidecaronly"])
    _mock_discovery(monkeypatch, [], listing=False)
    await storage.set_server_ai_credential("storedonly", SECRET, "admin")

    reads: list[int] = []
    real_read = ai_client._agent_manifest
    monkeypatch.setattr(
        ai_client, "_agent_manifest", lambda: (reads.append(1), real_read())[1]
    )
    listed = _providers(client)
    assert len(reads) == 1

    card = {name for name, row in listed.items() if row["holds_credential"]}
    options = set(await ai_client.server_provider_options())
    assert card == {"mygateway", "openai", "sidecaronly", "storedonly"}
    assert {n.lower() for n in card} == {n.lower() for n in options}
    assert not listed["catalogonly"]["holds_credential"]
    assert "catalogonly" not in options and LITERAL_KEY not in str(listed)

    (agent_dir / "models.json").unlink()
    with capture_main_logs(caplog, logging.WARNING, logger=ai_client.logger):
        _providers(client)
    assert sum("manifest unreadable" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize(
    "mp_name,cat_provs,want",
    [
        ("EnMaaS", ["enmaas"], ["enmaas/m"]),
        ("Foo", ["Foo", "foo"], ["Foo/m"]),
        ("FOO", ["Foo", "foo"], []),
        ("sidecaronly", None, []),
    ],
)
async def test_card_case_variant_buckets_and_cold_catalog(
    client, monkeypatch, tmp_path, mp_name, cat_provs, want
):
    _point_agent_dir(monkeypatch, tmp_path, {mp_name: {"apiKey": LITERAL_KEY}})
    _mock_supported(monkeypatch, [])
    _mock_discovery(monkeypatch, [], listing=False)
    if cat_provs is None:
        monkeypatch.setattr(
            rootcoz_main, "bounded_model_catalog", AsyncMock(return_value=None)
        )

        async def _unreachable(*_: object) -> list[dict]:
            raise RuntimeError("card bypassed bounded_model_catalog")

        monkeypatch.setattr(ai_client, "_list_models_raw", _unreachable)
        monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
    else:
        _fake_catalog(monkeypatch, [{"provider": p, "id": f"{p}/m"} for p in cat_provs])

    listed = _providers(client)
    assert list(listed) == [mp_name] and listed[mp_name]["holds_credential"]
    assert [m["id"] for m in listed[mp_name]["models"]] == want


# --- Manifest JSONC & ambient env credential parsing ---


@pytest.mark.parametrize("ref", [f"${DEPLOYMENT_ENV}", f"${{{DEPLOYMENT_ENV}}}"])
def test_deployment_credentials_manifest_refs_and_skips(tmp_path, monkeypatch, ref):
    _point_agent_dir(
        monkeypatch,
        tmp_path,
        {
            "mygateway": _dep_provider(ref),
            "unset": _dep_provider("$NOT_EXPORTED_KEY"),
            "empty": _dep_provider("${EMPTY_KEY}"),
            "unflagged": {"apiKey": ref},
            "literal": {"apiKey": LITERAL_KEY, "trustKeyScopedListing": True},
        },
    )
    monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
    monkeypatch.setenv("EMPTY_KEY", "   ")
    monkeypatch.delenv("NOT_EXPORTED_KEY", raising=False)

    assert ai_client.deployment_provider_credentials() == {"mygateway": DEPLOYMENT_KEY}
    assert ai_client.sidecar_declared_provider_ids() == {
        "mygateway",
        "unflagged",
        "literal",
    }
    monkeypatch.delenv("PI_SIDECAR_AGENT_DIR")
    assert ai_client.deployment_provider_credentials() == {}


def test_manifest_jsonc_bom_and_comment_stripping(tmp_path, monkeypatch, caplog):
    strip = ai_client._strip_manifest_comments
    assert (
        strip('{"a": "https://gw/v1//x", "b": 1,}')
        == '{"a": "https://gw/v1//x", "b": 1}'
    )
    assert strip('{\n // c\n "a": 1\n}') == '{\n \n "a": 1\n}'
    assert strip('{"a": [1, 2, ]}') == '{"a": [1, 2 ]}'
    assert strip('{"a": "x\\"//y", "b": 2}') == '{"a": "x\\"//y", "b": 2}'

    _write_manifest(
        monkeypatch,
        tmp_path,
        "\ufeff{\n  // sidecar gateway key\n"
        '  "providers": {\n'
        f'    "literal": {{"apiKey": "{LITERAL_KEY}", // comment\n'
        '                "baseUrl": "https://gw.example/v1",},\n'
        '    "reffed": {"apiKey": "${MYGATEWAY_API_KEY}",'
        ' "trustKeyScopedListing": true,},\n'
        "  },\n}\n",
    )
    monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
    with capture_main_logs(caplog, logging.DEBUG, logger=ai_client.logger):
        declared = ai_client.sidecar_declared_provider_ids()
        assert ai_client.deployment_provider_credentials() == {"reffed": DEPLOYMENT_KEY}
    assert declared == {"literal", "reffed"} and LITERAL_KEY not in str(declared)
    assert any("stripped before parsing" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "mode,creds,warn",
    [
        ("missing_file", None, None),
        ("missing_dir", None, None),
        ("block_comment", None, "manifest unreadable"),
        ("non_string_api_key", {}, "non-string apiKey"),
    ],
)
def test_manifest_invalid_missing_and_non_string_api_key(
    tmp_path, monkeypatch, caplog, mode, creds, warn
):
    monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
    if mode == "missing_file":
        agent_dir = _point_agent_dir(
            monkeypatch, tmp_path, {"mygateway": _dep_provider()}
        )
        (agent_dir / "models.json").unlink()
    elif mode == "missing_dir":
        monkeypatch.setenv("PI_SIDECAR_AGENT_DIR", str(tmp_path / "not-mounted"))
    elif mode == "block_comment":
        _write_manifest(
            monkeypatch, tmp_path, '{"providers": { /* bad */ "x": {"apiKey": "$K"} }}'
        )
    else:
        _point_agent_dir(
            monkeypatch,
            tmp_path,
            {"num": {"apiKey": 123}, "lit": {"apiKey": LITERAL_KEY}},
        )

    with capture_main_logs(caplog, logging.WARNING, logger=ai_client.logger):
        assert ai_client.sidecar_declared_provider_ids() == set()
        assert ai_client.deployment_provider_credentials() == creds
    if warn:
        hits = [r for r in caplog.records if warn in r.getMessage()]
        assert hits and "123" not in hits[0].getMessage()


@pytest.mark.parametrize(
    "provider,env_vars,want",
    [
        ("openai", {"OPENAI_API_KEY": AMBIENT_KEY}, AMBIENT_KEY),
        ("my-gateway", {"MY_GATEWAY_API_KEY": AMBIENT_KEY}, AMBIENT_KEY),
        ("my gateway", {"MY_GATEWAY_API_KEY": AMBIENT_KEY}, AMBIENT_KEY),
        ("my.gateway", {"MY_GATEWAY_API_KEY": AMBIENT_KEY}, AMBIENT_KEY),
        (
            "google",
            {"GEMINI_API_KEY": AMBIENT_KEY, "GOOGLE_API_KEY": FALLBACK_KEY},
            AMBIENT_KEY,
        ),
        ("google", {"GOOGLE_API_KEY": FALLBACK_KEY}, FALLBACK_KEY),
        ("gemini", {"GOOGLE_API_KEY": FALLBACK_KEY}, FALLBACK_KEY),
        (
            "gemini",
            {"GEMINI_API_KEY": AMBIENT_KEY, "GOOGLE_API_KEY": FALLBACK_KEY},
            AMBIENT_KEY,
        ),
        ("my-gateway", {"MY_GATEWAY_API_KEY": "   "}, None),
        ("openai", {}, None),
    ],
)
def test_ambient_env_resolution_and_aliases(monkeypatch, provider, env_vars, want):
    if provider.startswith("my"):
        assert ai_client.ambient_api_key_var(provider) == "MY_GATEWAY_API_KEY"
    _register_providers(monkeypatch, provider)
    for k, v in env_vars.items():
        monkeypatch.setenv(k, v)
    want_map = {provider: want} if want else {}
    assert ai_client.deployment_provider_credentials() == want_map


@pytest.mark.parametrize(
    "case,want",
    [
        ("manifest_declared", {}),
        ("overrides_with_env", {"openai": AMBIENT_KEY}),
        ("overrides_no_env", {}),
        ("corrupt", None),
        ("cold_catalog", None),
    ],
)
def test_ambient_manifest_interactions(tmp_path, monkeypatch, case, want):
    if case == "manifest_declared":
        _register_providers(monkeypatch, "openai", "mygateway")
        monkeypatch.setenv("OPENAI_API_KEY", AMBIENT_KEY)
        monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
        _point_agent_dir(
            monkeypatch,
            tmp_path,
            {
                "openai": {"apiKey": LITERAL_KEY},
                "mygateway": {"apiKey": f"${DEPLOYMENT_ENV}"},
            },
        )
    else:
        _register_providers(monkeypatch, "openai")
        if case != "overrides_no_env":
            monkeypatch.setenv("OPENAI_API_KEY", AMBIENT_KEY)
        if case.startswith("overrides"):
            _point_agent_dir(
                monkeypatch,
                tmp_path,
                {"openai": {"modelOverrides": {"m": {"contextWindow": 1}}}},
            )
        elif case == "corrupt":
            _write_manifest(monkeypatch, tmp_path, "{ half-written")
        elif case == "cold_catalog":
            monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
    assert ai_client.deployment_provider_credentials() == want


async def test_server_provider_key_precedence_and_no_log_leak(
    db, tmp_path, monkeypatch, caplog
):
    """Stored key > ambient/manifest key; manifest key never logged at DEBUG."""
    _register_providers(monkeypatch, "openai")
    monkeypatch.setenv("OPENAI_API_KEY", AMBIENT_KEY)
    assert await ai_client.server_provider_key("openai") == AMBIENT_KEY
    monkeypatch.delenv("OPENAI_API_KEY")
    assert await ai_client.server_provider_key("openai") is None
    await storage.set_server_ai_credential("openai", SECRET, "admin")
    monkeypatch.setenv("OPENAI_API_KEY", AMBIENT_KEY)
    assert await ai_client.server_provider_key("openai") == SECRET

    agent_dir = _point_agent_dir(monkeypatch, tmp_path, {"mygateway": _dep_provider()})
    monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
    with capture_main_logs(
        caplog, logging.DEBUG, logger=("rootcoz.ai_client", "rootcoz.main")
    ):
        assert await ai_client.server_provider_key("mygateway") == DEPLOYMENT_KEY
        (agent_dir / "models.json").write_text("{ half-written")
        assert await ai_client.server_provider_key("mygateway") is None
        ai_client.logger.debug("capture control reached caplog")
    assert "capture control reached caplog" in caplog.text
    assert DEPLOYMENT_KEY not in caplog.text


# --- Deployment capture, TTL, sweeps, capability gate & secret redaction ---


async def test_deployment_key_never_logged_or_returned(
    client, monkeypatch, tmp_path, caplog
):
    """Capture logs and responses name providers, never key material."""
    _setup_gateway(monkeypatch, tmp_path, [{"id": "mygateway/gpt-4o"}])
    with capture_main_logs(
        caplog, logging.DEBUG, logger=("rootcoz.main", "rootcoz.ai_client")
    ):
        listed = client.get("/api/admin/server-providers", headers=_hdrs())
    assert DEPLOYMENT_KEY not in listed.text
    assert DEPLOYMENT_KEY not in caplog.text and "mygateway" in caplog.text


@pytest.mark.parametrize("source", ["manifest", "ambient"])
async def test_deployment_capture_lists_models_and_keeps_selection(
    client, monkeypatch, tmp_path, caplog, source
):
    if source == "manifest":
        prov, env_var, key = "mygateway", DEPLOYMENT_ENV, DEPLOYMENT_KEY
        _point_agent_dir(monkeypatch, tmp_path, {prov: _dep_provider()})
    else:
        prov, env_var, key = "openai", "OPENAI_API_KEY", AMBIENT_KEY
        _register_providers(monkeypatch, prov)
    monkeypatch.setenv(env_var, key)
    _mock_supported(monkeypatch, [prov])
    _fake_catalog(monkeypatch, [{"provider": prov, "id": f"{prov}/m1"}])
    calls = _mock_discovery(
        monkeypatch,
        [
            {"id": f"{prov}/m1"},
            {"id": f"{prov}/m2"},
            {"id": f"{prov}/manifest-only", "source": "manifest"},
        ],
    )
    await storage.set_server_provider_models(prov, [{"id": f"{prov}/m1"}], "admin")

    with capture_main_logs(
        caplog, logging.DEBUG, logger=("rootcoz.main", "rootcoz.ai_client")
    ) as cap:
        entry = _providers(client)[prov]
    assert calls == [(prov, key)]
    assert not entry["has_key"] and entry["key_scoped"] and entry["can_refresh_models"]
    assert entry["key_scoped_source"] == "deployment"
    assert [m["id"] for m in entry["models"]] == [f"{prov}/m1", f"{prov}/m2"]
    assert [m["id"] for m in entry["models"] if m["included"]] == [f"{prov}/m1"]

    refreshed = _refresh(client, prov)
    assert refreshed.json() == {"ok": True, "status": "supported", "model_count": 2}
    assert key not in refreshed.text and key not in cap.text


async def test_deployment_capture_ttl_key_change_refresh_and_startup(
    client, monkeypatch, tmp_path
):
    _, calls = _setup_gateway(monkeypatch, tmp_path, [{"id": "mygateway/gpt-4o"}])
    _providers(client)
    _providers(client)
    assert len(calls) == 1

    rotated = "rotated-deployment-key"  # pragma: allowlist secret
    monkeypatch.setenv(DEPLOYMENT_ENV, rotated)
    _providers(client)
    _providers(client)
    assert len(calls) == 2 and calls[-1] == ("mygateway", rotated)

    monkeypatch.setattr("rootcoz.main._deployment_listing_state", None)
    await _REAL_PRELOAD()
    assert len(calls) == 3

    sidecar = MagicMock(refresh_models=AsyncMock(return_value=[]))
    monkeypatch.setattr("pi_sidecar_client.get_sidecar_client", lambda: sidecar)
    try:
        refreshed = client.post("/api/admin/ai-models/refresh", headers=_hdrs())
    finally:
        ai_client.update_model_catalog(None)
    assert refreshed.status_code == 200
    assert refreshed.json()["deployment_providers"] == {"mygateway": 1}
    assert len(calls) == 4


@pytest.mark.parametrize(
    "mode",
    ["down", "unsupported", "corrupt", "missing", "cold_catalog", "empty_caps"],
)
async def test_deployment_capture_failure_or_unknown_keeps_listing(
    client, monkeypatch, tmp_path, caplog, mode
):
    want = ["mygateway/gpt-4o", "mygateway/llama-4"]
    agent_dir, _ = _setup_gateway(
        monkeypatch,
        tmp_path,
        [{"id": m} for m in want],
        catalog_id="mygateway/catalog-only",
    )
    _providers(client)

    monkeypatch.setattr("rootcoz.main._deployment_listing_state", None)
    if mode == "down":
        _mock_discovery(monkeypatch, httpx.ConnectError("down"))
    elif mode == "unsupported":
        _mock_discovery(monkeypatch, [], listing=False)
    elif mode == "corrupt":
        monkeypatch.delenv(DEPLOYMENT_ENV, raising=False)
        (agent_dir / "models.json").write_text("{ half-written")
    elif mode == "missing":
        (agent_dir / "models.json").unlink()
    elif mode == "cold_catalog":
        monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
        assert await rootcoz_main.capture_deployment_provider_listings(force=True) == {}
    else:
        _mock_supported(monkeypatch, [])
        assert await rootcoz_main.capture_deployment_provider_listings(force=True) == {}

    with capture_main_logs(caplog, logger=("rootcoz.ai_client", "rootcoz.main")) as cap:
        if mode not in ("cold_catalog", "empty_caps"):
            entry = _providers(client)["mygateway"]
            assert entry["key_scoped"] and [m["id"] for m in entry["models"]] == want
    assert [m for _, m in await _key_pairs()] == want
    if mode in ("corrupt", "missing"):
        assert "manifest unreadable" in cap.text


async def test_stale_deployment_sweep_and_stored_key_preservation(
    client, monkeypatch, tmp_path
):
    _setup_gateway(monkeypatch, tmp_path, [{"id": "mygateway/gpt-4o"}], catalog_id=None)
    _fake_catalog(
        monkeypatch,
        [
            {"provider": "mygateway", "id": "mygateway/catalog-only"},
            {"provider": "google", "id": "gemini-2.5-pro"},
        ],
    )
    await storage.set_server_ai_credential("google", SECRET, "admin")
    await storage.set_server_provider_key_models(
        "google", [{"id": "gemini-2.5-pro"}], status="supported"
    )
    _providers(client)

    monkeypatch.delenv(DEPLOYMENT_ENV, raising=False)
    assert await rootcoz_main.capture_deployment_provider_listings() == {}
    assert await _key_pairs() == [("google", "gemini-2.5-pro")]
    providers = _providers(client)
    assert not providers["mygateway"]["key_scoped"]
    assert [m["id"] for m in providers["mygateway"]["models"]] == [
        "mygateway/catalog-only"
    ]
    assert providers["google"]["key_scoped_source"] == "stored"


async def test_sweep_storage_failure_is_nonfatal_and_logs_context(
    client, monkeypatch, tmp_path, caplog
):
    _setup_gateway(monkeypatch, tmp_path, [{"id": "mygateway/gpt-4o"}])
    _providers(client)
    await storage.set_server_provider_key_models(
        "alpha", [{"id": "alpha/model"}], status=None
    )
    real_set = storage.set_server_provider_key_models

    async def _fail(provider, models, **kwargs):
        if provider == "mygateway":
            raise sqlite3.OperationalError("database is locked")
        return await real_set(provider, models, **kwargs)

    monkeypatch.delenv(DEPLOYMENT_ENV, raising=False)
    monkeypatch.setattr(storage, "set_server_provider_key_models", _fail)
    with capture_main_logs(caplog, logger="rootcoz.main") as cap:
        entry = _providers(client)["mygateway"]
    assert entry["key_scoped"]
    assert [m["id"] for m in entry["models"]] == ["mygateway/gpt-4o"]
    assert "provider=mygateway" in cap.text and "database is locked" in cap.text
    assert "Already cleared before the failure: ['alpha']" in cap.text

    monkeypatch.setattr("rootcoz.main._deployment_listing_state", None)
    monkeypatch.setattr(rootcoz_main, "list_models", AsyncMock(return_value=[]))
    await _REAL_PRELOAD()
    assert await _key_pairs() == [("mygateway", "mygateway/gpt-4o")]


@pytest.mark.parametrize("timing", ["before", "mid_page", "mid_direct"])
async def test_stored_key_wins_over_deployment_capture(
    client, monkeypatch, tmp_path, caplog, timing
):
    _setup_gateway(monkeypatch, tmp_path)
    if timing == "before":
        await storage.set_server_ai_credential("mygateway", SECRET, "admin")
        await storage.set_server_provider_key_models(
            "mygateway", [{"id": "mygateway/stored-only"}], status="supported"
        )
        calls = _mock_discovery(monkeypatch, [{"id": "mygateway/deployment-only"}])
        assert _providers(client)["mygateway"]["key_scoped_source"] == "stored"
        assert calls == []
        assert await _key_pairs() == [("mygateway", "mygateway/stored-only")]
        return

    if timing == "mid_direct":
        await storage.set_server_provider_key_models(
            "mygateway", [{"id": "mygateway/gpt-4o"}], status="supported"
        )

    async def _store(provider, key):
        await storage.set_server_ai_credential(provider, SECRET, "admin")

    _mock_discovery(monkeypatch, [{"id": "mygateway/deployment-only"}], on_call=_store)
    with capture_main_logs(caplog, logger="rootcoz.main") as cap:
        if timing == "mid_page":
            listed = client.get("/api/admin/server-providers", headers=_hdrs())
            assert listed.status_code == 200 and DEPLOYMENT_KEY not in listed.text
            assert await _key_pairs() == []
            entry = {p["provider"]: p for p in listed.json()["providers"]}["mygateway"]
            assert entry["has_key"] and not entry["key_scoped"]
        else:
            res = await rootcoz_main._capture_deployment_provider_listing(
                "mygateway", DEPLOYMENT_KEY
            )
            assert res == ([], "superseded")
            assert await _key_pairs() == [("mygateway", "mygateway/gpt-4o")]
    assert "superseded" in cap.text and DEPLOYMENT_KEY not in cap.text


@pytest.mark.parametrize(
    "mode", ["dep_pre", "no_cred", "unreadable", "stored_unreadable"]
)
async def test_can_refresh_models_and_unreadable_manifest(
    client, monkeypatch, tmp_path, mode
):
    _fake_catalog(monkeypatch, [{"provider": "mygateway", "id": "mygateway/gpt-4o"}])
    _mock_supported(monkeypatch, ["mygateway"])
    if mode == "no_cred":
        entry = _providers(client)["mygateway"]
        assert not entry["has_key"] and not entry["can_refresh_models"]
        return

    agent_dir = _point_agent_dir(monkeypatch, tmp_path, {"mygateway": _dep_provider()})
    if mode == "dep_pre":
        monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
        _mock_discovery(monkeypatch, [], listing=False)
        entry = _providers(client)["mygateway"]
        assert not entry["has_key"] and entry["can_refresh_models"]
        return

    await storage.set_server_provider_key_models(
        "mygateway", [{"id": "mygateway/gpt-4o"}], status="supported"
    )
    (agent_dir / "models.json").write_text("{ half-written")
    if mode == "stored_unreadable":
        await storage.set_server_ai_credential("mygateway", SECRET, "admin")
        calls = _mock_discovery(monkeypatch, [{"id": "mygateway/gpt-4o"}])
        assert _refresh(client, "mygateway").status_code == 200
        assert calls == [("mygateway", SECRET)]
    else:
        assert not _providers(client)["mygateway"]["can_refresh_models"]
        res = _refresh(client, "mygateway")
        assert res.status_code == 503
        assert "manifest is unreadable" in res.json()["detail"]
        assert DEPLOYMENT_KEY not in res.text


@pytest.mark.parametrize("source", ["ambient", "manifest", "once_per_pass"])
async def test_capability_gate_skips_unsupported_and_looks_up_once(
    client, monkeypatch, tmp_path, caplog, source
):
    if source == "once_per_pass":
        _point_agent_dir(monkeypatch, tmp_path, {"mygateway": _dep_provider()})
        monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
        _register_providers(monkeypatch, "openai")
        monkeypatch.setenv("OPENAI_API_KEY", AMBIENT_KEY)
        _fake_catalog(
            monkeypatch,
            [
                {"provider": "mygateway", "id": "mygateway/gpt-4o"},
                {"provider": "openai", "id": "gpt-5.6-luna"},
            ],
        )
        lookups = []

        async def _sup():
            lookups.append(True)
            return ["mygateway", "openai"]

        monkeypatch.setattr("rootcoz.main.supported_key_providers", _sup)
        calls = _mock_discovery(monkeypatch, [{"id": "gw-m"}])
        _providers(client)
        assert len(lookups) == 1
        assert sorted(calls) == [
            ("mygateway", DEPLOYMENT_KEY),
            ("openai", AMBIENT_KEY),
        ]
        monkeypatch.setattr("rootcoz.main._deployment_listing_state", None)
        await rootcoz_main.capture_deployment_provider_listings(force=True)
        assert len(lookups) == 2 and len(calls) == 4
        return

    if source == "ambient":
        prov, env_var, key = "openai", "OPENAI_API_KEY", AMBIENT_KEY
        _register_providers(monkeypatch, prov)
    else:
        prov, env_var, key = "mygateway", DEPLOYMENT_ENV, DEPLOYMENT_KEY
        _point_agent_dir(monkeypatch, tmp_path, {prov: _dep_provider()})
    monkeypatch.setenv(env_var, key)
    _fake_catalog(monkeypatch, [{"provider": prov, "id": f"{prov}/m"}])
    _mock_supported(monkeypatch, ["google"])
    _forbid_discovery(monkeypatch)

    with capture_main_logs(caplog, logging.DEBUG, logger="rootcoz.main") as cap:
        entry = _providers(client)[prov]
    assert not entry["key_scoped"] and not entry["can_refresh_models"]
    assert await _key_pairs() == [] and f"provider={prov}" in cap.text
    assert key not in cap.text
    assert await rootcoz_main._capture_deployment_listing_for(prov) == (
        [],
        "unsupported",
    )
    res = _refresh(client, prov)
    assert res.status_code == 400 and "does not support" in res.json()["detail"]
    assert key not in res.text


# --- store-deployment-key & verification model discovery ---


@pytest.mark.parametrize("mode", ["ambient", "model_overrides_only", "mixed_case"])
async def test_store_deployment_key_promotes_credentials(
    client, monkeypatch, tmp_path, caplog, mode
):
    if mode == "mixed_case":
        canon, posted, key, model = (
            "MyGateway",
            "mygateway",
            DEPLOYMENT_KEY,
            "MyGateway/gpt-4o",
        )
        _point_agent_dir(monkeypatch, tmp_path, {canon: _dep_provider()})
        monkeypatch.setenv(DEPLOYMENT_ENV, key)
    else:
        canon, posted, key, model = "openai", "openai", AMBIENT_KEY, "gpt-5.6-luna"
        if mode == "model_overrides_only":
            _point_agent_dir(
                monkeypatch,
                tmp_path,
                {"openai": {"modelOverrides": {"m": {"contextWindow": 1}}}},
            )
        _register_providers(monkeypatch, canon)
        monkeypatch.setenv("OPENAI_API_KEY", key)

    _fake_catalog(monkeypatch, [{"provider": canon, "id": model}])
    _mock_supported(monkeypatch, [canon])
    verified = _mock_verify(monkeypatch, "accepted")
    _mock_discovery(monkeypatch, [{"id": model}, {"id": f"{model}-2"}])
    if mode == "model_overrides_only":
        assert _providers(client)[canon]["has_deployment_credential"]

    with capture_main_logs(caplog, logging.INFO, logger="rootcoz.main") as logs:
        res = _store_dep_key(client, posted, model)
    assert res.status_code == 200
    assert res.json() == {"outcome": "accepted", "ok": True, "model_count": 2}
    assert verified == [(canon, model, key)]
    stored = await storage.list_server_ai_providers()
    assert [r["provider"] for r in stored] == [canon] and stored[0]["generation"] == 1
    assert await storage.get_server_ai_credential(canon) == key
    assert sorted(m for _, m in await _sel_pairs()) == sorted([model, f"{model}-2"])
    for path in tmp_path.glob("server-providers.db*"):
        assert key.encode() not in path.read_bytes()
    assert key not in res.text and key not in logs.text
    assert f"promoted the deployment credential for '{canon}'" in logs.text


@pytest.mark.parametrize(
    "case,status,detail",
    [
        ("no_cred", 404, "no deployment credential to store"),
        ("unreadable", 404, "no deployment credential to store"),
        ("conflict", 409, "already has a stored key; use rotate-key"),
        ("rejected", 200, None),
    ],
)
async def test_store_deployment_key_error_and_rejection_paths(
    client, monkeypatch, tmp_path, case, status, detail
):
    _mock_supported(monkeypatch, ["mygateway"])
    verified = _mock_verify(
        monkeypatch, "rejected" if case == "rejected" else "accepted"
    )
    if case != "no_cred":
        agent_dir = _point_agent_dir(
            monkeypatch, tmp_path, {"mygateway": _dep_provider()}
        )
        monkeypatch.setenv(DEPLOYMENT_ENV, DEPLOYMENT_KEY)
        if case == "unreadable":
            (agent_dir / "models.json").unlink()
        elif case == "conflict":
            await storage.set_server_ai_credential("mygateway", SECRET, "admin")

    res = _store_dep_key(client, "mygateway", "mygateway/gpt-4o")
    assert res.status_code == status and DEPLOYMENT_KEY not in res.text
    if detail:
        assert detail in res.json()["detail"] and verified == []
        if case == "conflict":
            assert await storage.get_server_ai_credential("mygateway") == SECRET
    else:
        body = res.json()
        assert not body["ok"] and body["outcome"] == "rejected"
        assert (
            "model_count" not in body and await storage.list_server_ai_providers() == []
        )


@pytest.mark.parametrize("posted_model", [None, ""])
async def test_verification_model_discovery_and_skip_rules(
    client, monkeypatch, tmp_path, caplog, posted_model
):
    _setup_gateway(monkeypatch, tmp_path, catalog_id=None)
    verified = _mock_verify(monkeypatch, "rejected")
    calls = _mock_discovery(monkeypatch, [{"id": "gw-first"}, {"id": "gw-second"}])

    explicit = _store_dep_key(client, "mygateway", "gw-typed")
    assert explicit.status_code == 200 and not explicit.json()["ok"]
    assert verified == [("mygateway", "gw-typed", DEPLOYMENT_KEY)] and calls == []
    _mock_supported(monkeypatch, ["openai"])
    assert _add_key(client, "mygateway", SECRET, None).status_code == 400
    assert calls == []

    _mock_supported(monkeypatch, ["mygateway"])
    verified = _mock_verify(monkeypatch, "accepted")
    with capture_main_logs(caplog, logging.DEBUG, logger="rootcoz.main") as logs:
        res = _store_dep_key(client, "mygateway", posted_model)
    assert res.status_code == 200 and res.json()["model_count"] == 2
    assert "gw-first" in logs.text and DEPLOYMENT_KEY not in logs.text
    assert DEPLOYMENT_KEY not in res.text

    await storage.delete_server_ai_provider("mygateway")
    added = _add_key(client, "mygateway", SECRET, None)
    rot_key = "rotated-key-456"  # pragma: allowlist secret  # gitleaks:allow
    rotated = _rotate_key(client, "mygateway", rot_key, None)
    assert added.status_code == 200 and rotated.status_code == 200
    assert await storage.get_server_ai_credential("mygateway") == rot_key
    assert verified == [
        ("mygateway", "gw-first", DEPLOYMENT_KEY),
        ("mygateway", "gw-first", SECRET),
        ("mygateway", "gw-first", rot_key),
    ]
    assert SECRET not in added.text and rot_key not in rotated.text


@pytest.mark.parametrize(
    "result,listing,want_in,want_not_in",
    [
        ([], True, "enter a model id to verify against", None),
        ([], False, "enter a model id to verify against", None),
        (
            RuntimeError("model rejected by provider"),
            True,
            "enter a model id to verify against",
            "check the key",
        ),
        (
            RuntimeError("Sidecar API key model discovery failed (HTTP 401)"),
            True,
            "rejected by the provider (HTTP 401)",
            "enter a model id",
        ),
    ],
)
async def test_verification_model_discovery_errors(
    client, monkeypatch, tmp_path, result, listing, want_in, want_not_in
):
    _setup_gateway(monkeypatch, tmp_path, catalog_id=None)
    verified = _mock_verify(monkeypatch, "accepted")
    _mock_discovery(monkeypatch, result, listing=listing)

    res = _store_dep_key(client, "mygateway", None)
    assert res.status_code == 400 and DEPLOYMENT_KEY not in res.text
    detail = res.json()["detail"]
    assert want_in in detail and (not want_not_in or want_not_in not in detail)
    assert verified == [] and await storage.list_server_ai_providers() == []


@pytest.mark.parametrize("case", ["fallback", "broken_caps", "all_fail"])
async def test_verification_model_fallback_and_bounded_attempts(
    client, monkeypatch, tmp_path, case
):
    if case == "fallback":
        entries = [{"id": "gw-bad"}, {"id": "gw-good"}]
        outcomes, want_try, want_ok, want_out = (
            {"gw-good": "accepted"},
            ["gw-bad", "gw-good"],
            True,
            "accepted",
        )
    elif case == "broken_caps":
        entries = [
            {"id": "gw-bad", "capabilities": {"inputTokenLimit": 10}},
            {"id": "gw-good"},
        ]
        outcomes, want_try, want_ok, want_out = (
            {"gw-good": "accepted"},
            ["gw-good"],
            True,
            "accepted",
        )
    else:
        entries = [{"id": f"gw-{i}"} for i in range(6)]
        outcomes, want_try, want_ok, want_out = (
            {"gw-0": "rejected"},
            [f"gw-{i}" for i in range(5)],
            False,
            "inconclusive",
        )
    _setup_gateway(monkeypatch, tmp_path, entries, catalog_id=None)
    attempts = []

    async def fake(provider, model, key):
        attempts.append(model)
        return outcomes.get(model, "inconclusive")

    monkeypatch.setattr(ai_client, "verify_ai_key", fake)
    res = _store_dep_key(client, "mygateway", None)
    assert res.status_code == 200 and attempts == want_try
    assert res.json()["ok"] is want_ok and res.json()["outcome"] == want_out
    if want_ok:
        assert await storage.get_server_ai_credential("mygateway") == DEPLOYMENT_KEY
    else:
        assert await storage.list_server_ai_providers() == []
