"""Dedicated tests for the single-source Server Settings registry (#663)."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from annotated_types import Ge, Gt, Le, Lt
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from pydantic.fields import FieldInfo

from rootcoz import main, settings_registry, storage
from rootcoz import transcripts as sidecar_transcripts
from rootcoz.auth.sso import PROVIDER_CLASSES
from rootcoz.auth.sso.base import SSOProvider
from rootcoz.auth.sso.oidc import OIDCProvider
from rootcoz.config import (
    Settings,
    clear_db_settings_cache,
    clear_settings_cache,
    get_settings,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
async def registry_db(tmp_path, monkeypatch):
    """Isolated SQLite DB + sidecar env bridge for direct registry lifecycle tests."""
    db_path = tmp_path / "settings_registry.db"
    bridge_path = tmp_path / "sidecar.env"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setattr(sidecar_transcripts, "ENV_BRIDGE_PATH", bridge_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("SECURE_COOKIES", "false")
    clear_db_settings_cache()
    clear_settings_cache()
    await storage.init_db()
    yield bridge_path
    clear_db_settings_cache()
    clear_settings_cache()


def _recording_hooks(
    *,
    sync_return: bool = True,
    exporters: list[str] | None = None,
    providers: dict[str, str] | None = None,
    authenticated: frozenset[str] | None = None,
) -> tuple[settings_registry.SettingsRuntimeHooks, dict[str, list]]:
    calls: dict[str, list] = {
        "apply_log_file": [],
        "sync_transcript_recording": [],
        "broadcast_change": [],
    }

    async def _sync(enabled: bool | None) -> bool:
        calls["sync_transcript_recording"].append(enabled)
        return sync_return

    async def _spellings() -> dict[str, str]:
        return dict(providers or {})

    async def _auth(ids: list[str]) -> frozenset[str] | None:
        return authenticated

    hooks = settings_registry.SettingsRuntimeHooks(
        apply_log_file=lambda: calls["apply_log_file"].append(True),
        sync_transcript_recording=_sync,
        broadcast_change=lambda: calls["broadcast_change"].append(True),
        exporter_names=lambda: list(exporters or ["reportportal", "datadog"]),
        live_provider_spellings=_spellings,
        deployment_authenticated_providers=_auth,
    )
    return hooks, calls


# ---------------------------------------------------------------------------
# Registry structural & single-source invariants
# ---------------------------------------------------------------------------


def test_every_settings_field_is_registered_exactly_once() -> None:
    keys = [spec.key for spec in settings_registry.SETTINGS_SPECS]
    assert len(keys) == len(set(keys)), "Duplicate SettingSpec key detected"
    assert set(keys) == set(Settings.model_fields)


def test_category_order_is_contiguous_and_emitted_in_metadata() -> None:
    meta = settings_registry.get_settings_metadata()
    by_key = {item["key"]: item for item in meta}
    assert set(by_key) == set(Settings.model_fields)

    expected_order = {
        cat: idx for idx, cat in enumerate(settings_registry.CATEGORY_ORDER)
    }
    for spec in settings_registry.SETTINGS_SPECS:
        item = by_key[spec.key]
        assert item["category"] == spec.category
        assert item["category_order"] == expected_order[spec.category]


def test_ui_metadata_fields_emitted_only_where_declared() -> None:
    by_key = {item["key"]: item for item in settings_registry.get_settings_metadata()}

    # Transcript group drives the live usage card in ServerSettingsPage.tsx
    transcript_keys = {
        "pi_sidecar_transcripts_dir",
        "pi_sidecar_transcripts_max_age_days",
        "pi_sidecar_transcripts_max_size_mb",
    }
    for key, item in by_key.items():
        if key in transcript_keys:
            assert item["group"] == "transcripts"
        else:
            assert "group" not in item

    assert (
        by_key["login_lockout_threshold"]["hint"]
        == "Failed logins before the account locks. 0 disables lockout."
    )
    assert "hint" not in by_key["ai_model"]

    assert by_key["max_wait_minutes"]["value_traps"] == {
        "0": "0 means wait forever — the build is polled until it finishes."
    }
    assert "value_traps" not in by_key["jenkins_timeout"]

    assert "greenwave_waivable_classifications" not in by_key
    greenwave_tooltip_only_keys = (
        "greenwave_policy_url",
        "greenwave_product",
        "greenwave_subject_type",
        "greenwave_tag_pattern",
        "greenwave_default_subject_identifier",
        "greenwave_default_testcase",
        "greenwave_default_product_version",
        "greenwave_default_waiver_comment",
    )
    for key in greenwave_tooltip_only_keys:
        assert by_key[key]["section"] == "greenwave"
        assert by_key[key]["sensitive"] is False
        assert by_key[key]["restart_required"] is False
        assert by_key[key].get("hint") is None

    assert "policy" in by_key["greenwave_policy_url"]["description"].lower()

    product_description = by_key["greenwave_product"]["description"].lower()
    assert "product" in product_description
    assert "default import" in product_description

    tag_pattern_description = by_key["greenwave_tag_pattern"]["description"]
    assert "{tag}" in tag_pattern_description
    assert "{ver}" in tag_pattern_description
    assert "built-in build-tag" in tag_pattern_description

    subject_type_description = by_key["greenwave_subject_type"]["description"]
    assert "/api/v1.0/policies" in subject_type_description
    assert "/api/v1.0/permissions" in subject_type_description

    for key in (
        "greenwave_default_subject_identifier",
        "greenwave_default_testcase",
        "greenwave_default_product_version",
        "greenwave_default_waiver_comment",
    ):
        description = by_key[key]["description"]
        for var in (
            "{job_name}",
            "{build_number}",
            "{team}",
            "{tier}",
            "{version}",
            "{tag}",
            "{ver}",
        ):
            assert var in description
        assert "built-in build-tag extraction" in description
        if key == "greenwave_default_waiver_comment":
            assert (
                "new line below the 3-line base RootCoz WaiverDB comment" in description
            )
            assert "multi-line" in description
            assert "\\n preserved" in description
        else:
            assert "fail closed" in description
            assert "only when unset" in description.lower()
            assert "/api/v1.0/policies" in description
            assert "/api/v1.0/permissions" in description


# ---------------------------------------------------------------------------
# Single-source SSO provider derivation (no hardcoded tuples)
# ---------------------------------------------------------------------------


def test_sso_url_rules_derived_from_provider_classes() -> None:
    rules = settings_registry.sso_url_field_rules(PROVIDER_CLASSES)
    assert rules == {
        "sso_openshift_issuer": ("issuer", False),
        "sso_openshift_api_url": ("cluster API URL", False),
        "sso_redhat_issuer": ("issuer", True),
    }


def test_validate_and_strip_sso_fields_handles_synthetic_fifth_provider() -> None:
    """A new provider needs zero edits to config.py or settings_registry.py."""

    class FakeOIDCProvider(OIDCProvider):
        name = "fake_oidc"
        display_name = "Fake OIDC"
        issuer_setting = "sso_fake_issuer"
        client_id_setting = "sso_fake_client_id"
        client_secret_setting = "sso_fake_client_secret"  # pragma: allowlist secret

    class FakeClusterProvider(SSOProvider):
        name = "fake_cluster"
        display_name = "Fake Cluster"
        issuer_setting = "sso_cluster_issuer"
        api_url_setting = "sso_cluster_api_url"
        client_id_setting = "sso_cluster_client_id"
        client_secret_setting = "sso_cluster_client_secret"  # pragma: allowlist secret

        @classmethod
        def from_settings(cls, settings: Settings):
            return None

        async def authorization_url(self, **kwargs):
            return ""

        async def exchange(self, **kwargs):
            raise NotImplementedError

    providers = (FakeOIDCProvider, FakeClusterProvider)
    specs = settings_registry._build_sso_provider_specs(providers)
    by_key = {spec.key: spec for spec in specs}
    assert by_key["sso_fake_client_secret"].sensitive is True
    assert by_key["sso_fake_issuer"].pre_validate_model is True
    assert by_key["sso_cluster_api_url"].pre_validate_model is True
    assert by_key["sso_cluster_client_id"].section == "fake_cluster"
    assert by_key["sso_cluster_client_id"].section_collapsible is True

    # Whitespace stripping + trailing slash normalization + realm path allowed on OIDC
    candidate = SimpleNamespace(
        sso_fake_client_id="  fake-id  ",
        sso_fake_client_secret=SecretStr("  "),
        sso_fake_issuer="  https://idp.example.com/realms/demo/  ",
        sso_cluster_client_id="  cluster-id ",
        sso_cluster_client_secret=SecretStr("  top-secret  "),
        sso_cluster_issuer="https://oauth.cluster.example.com/",
        sso_cluster_api_url="https://api.cluster.example.com:6443/",
    )
    settings_registry.validate_and_strip_sso_fields(candidate, providers=providers)
    assert candidate.sso_fake_client_id == "fake-id"
    assert candidate.sso_fake_client_secret is None
    assert candidate.sso_fake_issuer == "https://idp.example.com/realms/demo"
    assert candidate.sso_cluster_client_id == "cluster-id"
    assert candidate.sso_cluster_client_secret.get_secret_value() == "top-secret"
    assert candidate.sso_cluster_issuer == "https://oauth.cluster.example.com"
    assert candidate.sso_cluster_api_url == "https://api.cluster.example.com:6443"

    # Non-OIDC cluster API URL rejects a path with field-level ValidationError loc
    bad = SimpleNamespace(
        sso_fake_client_id="",
        sso_fake_client_secret=None,
        sso_fake_issuer="",
        sso_cluster_client_id="",
        sso_cluster_client_secret=None,
        sso_cluster_issuer="https://oauth.cluster.example.com",
        sso_cluster_api_url="https://api.cluster.example.com:6443/unexpected/path",
    )
    with pytest.raises(ValidationError) as exc_info:
        settings_registry.validate_and_strip_sso_fields(bad, providers=providers)
    errors = exc_info.value.errors()
    assert len(errors) == 1
    assert errors[0]["loc"] == ("sso_cluster_api_url",)
    assert "bare origin" in str(errors[0]["ctx"]["error"])


# ---------------------------------------------------------------------------
# Unified write, persist, reset, export & import lifecycle + hooks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_and_reset_invoke_runtime_hooks(registry_db) -> None:
    hooks, calls = _recording_hooks(sync_return=True)

    # 1. Log-file setting invokes apply_log_file + broadcast
    res = await settings_registry.update_settings(
        {"log_max_bytes": "1048576"}, "alice", hooks=hooks
    )
    assert res.changed_keys == ["log_max_bytes"]
    assert len(calls["apply_log_file"]) == 1
    assert len(calls["broadcast_change"]) == 1
    assert get_settings().log_max_bytes == 1048576

    # 2. Sidecar + transcript setting writes bridge, syncs sidecar, warns on 0.0.0.0
    res2 = await settings_registry.update_settings(
        {"sidecar_host": "0.0.0.0", "record_transcripts": "true"},
        "alice",
        hooks=hooks,
    )
    assert any("loopback" in w for w in res2.warnings)
    assert calls["sync_transcript_recording"] == [True]
    bridge_text = registry_db.read_text()
    assert "SIDECAR_HOST=0.0.0.0" in bridge_text
    assert "RECORD_TRANSCRIPTS=true" in bridge_text

    # 3. Reset removes DB override, re-runs log_file hook + broadcast
    reset_res = await settings_registry.reset_setting(
        "log_max_bytes", "alice", hooks=hooks
    )
    assert reset_res.content == {"reset": "log_max_bytes"}
    assert len(calls["apply_log_file"]) == 2
    assert len(calls["broadcast_change"]) == 3


@pytest.mark.asyncio
async def test_update_invalidates_jira_verified_method_and_encrypts_secrets(
    registry_db,
) -> None:
    hooks, _ = _recording_hooks()
    await storage.set_server_settings_batch(
        {"jira_verified_method": "basic"}, updated_by="alice"
    )

    secret = "my-secret-jira-token"  # pragma: allowlist secret
    result = await settings_registry.update_settings(
        {"jira_api_token": secret}, "alice", hooks=hooks
    )
    assert result.redacted_keys == ["jira_api_token"]

    stored = await storage.get_server_settings()
    assert "jira_verified_method" not in stored
    assert stored["jira_api_token"]["value"] != secret

    # Masked by default, revealed on explicit request
    masked = {
        item["key"]: item for item in await settings_registry.list_admin_settings()
    }
    assert masked["jira_api_token"]["value"] == "••••••••"
    assert masked["jira_api_token"]["is_set"] is True

    revealed = {
        item["key"]: item
        for item in await settings_registry.list_admin_settings(
            reveal_key="jira_api_token"
        )
    }
    assert revealed["jira_api_token"]["value"] == secret


@pytest.mark.asyncio
async def test_export_and_import_round_trip_and_secret_redaction(registry_db) -> None:
    hooks, _ = _recording_hooks()
    await settings_registry.update_settings(
        {
            "ai_call_timeout": "25",
            "jenkins_password": "secret-pw",  # pragma: allowlist secret
            "jenkins_url": "https://user:pass@jenkins.example.com",  # pragma: allowlist secret
        },
        "alice",
        hooks=hooks,
    )

    # Default export omits sensitive keys and strips URL credentials
    default_export = await settings_registry.export_settings(include_sensitive=False)
    assert "jenkins_password" not in default_export.content["settings"]
    assert "warning" not in default_export.content
    assert default_export.content["settings"]["ai_call_timeout"] == "25"
    assert "user:pass" not in default_export.content["settings"]["jenkins_url"]

    # Opt-in sensitive export decrypts secrets and attaches warning
    full_export = await settings_registry.export_settings(include_sensitive=True)
    assert (
        full_export.content["settings"]["jenkins_password"]
        == "secret-pw"  # pragma: allowlist secret
    )
    assert "warning" in full_export.content

    # Re-importing the sanitized default export marks credentials-stripped URL unchanged
    dry_run = await settings_registry.import_settings(
        {**default_export.content, "dry_run": True}, "bob", hooks=hooks
    )
    assert dry_run.dry_run is True
    assert "jenkins_url" in dry_run.content["unchanged"]

    # Import with a real change applies atomically and rejects derived keys
    with pytest.raises(HTTPException) as bad_exc:
        await settings_registry.import_settings(
            {"version": 1, "settings": {"sidecar_url": "http://127.0.0.1:9999"}},
            "bob",
            hooks=hooks,
        )
    assert bad_exc.value.status_code == 422

    applied = await settings_registry.import_settings(
        {"version": 1, "settings": {"ai_call_timeout": "40", "log_level": "debug"}},
        "bob",
        hooks=hooks,
    )
    assert applied.dry_run is False
    assert set(applied.changed_keys) == {"ai_call_timeout", "log_level"}
    assert applied.content["restart_required"] == ["log_level"]
    assert get_settings().ai_call_timeout == 40
    assert get_settings().log_level == "DEBUG"


@pytest.mark.asyncio
async def test_persist_setting_validates_and_rejects_server_only_and_derived(
    registry_db, monkeypatch
) -> None:
    hooks, _ = _recording_hooks()
    monkeypatch.setenv("ADMIN_KEY", "boot-secret")
    monkeypatch.setenv("SIDECAR_URL", "http://127.0.0.1:9100")
    monkeypatch.setenv("AI_CALL_TIMEOUT", "33")

    with pytest.raises(HTTPException) as srv_exc:
        await settings_registry.persist_setting("admin_key", "alice", hooks=hooks)
    assert srv_exc.value.status_code == 400

    with pytest.raises(HTTPException) as der_exc:
        await settings_registry.persist_setting("sidecar_url", "alice", hooks=hooks)
    assert der_exc.value.status_code == 400

    persisted = await settings_registry.persist_setting(
        "ai_call_timeout", "alice", hooks=hooks
    )
    assert persisted.key == "ai_call_timeout"
    assert get_settings().ai_call_timeout == 33


@pytest.mark.asyncio
async def test_default_server_settings_excludes_sensitive_and_hidden() -> None:
    payload = settings_registry.get_default_server_settings_payload(
        Settings(
            _env_file=None,
            jenkins_password="pw",  # pragma: allowlist secret
            admin_key="k",
        ),
        lambda settings: ("claude", "claude-sonnet"),
    )
    for key in settings_registry.SENSITIVE_SETTINGS:
        assert key not in payload
    for key in settings_registry.DEFAULTS_HIDDEN_SETTINGS:
        assert key not in payload
    assert payload["ai_provider"] == "claude"
    assert payload["ai_model"] == "claude-sonnet"


@pytest.mark.asyncio
async def test_transcript_sync_failure_surfaces_warning_on_update_and_reset(
    registry_db,
) -> None:
    hooks, _ = _recording_hooks(sync_return=False)
    updated = await settings_registry.update_settings(
        {"record_transcripts": "true"}, "alice", hooks=hooks
    )
    assert any("running sidecar could not be updated" in w for w in updated.warnings)

    reset = await settings_registry.reset_setting(
        "record_transcripts", "alice", hooks=hooks
    )
    assert any(
        "running sidecar could not be updated" in w
        for w in reset.content.get("warnings", [])
    )


@pytest.mark.asyncio
async def test_validate_settings_updates_uses_dynamic_hooks_for_exporters_and_providers(
    registry_db,
) -> None:
    hooks, _ = _recording_hooks(
        exporters=["reportportal"],
        providers={"claude": "claude"},
        authenticated=frozenset({"claude"}),
    )
    updates = {
        "auto_push_exporters": "ReportPortal",
        "ambient_auth_providers": "CLAUDE",
    }
    errors = await settings_registry.validate_settings_updates(updates, hooks=hooks)
    assert errors == []
    assert updates["auto_push_exporters"] == "reportportal"
    assert updates["ambient_auth_providers"] == "claude"

    bad_errors = await settings_registry.validate_settings_updates(
        {"auto_push_exporters": "unknown_exp"}, hooks=hooks
    )
    assert any("unknown exporter plugin" in e for e in bad_errors)


@pytest.mark.asyncio
async def test_list_admin_settings_uses_provider_options(
    registry_db, monkeypatch
) -> None:
    monkeypatch.setattr(
        "rootcoz.ai_client.server_provider_options",
        AsyncMock(return_value=["claude", "gemini"]),
    )
    items = {
        item["key"]: item for item in await settings_registry.list_admin_settings()
    }
    assert items["active_server_providers"]["options"] == ["claude", "gemini"]


@pytest.mark.asyncio
async def test_tag_facets_audit_callback_runs_under_write_lock_in_write_order(
    registry_db, monkeypatch
) -> None:
    """Per-facet audit callbacks must run while TAG_FACETS_WRITE_LOCK is held (#663)."""
    import asyncio
    import json

    hooks, _ = _recording_hooks()
    monkeypatch.setattr(
        storage,
        "get_live_job_labels",
        AsyncMock(return_value={"team-a", "team-b"}),
    )

    facet_a = json.dumps(
        [
            {
                "id": "team",
                "name": "Team",
                "options": [{"label": "A", "tags": ["team-a"]}],
            }
        ]
    )
    facet_b = json.dumps(
        [
            {
                "id": "team",
                "name": "Team",
                "options": [{"label": "B", "tags": ["team-b"]}],
            }
        ]
    )

    observed: list[tuple[str, bool, list[str]]] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def _on_first(changes):
        observed.append(
            (
                "first",
                settings_registry.TAG_FACETS_WRITE_LOCK.locked(),
                [c["op"] for c in changes],
            )
        )
        first_entered.set()
        await release_first.wait()

    async def _on_second(changes):
        observed.append(
            (
                "second",
                settings_registry.TAG_FACETS_WRITE_LOCK.locked(),
                [c["op"] for c in changes],
            )
        )

    # Start concurrent update #1 (holds lock inside callback) and update #2
    t1 = asyncio.create_task(
        settings_registry.update_settings(
            {"tag_facets": facet_a},
            "alice",
            hooks=hooks,
            on_tag_facet_changes=_on_first,
        )
    )
    await asyncio.wait_for(first_entered.wait(), timeout=5.0)
    t2 = asyncio.create_task(
        settings_registry.update_settings(
            {"tag_facets": facet_b},
            "bob",
            hooks=hooks,
            on_tag_facet_changes=_on_second,
        )
    )
    await asyncio.sleep(0.05)
    # Second request must still be waiting for the lock — cannot emit out of order
    assert len(observed) == 1
    release_first.set()
    await asyncio.gather(t1, t2)
    assert observed == [
        ("first", True, ["create"]),
        ("second", True, ["update"]),
    ]

    # Verify import, reset, and persist also hold TAG_FACETS_WRITE_LOCK during callback
    lock_states: dict[str, bool] = {}

    async def _capture(name: str):
        async def _cb(changes):
            lock_states[name] = settings_registry.TAG_FACETS_WRITE_LOCK.locked()

        return _cb

    await settings_registry.import_settings(
        {"version": 1, "settings": {"tag_facets": facet_a}},
        "alice",
        hooks=hooks,
        on_tag_facet_changes=await _capture("import"),
    )
    await settings_registry.reset_setting(
        "tag_facets",
        "alice",
        hooks=hooks,
        on_tag_facet_changes=await _capture("reset"),
    )
    monkeypatch.setenv("TAG_FACETS", facet_b)
    clear_settings_cache()
    # Persist env-sourced tag_facets (diff against default empty before env? set DB to facet_a first)
    await settings_registry.update_settings(
        {"tag_facets": facet_a}, "alice", hooks=hooks
    )
    await settings_registry.persist_setting(
        "tag_facets",
        "alice",
        hooks=hooks,
        on_tag_facet_changes=await _capture("persist"),
    )
    assert lock_states == {"import": True, "reset": True, "persist": True}


# ---------------------------------------------------------------------------
# Architectural deepening invariants (#663)
# ---------------------------------------------------------------------------


def test_main_py_owns_no_duplicated_settings_tables_or_lifecycle_helpers() -> None:
    """main.py must delegate settings registry tables and lifecycle to settings_registry."""
    main_tree = ast.parse((REPO_ROOT / "src/rootcoz/main.py").read_text())
    top_level_funcs = {
        node.name
        for node in main_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    top_level_assigns: set[str] = set()
    for node in main_tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    top_level_assigns.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            top_level_assigns.add(node.target.id)

    for removed in (
        "_get_settings_metadata",
        "_save_settings_to_db",
        "_normalize_enumerated_value",
        "_sanitize_export_value",
        "_mask_diff_value",
        "_diff_import_updates",
        "_empty_override_error",
        "_sso_provider_settings",
        "_sso_sensitive_settings",
        "_sso_restart_required_settings",
        "_sso_section",
        "_validate_settings_updates",
    ):
        assert removed not in top_level_funcs, f"{removed} still defined in main.py"

    for dead_alias in (
        "_DEFAULTS_HIDDEN_SETTINGS",
        "_DERIVED_SETTINGS",
        "_FIELD_TO_CATEGORY",
        "_LOG_FILE_SETTINGS",
        "_RESTART_REQUIRED_SETTINGS",
        "_SENSITIVE_SETTINGS",
        "_SERVER_ONLY_SETTINGS",
        "_SETTING_LABEL_OVERRIDES",
        "_SETTING_VISIBLE_WHEN",
        "_SETTINGS_CATEGORIES",
        "_SIDECAR_BRIDGE_SETTINGS",
        "_get_settings_metadata",
        "_humanize_setting_key",
        "_setting_label",
    ):
        assert dead_alias not in top_level_assigns, (
            f"Dead alias {dead_alias} still lingers in main.py"
        )


def test_config_py_has_no_hardcoded_sso_setting_tuples() -> None:
    """config.py delegates SSO provider stripping/URL validation to settings_registry."""
    config_text = (REPO_ROOT / "src/rootcoz/config.py").read_text()
    assert "def _validate_issuer(" not in config_text
    assert "_SERVER_ONLY_SETTINGS in main.py" not in config_text


def test_frontend_server_settings_page_has_no_mirrored_backend_constants() -> None:
    """ServerSettingsPage.tsx reads category order & grouping from backend metadata."""
    page_text = (REPO_ROOT / "frontend/src/pages/ServerSettingsPage.tsx").read_text()
    for mirrored in (
        "const CATEGORY_ORDER",
        "const TRANSCRIPT_SETTING_KEYS",
        "const JIRA_SHARED_FIELDS",
        "const SERVER_ONLY_SETTING_KEYS",
    ):
        assert mirrored not in page_text, f"{mirrored} still mirrored in frontend"


def test_graft_build_settings_specs_and_bounds() -> None:
    """Both graft build settings live in Repos & workspace with strict bounds (#718)."""
    by_key = {spec.key: spec for spec in settings_registry.SETTINGS_SPECS}
    timeout_spec = by_key["graft_build_timeout_seconds"]
    concurrency_spec = by_key["max_concurrent_graft_builds"]

    assert timeout_spec.category == "Repos & workspace"
    assert timeout_spec.label == "Code-graph build timeout (seconds)"
    assert not timeout_spec.restart_required
    assert not timeout_spec.sensitive

    assert concurrency_spec.category == "Repos & workspace"
    assert concurrency_spec.label == "Max concurrent code-graph builds"
    assert not concurrency_spec.restart_required
    assert not concurrency_spec.sensitive

    assert Settings().graft_build_timeout_seconds == 120
    assert Settings().max_concurrent_graft_builds == 4
    assert Settings(graft_build_timeout_seconds=30).graft_build_timeout_seconds == 30
    assert (
        Settings(graft_build_timeout_seconds=1800).graft_build_timeout_seconds == 1800
    )
    assert Settings(max_concurrent_graft_builds=1).max_concurrent_graft_builds == 1
    assert Settings(max_concurrent_graft_builds=16).max_concurrent_graft_builds == 16

    for bad_timeout in (29, 0, -1, 1801):
        with pytest.raises(ValidationError):
            Settings(graft_build_timeout_seconds=bad_timeout)
    for bad_concurrency in (0, -1, 17):
        with pytest.raises(ValidationError):
            Settings(max_concurrent_graft_builds=bad_concurrency)


# ---------------------------------------------------------------------------
# Numeric min/max bounds extraction & validation (#723)
# ---------------------------------------------------------------------------


def test_extract_numeric_bounds_handles_all_operators_and_tightest_precedence() -> None:
    # Real Settings fields: ge-only, ge+le, gt=0
    clone_bounds = settings_registry._extract_numeric_bounds(
        Settings.model_fields["analysis_clone_depth"]
    )
    assert clone_bounds.min_val == 1
    assert clone_bounds.max_val is None
    assert (clone_bounds.lower_op, clone_bounds.lower_raw) == (">=", 1)

    graph_bounds = settings_registry._extract_numeric_bounds(
        Settings.model_fields["max_workspace_graph_mb"]
    )
    assert graph_bounds.min_val == 16
    assert graph_bounds.max_val == 1_048_576
    assert (graph_bounds.lower_op, graph_bounds.lower_raw) == (">=", 16)
    assert (graph_bounds.upper_op, graph_bounds.upper_raw) == ("<=", 1_048_576)

    clones_bounds = settings_registry._extract_numeric_bounds(
        Settings.model_fields["max_concurrent_repo_clones"]
    )
    assert clones_bounds.min_val == 1
    assert clones_bounds.max_val is None
    assert (clones_bounds.lower_op, clones_bounds.lower_raw) == (">", 0)

    # Synthetic Lt and multi-constraint tightest bound resolution
    lt_field = FieldInfo.from_annotation(int)
    lt_field.metadata = [Lt(lt=10)]
    lt_bounds = settings_registry._extract_numeric_bounds(lt_field)
    assert lt_bounds.min_val is None
    assert lt_bounds.max_val == 9
    assert (lt_bounds.upper_op, lt_bounds.upper_raw) == ("<", 10)

    multi_field = FieldInfo.from_annotation(int)
    multi_field.metadata = [Ge(ge=1), Gt(gt=5), Le(le=20), Lt(lt=10)]
    multi_bounds = settings_registry._extract_numeric_bounds(multi_field)
    assert multi_bounds.min_val == 6
    assert (multi_bounds.lower_op, multi_bounds.lower_raw) == (">", 5)
    assert multi_bounds.max_val == 9
    assert (multi_bounds.upper_op, multi_bounds.upper_raw) == ("<", 10)

    # Unbounded field returns all-None bounds
    unbounded = FieldInfo.from_annotation(int)
    assert settings_registry._extract_numeric_bounds(unbounded) == (
        settings_registry._NumericBounds()
    )


def test_get_settings_metadata_emits_integer_bounds_and_omits_when_absent() -> None:
    by_key = {item["key"]: item for item in settings_registry.get_settings_metadata()}

    assert by_key["analysis_clone_depth"]["min"] == 1
    assert "max" not in by_key["analysis_clone_depth"]

    assert by_key["max_workspace_graph_mb"]["min"] == 16
    assert by_key["max_workspace_graph_mb"]["max"] == 1_048_576

    # gt=0 converts to inclusive min=1
    assert by_key["max_concurrent_repo_clones"]["min"] == 1
    assert "max" not in by_key["max_concurrent_repo_clones"]

    assert by_key["results_max_rows"]["min"] == 0
    assert by_key["results_max_rows"]["max"] == 9_223_372_036_854_775_807

    # Non-integer settings never carry min/max
    for key in ("public_base_url", "wait_for_completion", "ai_provider"):
        assert "min" not in by_key[key]
        assert "max" not in by_key[key]


def test_get_settings_metadata_omits_bounds_for_unbounded_integer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_field = Settings.model_fields["analysis_clone_depth"]
    unbounded_field = FieldInfo.from_field(
        orig_field.default, description=orig_field.description
    )
    unbounded_field.annotation = orig_field.annotation
    monkeypatch.setitem(Settings.model_fields, "analysis_clone_depth", unbounded_field)

    by_key = {item["key"]: item for item in settings_registry.get_settings_metadata()}
    assert by_key["analysis_clone_depth"]["type"] == "integer"
    assert "min" not in by_key["analysis_clone_depth"]
    assert "max" not in by_key["analysis_clone_depth"]


def test_admin_settings_endpoint_exposes_numeric_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "bounds_admin.db"
    admin_key = "test-bounds-admin-key"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("ADMIN_KEY", admin_key)
    monkeypatch.setenv("SECURE_COOKIES", "false")
    clear_db_settings_cache()
    clear_settings_cache()
    try:
        with TestClient(main.app) as client:
            resp = client.get(
                "/api/admin/settings",
                headers={"Authorization": f"Bearer {admin_key}"},
            )
    finally:
        clear_db_settings_cache()
        clear_settings_cache()
    assert resp.status_code == 200
    by_key = {item["key"]: item for item in resp.json()}
    assert by_key["analysis_clone_depth"]["min"] == 1
    assert "max" not in by_key["analysis_clone_depth"]
    assert by_key["max_workspace_graph_mb"]["min"] == 16
    assert by_key["max_workspace_graph_mb"]["max"] == 1_048_576
    assert by_key["max_concurrent_repo_clones"]["min"] == 1
    assert "min" not in by_key["public_base_url"]
    assert "max" not in by_key["public_base_url"]


async def test_validate_settings_updates_uses_shared_bounds_including_lt(
    registry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks, _ = _recording_hooks()

    # Preserves exact '> 0' wording for Gt(0)
    gt_errs = await settings_registry.validate_settings_updates(
        {"max_concurrent_analyses": 0}, hooks=hooks
    )
    assert gt_errs == ["max_concurrent_analyses: must be > 0"]

    # Ge and Le bounds
    ge_errs = await settings_registry.validate_settings_updates(
        {"analysis_clone_depth": 0}, hooks=hooks
    )
    assert ge_errs == ["analysis_clone_depth: must be >= 1"]

    le_errs = await settings_registry.validate_settings_updates(
        {"max_workspace_graph_mb": 1_048_577}, hooks=hooks
    )
    assert le_errs == ["max_workspace_graph_mb: must be <= 1048576"]

    # Synthetic Lt constraint
    orig_field = Settings.model_fields["analysis_clone_depth"]
    lt_info = FieldInfo.from_field(orig_field.default, ge=1, lt=10)
    lt_info.annotation = orig_field.annotation
    monkeypatch.setitem(Settings.model_fields, "analysis_clone_depth", lt_info)

    lt_errs = await settings_registry.validate_settings_updates(
        {"analysis_clone_depth": 10}, hooks=hooks
    )
    assert lt_errs == ["analysis_clone_depth: must be < 10"]

    ok_errs = await settings_registry.validate_settings_updates(
        {"analysis_clone_depth": 9}, hooks=hooks
    )
    assert ok_errs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   "])
async def test_greenwave_subject_type_allows_clearing_and_normalizes_non_empty(
    registry_db, monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    """Empty/whitespace writes clear greenwave_subject_type cleanly on PUT and import."""
    assert "greenwave_subject_type" not in settings_registry.EMPTY_OVERRIDE_FORBIDDEN
    assert settings_registry.empty_override_error("greenwave_subject_type") is None

    monkeypatch.setenv("GREENWAVE_SUBJECT_TYPE", "koji_build")
    clear_settings_cache()
    hooks, _ = _recording_hooks()

    await settings_registry.update_settings(
        {"greenwave_subject_type": blank}, "alice", hooks=hooks
    )
    assert get_settings().greenwave_subject_type == ""

    # Valid non-empty values are trimmed cleanly on write.
    await settings_registry.update_settings(
        {"greenwave_subject_type": "  compose  "}, "alice", hooks=hooks
    )
    assert get_settings().greenwave_subject_type == "compose"

    await settings_registry.import_settings(
        {"version": 1, "settings": {"greenwave_subject_type": blank}},
        "alice",
        hooks=hooks,
    )
    assert get_settings().greenwave_subject_type == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        "koji\x00build",
        "koji\r\nbuild",
        "koji\u200bbuild",
        "\u200b",
        "koji\u2028build",
        "koji\u2029build",
        123,
        "a" * 257,
    ],
)
async def test_validate_settings_updates_rejects_invalid_greenwave_subject_type(
    registry_db, bad: object
) -> None:
    """Reject control/invisible/U+2028/non-str/overlong values on greenwave_subject_type."""
    hooks, _ = _recording_hooks()
    errs = await settings_registry.validate_settings_updates(
        {"greenwave_subject_type": bad}, hooks=hooks
    )
    assert errs
    assert any("GREENWAVE_SUBJECT_TYPE" in err for err in errs)


@pytest.mark.asyncio
async def test_validate_settings_updates_validates_greenwave_krb5_components(
    registry_db,
) -> None:
    """Reject SPN delimiters/whitespace/control chars in krb5 realm and service."""
    hooks, _ = _recording_hooks()

    valid = {
        "greenwave_krb5_realm": "  IPA.REDHAT.COM  ",
        "greenwave_krb5_service": "  HTTP  ",
    }
    assert await settings_registry.validate_settings_updates(valid, hooks=hooks) == []
    assert valid == {
        "greenwave_krb5_realm": "IPA.REDHAT.COM",
        "greenwave_krb5_service": "HTTP",
    }

    clearing = {"greenwave_krb5_realm": "", "greenwave_krb5_service": ""}
    assert (
        await settings_registry.validate_settings_updates(clearing, hooks=hooks) == []
    )
    assert clearing == {"greenwave_krb5_realm": "", "greenwave_krb5_service": ""}

    for key in ("greenwave_krb5_realm", "greenwave_krb5_service"):
        for bad in ("A@B", "A/B", "A\\B", "A B", "A\x00B", "A\u200bB"):
            errs = await settings_registry.validate_settings_updates(
                {key: bad}, hooks=hooks
            )
            assert len(errs) == 1
            assert key.upper() in errs[0]


@pytest.mark.asyncio
async def test_validate_settings_updates_validates_greenwave_policy_url(
    registry_db,
) -> None:
    """GREENWAVE_POLICY_URL accepts https, loopback http, and blank clearing; rejects unsafe URLs."""
    hooks, _ = _recording_hooks()

    for valid_url in (
        "https://greenwave.example.com",
        "https://greenwave.example.com/api/v1.0",
        "http://127.0.0.1:8080",
        "http://localhost:8080/api/v1.0",
        "",
        "   ",
    ):
        assert (
            await settings_registry.validate_settings_updates(
                {"greenwave_policy_url": valid_url}, hooks=hooks
            )
            == []
        )

    for bad_url in (
        "http://greenwave.internal:8080",
        "https://user:pass@greenwave.example.com",  # pragma: allowlist secret
        "https://greenwave.example.com?token=abc",
        "https://greenwave.example.com#section",
        "ftp://greenwave.example.com",
        "not-a-url",
    ):
        errs = await settings_registry.validate_settings_updates(
            {"greenwave_policy_url": bad_url}, hooks=hooks
        )
        assert errs
        assert all("GREENWAVE_POLICY_URL" in e for e in errs)


@pytest.mark.asyncio
async def test_validate_settings_updates_validates_greenwave_product(
    registry_db,
) -> None:
    """GREENWAVE_PRODUCT strips whitespace, allows <=256 chars, rejects control/non-str."""
    hooks, _ = _recording_hooks()

    updates: dict[str, object] = {"greenwave_product": "  my-product  "}
    assert await settings_registry.validate_settings_updates(updates, hooks=hooks) == []
    assert updates["greenwave_product"] == "my-product"

    for valid in ("", "   ", "my-product", "product with spaces", "a" * 256):
        assert (
            await settings_registry.validate_settings_updates(
                {"greenwave_product": valid}, hooks=hooks
            )
            == []
        )

    for bad in (
        "my-product\n",
        "my\rproduct",
        "my\x00product",
        "my\tproduct",
        "my\u200bproduct",
        "a" * 257,
        123,
    ):
        errs = await settings_registry.validate_settings_updates(
            {"greenwave_product": bad}, hooks=hooks
        )
        assert len(errs) == 1
        assert "GREENWAVE_PRODUCT" in errs[0]
