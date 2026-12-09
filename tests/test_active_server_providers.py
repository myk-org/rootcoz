"""Admin-controlled active server providers — rootcoz issue #338 feature 5.

``ACTIVE_SERVER_PROVIDERS`` selects which server-side providers keep their
server credential source in user-facing model listings; empty = all (the
pre-existing behavior). Enforcement rechecks on every server-credential use,
so a direct API call cannot bypass the catalog filtering.
"""

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from rootcoz import ai_client, config, main, storage
from rootcoz.ai_client import AIResult
from rootcoz.ai_client import (
    call_ai as call_ai_under_test,  # real fn: conftest denies the module attr
)


def _set_active(monkeypatch, value: str) -> None:
    """Point ai_client's settings reads at a stub with the setting set."""

    class _Settings:
        active_server_providers = value
        enable_free_models = False

    monkeypatch.setattr(config, "get_settings", lambda: _Settings())


def _catalog(monkeypatch, *providers: str) -> None:
    entries = [
        {"provider": provider, "id": f"{provider}-model", "name": provider}
        for provider in providers
    ]
    # Keep the module's sync catalog snapshot in sync with the mocked async
    # catalog: membership resolution reads the snapshot, not the mock.
    ai_client.update_model_catalog(entries)
    monkeypatch.setattr(
        ai_client,
        "_get_model_catalog",
        AsyncMock(return_value=entries),
    )


@pytest.mark.asyncio
async def test_empty_setting_keeps_all_server_sources(monkeypatch):
    """Empty ACTIVE_SERVER_PROVIDERS = no filtering (backward compatible)."""
    _catalog(monkeypatch, "openai", "anthropic")
    _set_active(monkeypatch, "")
    scoped = await ai_client.scoped_models()
    assert scoped["openai"][0]["credential_sources"] == ["server"]
    assert scoped["anthropic"][0]["credential_sources"] == ["server"]


@pytest.mark.asyncio
async def test_inactive_provider_loses_server_source(monkeypatch):
    """Inactive provider: server source removed, user source kept, else dropped."""
    _catalog(monkeypatch, "openai", "anthropic")
    monkeypatch.setattr(
        storage, "get_user_ai_credentials", AsyncMock(return_value={"openai": "secret"})
    )
    monkeypatch.setattr(
        ai_client, "supported_key_providers", AsyncMock(return_value=["openai"])
    )
    monkeypatch.setattr(
        ai_client,
        "models_for_api_key",
        AsyncMock(
            return_value={
                "modelListingSupported": True,
                "models": [{"provider": "openai", "id": "openai-model"}],
            }
        ),
    )
    # Only anthropic is active; openai is deactivated server-side.
    _set_active(monkeypatch, "anthropic")
    token = ai_client.ai_username.set("alice")
    try:
        scoped = await ai_client.scoped_models()
        # openai keeps its models for the user's own key, server source gone.
        assert [e["credential_sources"] for e in scoped["openai"]] == [["user"]]
        # anthropic (active) is untouched.
        assert scoped["anthropic"][0]["credential_sources"] == ["server"]
        # A deactivated provider without a user key disappears entirely.
        _catalog(monkeypatch, "openai", "anthropic", "cursor")
        scoped = await ai_client.scoped_models()
        assert "cursor" not in scoped
    finally:
        ai_client.ai_username.reset(token)


@pytest.mark.asyncio
async def test_deactivated_provider_mid_chat_gets_deactivation_message(
    tmp_path, monkeypatch
):
    """Post-reply recheck surfaces the deactivation message, not the grant one."""
    from rootcoz import ai_catalog

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "sessions.db")
    await storage.init_db()
    monkeypatch.setattr(
        ai_catalog,
        "resolve_ai_selection",
        AsyncMock(
            return_value=ai_catalog.ResolvedAiSelection(
                "cursor", "cursor-model", "server"
            )
        ),
    )
    monkeypatch.setattr(
        ai_client,
        "_call_with_safe_error",
        AsyncMock(return_value=AIResult(success=True, text="ok")),
    )
    # First check (before the call) passes; the post-reply recheck sees the
    # admin deactivate the provider mid-chat.
    monkeypatch.setattr(
        ai_catalog,
        "check_server_provider_grant",
        AsyncMock(
            side_effect=[
                None,
                ai_client.InactiveServerProviderError(
                    "Server credentials for provider 'cursor' are deactivated "
                    "by the administrator (active_server_providers)"
                ),
            ]
        ),
    )
    await storage.save_ai_session_source(
        "s1",
        "alice",
        "cursor",
        "server",
        thinking_level="off",
        backup_models_locked=True,
    )
    monkeypatch.setattr(
        storage,
        "get_ai_session_source_with_generation",
        AsyncMock(return_value=("server", None)),
    )
    result = await call_ai_under_test(
        "prompt",
        session_id="s1",
        ai_provider="cursor",
        ai_model="cursor-model",
        pinned_credential_source="server",
    )
    assert result.success is False
    assert "deactivated" in result.text
    assert "administrator grant" not in result.text


@pytest.mark.asyncio
async def test_inactive_provider_still_usable_with_own_key(monkeypatch):
    """Deactivation withdraws the server source only — never the user's own key."""
    _catalog(monkeypatch, "openai", "anthropic")
    monkeypatch.setattr(
        storage, "get_user_ai_credentials", AsyncMock(return_value={"openai": "secret"})
    )
    monkeypatch.setattr(
        ai_client, "supported_key_providers", AsyncMock(return_value=["openai"])
    )
    monkeypatch.setattr(
        ai_client,
        "models_for_api_key",
        AsyncMock(
            return_value={
                "modelListingSupported": True,
                "models": [{"provider": "openai", "id": "openai-model"}],
            }
        ),
    )
    from rootcoz import ai_catalog

    _set_active(monkeypatch, "anthropic")
    token = ai_client.ai_username.set("alice")
    try:
        selection = await ai_catalog.resolve_ai_selection("openai", "openai-model")
        assert selection == ai_catalog.ResolvedAiSelection(
            "openai", "openai-model", "user"
        )
    finally:
        ai_client.ai_username.reset(token)
    # Direct server-catalog path (no user scope) is rejected.
    with pytest.raises(ai_client.InactiveServerProviderError, match="deactivated"):
        await ai_client.resolve_catalog_pair("openai", "openai-model")


@pytest.mark.asyncio
async def test_validate_catalog_pair_maps_inactive_provider_to_400(monkeypatch):
    """_validate_catalog_pair rejects an inactive provider pair with a 400."""
    _catalog(monkeypatch, "cursor", "gemini")
    _set_active(monkeypatch, "gemini")
    with pytest.raises(HTTPException) as exc:
        await main._validate_catalog_pair("cursor", "cursor-model")
    assert exc.value.status_code == 400
    assert "deactivated" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_free_pair_on_inactive_provider_not_usable(tmp_path, monkeypatch):
    """A free_ai_models pair on a deactivated provider cannot use server credentials."""
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "active-providers.db")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "active-providers.db"))
    await storage.init_db()
    await storage.create_user("freeuser")
    await storage.set_free_ai_models([("cursor", "cursor-model")], "admin")
    # Full server grant + free grant: the deactivation still wins.
    await storage.set_user_can_use_server_providers("freeuser", True)
    _set_active(monkeypatch, "gemini")
    token = ai_client.ai_username.set("freeuser")
    try:
        with pytest.raises(ai_client.InactiveServerProviderError, match="deactivated"):
            await ai_client.require_server_provider_grant("cursor", "cursor-model")
        # Active providers keep the grant path working.
        await ai_client.require_server_provider_grant("gemini", "any-model")
    finally:
        ai_client.ai_username.reset(token)


@pytest.mark.asyncio
async def test_saved_public_name_keeps_internal_catalog_models(monkeypatch):
    """Saved public names ('claude'/'gemini') keep native catalog server sources."""
    _catalog(monkeypatch, "google-vertex-claude", "google", "openai")
    _set_active(monkeypatch, "claude,gemini")
    scoped = await ai_client.scoped_models()
    assert scoped["google-vertex-claude"][0]["credential_sources"] == ["server"]
    assert scoped["google"][0]["credential_sources"] == ["server"]
    # Providers not in the saved list still lose their server source.
    assert "openai" not in scoped


@pytest.mark.asyncio
async def test_saved_catalog_id_matches_internal_provider(monkeypatch):
    """Reverse direction: a saved catalog ID still matches its models."""
    _catalog(monkeypatch, "google-vertex-claude", "openai")
    _set_active(monkeypatch, "google-vertex-claude")
    scoped = await ai_client.scoped_models()
    assert scoped["google-vertex-claude"][0]["credential_sources"] == ["server"]
    assert "openai" not in scoped


@pytest.mark.asyncio
async def test_grant_enforcement_accepts_public_name_for_internal_provider(monkeypatch):
    """is_server_provider_active matches public names to internal catalog IDs."""
    _catalog(monkeypatch, "google-vertex-claude", "openai")
    _set_active(monkeypatch, "claude")
    # Saved public name matches the internal catalog provider.
    assert ai_client.is_server_provider_active("claude")
    assert ai_client.is_server_provider_active("google-vertex-claude")
    # Non-listed providers stay deactivated.
    assert not ai_client.is_server_provider_active("openai")
    # Reverse direction: the setting may hold the internal ID instead.
    _set_active(monkeypatch, "google-vertex-claude")
    assert ai_client.is_server_provider_active("claude")
    assert ai_client.is_server_provider_active("google-vertex-claude")


@pytest.mark.asyncio
async def test_case_insensitive_match_for_custom_providers(monkeypatch):
    """Saved 'mygateway' keeps models of a catalog provider 'MyGateway'.

    Custom catalog providers pass through public_provider_name unchanged
    (preserving case), so the saved restriction may differ in case only.
    The membership test folds case; the display spelling (picker output)
    keeps the catalog's canonical 'MyGateway'.
    """
    _catalog(monkeypatch, "MyGateway", "openai")
    _set_active(monkeypatch, "mygateway")
    # Saved lowercase restriction matches the catalog's mixed-case provider.
    assert ai_client.is_server_provider_active("MyGateway")
    assert ai_client.is_server_provider_active("mygateway")
    # Scoped models keep the mixed-case provider's server source.
    scoped = await ai_client.scoped_models()
    assert scoped["MyGateway"][0]["credential_sources"] == ["server"]
    # Non-listed providers are still excluded.
    assert "openai" not in scoped
    # Reverse direction: catalog saves lowercase, admin saved mixed case.
    _catalog(monkeypatch, "mygateway", "openai")
    _set_active(monkeypatch, "MyGateway")
    scoped = await ai_client.scoped_models()
    assert scoped["mygateway"][0]["credential_sources"] == ["server"]
    assert "openai" not in scoped


@pytest.mark.asyncio
async def test_case_distinct_catalog_providers_not_collapsed(monkeypatch):
    """Selecting only 'foo' must not activate a distinct catalog provider 'Foo'.

    When the catalog registers case-DISTINCT providers (``Foo`` and ``foo``
    as separate providers), blanket lowercasing would collapse them into one
    allowlist entry and silently grant the unselected one server-credential
    access. Resolution must stay exact for such providers.
    """
    _catalog(monkeypatch, "Foo", "foo")
    _set_active(monkeypatch, "foo")
    assert not ai_client.is_server_provider_active("Foo")
    assert ai_client.is_server_provider_active("foo")
    scoped = await ai_client.scoped_models()
    assert "Foo" not in scoped
    assert scoped["foo"][0]["credential_sources"] == ["server"]


@pytest.mark.asyncio
async def test_case_distinct_providers_both_selected_stay_active(monkeypatch):
    """Selecting both case-distinct providers keeps both active."""
    _catalog(monkeypatch, "Foo", "foo")
    _set_active(monkeypatch, "foo,Foo")
    assert ai_client.is_server_provider_active("Foo")
    assert ai_client.is_server_provider_active("foo")
    scoped = await ai_client.scoped_models()
    assert scoped["Foo"][0]["credential_sources"] == ["server"]
    assert scoped["foo"][0]["credential_sources"] == ["server"]


@pytest.mark.asyncio
async def test_unique_case_variant_still_matches_case_insensitively(monkeypatch):
    """R5 regression: 'mygateway' keeps a sole 'MyGateway' catalog provider active.

    A single case-variant in the catalog resolves uniquely, so the saved
    spelling's case still does not matter — the round-6 exactness fix must
    not reintroduce the round-5 bug.
    """
    _catalog(monkeypatch, "MyGateway")
    _set_active(monkeypatch, "mygateway")
    assert ai_client.is_server_provider_active("MyGateway")
    assert ai_client.is_server_provider_active("mygateway")
    scoped = await ai_client.scoped_models()
    assert scoped["MyGateway"][0]["credential_sources"] == ["server"]


@pytest.mark.asyncio
async def test_unknown_saved_entry_restricts_nothing_new(monkeypatch):
    """A saved entry with no catalog match keeps the pre-existing behavior.

    An unknown entry stays unresolved and only ever matches itself; it must
    not restrict (or activate) catalog providers it does not name.
    """
    _catalog(monkeypatch, "openai")
    _set_active(monkeypatch, "nonexistent")
    assert ai_client.is_server_provider_active("nonexistent")
    assert not ai_client.is_server_provider_active("openai")
    scoped = await ai_client.scoped_models()
    assert "openai" not in scoped


@pytest.mark.asyncio
async def test_case_insensitive_grant_for_custom_provider(monkeypatch):
    """require_server_provider_grant accepts a case-variant custom provider."""
    _catalog(monkeypatch, "MyGateway", "openai")
    _set_active(monkeypatch, "mygateway")
    # Active case-variant provider passes the deactivation check; the
    # failure below must come from the grant layer, not deactivation.
    with pytest.raises(ValueError, match="administrator grant"):
        await ai_client.require_server_provider_grant("MyGateway", "m")
    # A non-listed provider is still rejected as deactivated.
    with pytest.raises(ai_client.InactiveServerProviderError, match="deactivated"):
        await ai_client.require_server_provider_grant("openai", "m")


@pytest.fixture(autouse=True)
def _no_host_agent_manifest(monkeypatch):
    """No host agent-dir manifest declares a credential behind a test's back."""
    monkeypatch.setattr(ai_client, "_agent_manifest", dict)


def _stored_keys(monkeypatch, *rows: dict) -> None:
    """Stored server provider rows as storage.list_server_ai_providers returns."""
    monkeypatch.setattr(
        storage, "list_server_ai_providers", AsyncMock(return_value=list(rows))
    )


def _deployment_keys(monkeypatch, credentials: dict[str, str] | None) -> None:
    """Deployment-env credentials as the resolver answers them (None = unknown).

    The picker passes the manifest it already read, so the fake takes it.
    """
    monkeypatch.setattr(
        ai_client, "deployment_provider_credentials", lambda *_: credentials
    )


@pytest.mark.asyncio
async def test_picker_options_include_db_only_keys_with_empty_catalog(monkeypatch):
    """#586: a DB-stored key is an option even when the sidecar catalog is empty."""
    _catalog(monkeypatch)
    _stored_keys(monkeypatch, {"provider": "EnMaaS"}, {"provider": "openai"})
    _deployment_keys(monkeypatch, {})
    assert await ai_client.server_provider_options() == ["EnMaaS", "openai"]


@pytest.mark.asyncio
async def test_picker_options_include_deployment_credential(monkeypatch):
    """#586: a deployment/env-credential provider is an option with no stored key."""
    _catalog(monkeypatch)
    _stored_keys(monkeypatch)
    _deployment_keys(monkeypatch, {"openai": "sk-deployment"})
    assert await ai_client.server_provider_options() == ["openai"]


@pytest.mark.asyncio
async def test_picker_options_exclude_catalog_only_providers(monkeypatch):
    """#586: a catalog-only provider holds no server credential — no option."""
    _catalog(monkeypatch, "cli-claude", "openai", "EnMaaS")
    _stored_keys(monkeypatch, {"provider": "EnMaaS"})
    _deployment_keys(monkeypatch, {})
    assert await ai_client.server_provider_options() == ["EnMaaS"]


@pytest.mark.asyncio
async def test_picker_options_include_stored_but_unverified_key(monkeypatch):
    """#586: a key being repaired stays restrictable, so it stays an option."""
    _catalog(monkeypatch)
    _stored_keys(monkeypatch, {"provider": "EnMaaS", "verified_at": None})
    _deployment_keys(monkeypatch, {})
    assert await ai_client.server_provider_options() == ["EnMaaS"]


@pytest.mark.asyncio
async def test_picker_options_are_public_names_only(monkeypatch):
    """#586: options are de-duplicated public names — row metadata is not echoed."""
    _catalog(monkeypatch)
    _stored_keys(
        monkeypatch,
        {
            "provider": "google-vertex-claude",
            "verified_at": "2026-01-01",
            "extra": "ignored",
        },
        {"provider": "claude"},
    )
    _deployment_keys(monkeypatch, {"google": "deployment-value"})
    options = await ai_client.server_provider_options()
    assert options == ["claude", "gemini"]
    assert json.dumps(options) == '["claude", "gemini"]'


@pytest.mark.asyncio
async def test_picker_options_include_sidecar_declared_key(monkeypatch):
    """#586: a key the sidecar's own models.json declares is a server credential.

    Neither stored nor deployment-resolved (the deployment map deliberately
    skips a declared key), yet the provider does serve on a server
    credential — dropping it would let a saved restriction block it silently.
    A key-less entry (``modelOverrides`` only) authenticates nothing (#389).
    An unset ``$VAR`` reference cannot authenticate either (#586).
    """
    _catalog(monkeypatch)
    _stored_keys(monkeypatch)
    _deployment_keys(monkeypatch, {})
    monkeypatch.setattr(
        ai_client,
        "_agent_manifest",
        lambda: {
            "sidecaronly": {"apiKey": "sidecar-key"},  # pragma: allowlist secret
            "keyless": {"modelOverrides": {"m": {"contextWindow": 1000}}},
            # An unset reference authenticates nothing: no option (#586).
            "unresolved": {"apiKey": "$NOT_EXPORTED_KEY"},
        },
    )
    monkeypatch.delenv("NOT_EXPORTED_KEY", raising=False)
    options = await ai_client.server_provider_options()
    assert options == ["sidecaronly"]
    # Names only: the declared key never reaches the payload.
    assert "sidecar-key" not in json.dumps(options)


@pytest.mark.asyncio
async def test_picker_options_fold_case_variants_to_one_option(monkeypatch):
    """#586: one provider, one checkbox — stored casing vs deployment casing."""
    _catalog(monkeypatch, "openai")
    _stored_keys(monkeypatch, {"provider": "OpenAI"})
    _deployment_keys(monkeypatch, {"openai": "sk-deployment"})
    assert await ai_client.server_provider_options() == ["openai"]


@pytest.mark.asyncio
async def test_picker_options_resolve_ambient_credentials_on_a_cold_catalog(
    monkeypatch,
):
    """#586: a cold catalog must not hide an ambient provider from the picker.

    The ambient half of the deployment resolve reads the catalog snapshot, so
    ``get_admin_settings`` on a freshly started server used to offer an option
    list silently missing every ambient provider. One discovery pass answers
    it, and a warm snapshot answers the very same set without fetching again.
    Counted at the raw sidecar call: a warm load may still re-enter the catalog
    lookup (that is what lets a caller override the catalog), but it must not
    pay for another sidecar pass.
    """
    entries = [{"provider": "openai", "id": "openai-model", "name": "openai"}]
    passes: list[int] = []

    async def _discover(_path: str) -> list[dict]:
        passes.append(1)
        return entries

    monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
    monkeypatch.setattr(ai_client, "_cold_catalog_attempt", None)
    monkeypatch.setattr(ai_client, "_cold_catalog_retry_at", 0.0)
    monkeypatch.setattr(ai_client, "_list_models_raw", _discover)
    _stored_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient-cold-cache")

    cold = await ai_client.server_provider_options()
    assert cold == ["openai"]
    assert len(passes) == 1
    assert await ai_client.server_provider_options() == cold
    assert len(passes) == 1


@pytest.mark.asyncio
async def test_concurrent_cold_catalog_loads_share_one_bounded_attempt(monkeypatch):
    """#586 r6: a load arriving mid-discovery pays only the remainder.

    A timed-out discovery released the catalog lock, so with no in-flight
    marker a second settings load starting inside the first one's wait ran its
    own full bound. Both await the same attempt now: one attempt, one bound.
    """
    attempts: list[int] = []

    async def _hang(*_: object) -> list[dict]:
        attempts.append(1)
        await asyncio.sleep(1)
        return []

    monkeypatch.setattr(ai_client, "_COLD_CATALOG_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(ai_client, "_cold_catalog_retry_at", 0.0)
    monkeypatch.setattr(ai_client, "_cold_catalog_attempt", None)
    monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
    monkeypatch.setattr(ai_client, "_list_models_raw", _hang)
    monkeypatch.setattr(ai_client, "_agent_manifest", dict)
    _stored_keys(monkeypatch, {"provider": "EnMaaS"})

    started = time.monotonic()
    first = asyncio.create_task(ai_client.server_provider_options())
    await asyncio.sleep(0.3)
    # Arrives while the first wait is still running.
    second = await ai_client.server_provider_options()
    results = [await first, second]
    elapsed = time.monotonic() - started

    assert results == [["EnMaaS"], ["EnMaaS"]]
    assert len(attempts) == 1
    # One bound (0.4), not the 0.7 two separate waits would take.
    assert elapsed < 0.65


@pytest.mark.asyncio
async def test_bounded_model_catalog_answers_without_a_hanging_sidecar(monkeypatch):
    """#586 r6: the one shared accessor never waits on the sidecar's own timeout.

    Measured on the accessor, not through an endpoint: the app's startup
    preload can fill the cache mid-test, which made an endpoint-level clock
    assertion pass either way.
    """

    async def _hang(*_: object) -> list[dict]:
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(ai_client, "_COLD_CATALOG_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(ai_client, "_cold_catalog_retry_at", 0.0)
    monkeypatch.setattr(ai_client, "_cold_catalog_attempt", None)
    monkeypatch.setattr(ai_client, "_model_catalog_cache", None)
    monkeypatch.setattr(ai_client, "_list_models_raw", _hang)

    started = time.monotonic()
    assert await ai_client.bounded_model_catalog() is None
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    # The cooldown the timeout armed suppresses the next attempt.
    assert await ai_client.bounded_model_catalog() is None
    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_picker_options_keep_the_manifest_declared_casing(monkeypatch):
    """#586: a declared ``MyProvider`` is offered as declared, not lowercased.

    The runtime resolves a provider by its exact ID, so the manifest's casing
    is the label — and a case-variant from another source dedupes into it.
    """
    declared_key = "declared-literal-key"  # pragma: allowlist secret
    _catalog(monkeypatch)
    _deployment_keys(monkeypatch, {})
    _stored_keys(monkeypatch)
    monkeypatch.setattr(
        ai_client, "_agent_manifest", lambda: {"MyProvider": {"apiKey": declared_key}}
    )
    assert await ai_client.server_provider_options() == ["MyProvider"]

    # The same provider from storage, different casing: one entry, no dup.
    _stored_keys(monkeypatch, {"provider": "myprovider"})
    assert await ai_client.server_provider_options() == ["MyProvider"]
