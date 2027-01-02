"""Dedicated tests for the single-source Server Settings registry (#663)."""

from __future__ import annotations

import json
from dataclasses import replace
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
    normalize_feedback_repo_url,
    normalize_gitlab_url,
    normalize_gitlab_url_or_empty,
)
from rootcoz.prow_validation import normalize_prow_url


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


def test_dashboard_and_ci_sources_sections_metadata() -> None:
    """Dashboard sits after Server; Jenkins and Prow are collapsible CI Sources (#749, #769)."""
    assert settings_registry.CATEGORY_ORDER[:4] == (
        "Server",
        "Dashboard",
        "CI Sources",
        "Analysis",
    )
    assert "Jenkins" not in settings_registry.CATEGORY_ORDER
    assert "Prow" not in settings_registry.CATEGORY_ORDER

    by_key = {item["key"]: item for item in settings_registry.get_settings_metadata()}

    rules = by_key["metadata_rules_file"]
    assert rules["category"] == "Dashboard"
    assert rules["category_order"] == 1
    assert rules["restart_required"] is True
    assert "section" not in rules

    ci_sections = {
        "jenkins": (
            "Jenkins",
            (
                "jenkins_url",
                "jenkins_user",
                "jenkins_password",
                "jenkins_ssl_verify",
                "jenkins_timeout",
                "jenkins_artifacts_max_size_mb",
                "wait_for_completion",
                "poll_interval_minutes",
                "max_wait_minutes",
            ),
        ),
        "prow": (
            "Prow",
            (
                "prow_url",
                "gcs_bucket",
                "prow_artifacts_max_size_mb",
                "prow_artifact_max_file_size_mb",
                "prow_artifacts_max_objects",
            ),
        ),
    }
    for section, (label, keys) in ci_sections.items():
        for key in keys:
            row = by_key[key]
            assert row["category"] == "CI Sources", key
            assert row["category_order"] == 2, key
            assert row["section"] == section, key
            assert row["section_label"] == label, key
            assert row["section_collapsible"] is True, key
            assert key not in settings_registry.FIELD_TO_SSO_PROVIDER, key

    # Non-SSO collapsible sections must never leak into FIELD_TO_SSO_PROVIDER.
    assert set(settings_registry.FIELD_TO_SSO_PROVIDER) == set(
        settings_registry.sso_provider_settings()
    )


def test_git_providers_sections_and_gitlab_settings_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitHub and GitLab live as sub-tab sections under 'Git providers' (#824)."""
    from rootcoz.encryption import SENSITIVE_KEYS

    assert "Git providers" in settings_registry.CATEGORY_ORDER
    assert "GitHub issues" not in settings_registry.CATEGORY_ORDER

    specs = [
        spec
        for spec in settings_registry.SETTINGS_SPECS
        if spec.category == "Git providers"
    ]
    assert [spec.key for spec in specs] == [
        "enable_github_issues",
        "github_token",
        "feedback_repo_url",
        "enable_gitlab_issues",
        "gitlab_url",
        "gitlab_token",
        "gitlab_ssl_verify",
    ]
    assert all(spec.section_collapsible is True for spec in specs)

    by_key = {item["key"]: item for item in settings_registry.get_settings_metadata()}
    for section, label, keys in (
        (
            "git_github",
            "GitHub",
            ("enable_github_issues", "github_token", "feedback_repo_url"),
        ),
        (
            "git_gitlab",
            "GitLab",
            ("enable_gitlab_issues", "gitlab_url", "gitlab_token", "gitlab_ssl_verify"),
        ),
    ):
        for key in keys:
            row = by_key[key]
            assert row["category"] == "Git providers", key
            assert row["section"] == section, key
            assert row["section_label"] == label, key
            assert row["section_collapsible"] is True, key
            assert key not in settings_registry.FIELD_TO_SSO_PROVIDER, key

    # Git providers section IDs must never collide with Auth & Security SSO sections.
    auth_sections = {
        spec.section
        for spec in settings_registry.SETTINGS_SPECS
        if spec.category == "Auth & Security" and spec.section
    }
    git_sections = {spec.section for spec in specs if spec.section}
    assert git_sections.isdisjoint(auth_sections)

    specs_by_key = {spec.key: spec for spec in specs}
    assert specs_by_key["gitlab_url"].pre_validate_model is True
    assert specs_by_key["gitlab_url"].defaults_hidden is False
    assert specs_by_key["gitlab_url"].optional_string_default is True
    assert specs_by_key["enable_gitlab_issues"].defaults_hidden is True
    for env_var in ("GITLAB_URL", "GITLAB_TOKEN", "ENABLE_GITLAB_ISSUES"):
        monkeypatch.delenv(env_var, raising=False)
    default_payload = settings_registry.get_default_server_settings_payload(
        Settings(_env_file=None),
        lambda settings: ("claude", "claude-sonnet"),
    )
    assert default_payload["gitlab_url"] == ""
    assert "gitlab_token" not in default_payload
    assert "enable_gitlab_issues" not in default_payload
    assert by_key["gitlab_token"]["sensitive"] is True
    assert "gitlab_token" in SENSITIVE_KEYS
    assert by_key["gitlab_ssl_verify"]["type"] == "boolean"
    assert by_key["gitlab_ssl_verify"]["default"] == "true"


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

    for category, section, first_key in (
        ("Server", "support_chat", "enable_support_chat"),
        ("Jira", None, "enable_jira"),
        ("Git providers", "git_github", "enable_github_issues"),
        ("Git providers", "git_gitlab", "enable_gitlab_issues"),
        ("Results exporters", "datadog", "enable_datadog"),
        ("Results exporters", "greenwave", "enable_greenwave"),
        ("Results exporters", "reportportal", "enable_reportportal"),
        ("Data & retention", "db_backup", "db_backup_schedule_enabled"),
    ):
        section_specs = [
            spec
            for spec in settings_registry.SETTINGS_SPECS
            if spec.category == category and spec.section == section
        ]
        assert section_specs[0].key == first_key, (category, section)

    greenwave_keys = [
        spec.key
        for spec in settings_registry.SETTINGS_SPECS
        if spec.section == "greenwave"
    ]
    assert greenwave_keys[:6] == [
        "enable_greenwave",
        "greenwave_url",
        "greenwave_verify_ssl",
        "greenwave_ca_bundle",
        "greenwave_default_waiver_comment",
        "greenwave_auth_mode",
    ]

    comment_meta = by_key["greenwave_default_waiver_comment"]
    assert comment_meta["section"] == "greenwave"
    assert comment_meta["sensitive"] is False
    assert comment_meta["restart_required"] is False
    assert comment_meta.get("hint") is None
    assert comment_meta["default"] == (
        "Reviewed by: {reviewed_by}.\n"
        "Waived by: {waived_by}.\n"
        "Generated by RootCoz (AI)."
    )
    for key, item in by_key.items():
        if key == "greenwave_default_waiver_comment":
            assert item["multiline"] is True
        else:
            assert "multiline" not in item
    for var in (
        "{reviewed_by}",
        "{waived_by}",
        "{report_url}",
        "{classification}",
        "{job_name}",
        "{build_number}",
    ):
        assert var in comment_meta["description"]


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
async def test_persist_gitlab_token_requires_env_gitlab_url_binding(
    registry_db, monkeypatch
) -> None:
    """Persisting env GITLAB_TOKEN fails with 400 unless env GITLAB_URL is also set."""
    hooks, _ = _recording_hooks()
    monkeypatch.delenv("GITLAB_URL", raising=False)
    monkeypatch.setenv(
        "GITLAB_TOKEN",
        "$$GLTOKEN_env_persist_check$$",  # pragma: allowlist secret  # gitleaks:allow
    )
    clear_settings_cache()

    await settings_registry.update_settings(
        {"gitlab_url": "https://gitlab-db.example.com"}, "alice", hooks=hooks
    )

    with pytest.raises(HTTPException) as exc:
        await settings_registry.persist_setting("gitlab_token", "alice", hooks=hooks)
    assert exc.value.status_code == 400
    assert "GITLAB_URL" in str(exc.value.detail)

    stored_after_refusal = await storage.get_server_settings()
    assert "gitlab_token" not in stored_after_refusal
    assert "gitlab_token_url" not in stored_after_refusal

    # With an env GITLAB_URL pair present, persist succeeds and preserves the env URL binding.
    monkeypatch.setenv("GITLAB_URL", "https://gitlab-env.example.com")
    clear_settings_cache()
    persisted = await settings_registry.persist_setting(
        "gitlab_token", "alice", hooks=hooks
    )
    assert persisted.key == "gitlab_token"
    stored_after_persist = await storage.get_server_settings()
    assert "gitlab_token" in stored_after_persist
    assert (
        stored_after_persist["gitlab_token_url"]["value"]
        == "https://gitlab-env.example.com"
    )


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

    # Default runtime hooks include greenwave alongside reportportal and datadog.
    names, err = settings_registry.normalize_auto_push_exporters(
        "Greenwave, ReportPortal"
    )
    assert err is None
    assert names == ["greenwave", "reportportal"]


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
# Numeric min/max bounds extraction, metadata & validation (#723)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "override_meta", "expected_bounds", "bad_val", "expected_err", "ok_val"),
    [
        # ge-only real field
        (
            "analysis_clone_depth",
            None,
            (1, None, ">=", 1, None, None),
            0,
            "analysis_clone_depth: must be >= 1",
            1,
        ),
        # ge+le real field
        (
            "max_workspace_graph_mb",
            None,
            (16, 1_048_576, ">=", 16, "<=", 1_048_576),
            1_048_577,
            "max_workspace_graph_mb: must be <= 1048576",
            16,
        ),
        # gt=0 converts to inclusive min=1 and preserves '> 0' wording
        (
            "max_concurrent_analyses",
            None,
            (1, None, ">", 0, None, None),
            0,
            "max_concurrent_analyses: must be > 0",
            1,
        ),
        # Synthetic multi-constraint tightest precedence (Ge/Gt/Le/Lt)
        (
            "analysis_clone_depth",
            [Ge(ge=1), Gt(gt=5), Le(le=20), Lt(lt=10)],
            (6, 9, ">", 5, "<", 10),
            10,
            "analysis_clone_depth: must be < 10",
            9,
        ),
        # Unbounded integer emits neither min nor max
        (
            "analysis_clone_depth",
            [],
            (None, None, None, None, None, None),
            None,
            None,
            5,
        ),
        # Non-integer setting never carries min/max
        (
            "public_base_url",
            None,
            (None, None, None, None, None, None),
            None,
            None,
            None,
        ),
    ],
)
@pytest.mark.asyncio
async def test_numeric_bounds_extraction_metadata_and_validation(
    registry_db,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    override_meta: list | None,
    expected_bounds: tuple,
    bad_val: int | None,
    expected_err: str | None,
    ok_val: int | None,
) -> None:
    if override_meta is not None:
        orig = Settings.model_fields[key]
        patched = FieldInfo.from_field(orig.default, description=orig.description)
        patched.annotation = orig.annotation
        patched.metadata = list(override_meta)
        monkeypatch.setitem(Settings.model_fields, key, patched)

    bounds = settings_registry._extract_numeric_bounds(Settings.model_fields[key])
    assert (
        bounds.min_val,
        bounds.max_val,
        bounds.lower_op,
        bounds.lower_raw,
        bounds.upper_op,
        bounds.upper_raw,
    ) == expected_bounds

    by_key = {item["key"]: item for item in settings_registry.get_settings_metadata()}
    assert by_key[key].get("min") == bounds.min_val
    assert by_key[key].get("max") == bounds.max_val
    if bounds.min_val is None:
        assert "min" not in by_key[key]
    if bounds.max_val is None:
        assert "max" not in by_key[key]

    hooks, _ = _recording_hooks()
    if bad_val is not None:
        errs = await settings_registry.validate_settings_updates(
            {key: bad_val}, hooks=hooks
        )
        assert errs == [expected_err]
    if ok_val is not None:
        assert (
            await settings_registry.validate_settings_updates(
                {key: ok_val}, hooks=hooks
            )
            == []
        )


@pytest.mark.asyncio
async def test_validate_settings_updates_validates_greenwave_krb5_components(
    registry_db,
) -> None:
    """Reject SPN delimiters/whitespace/control chars in krb5 realm and service."""
    hooks, _ = _recording_hooks()

    valid = {
        "greenwave_krb5_realm": "  EXAMPLE.COM  ",
        "greenwave_krb5_service": "  HTTP  ",
    }
    assert await settings_registry.validate_settings_updates(valid, hooks=hooks) == []
    assert valid == {
        "greenwave_krb5_realm": "EXAMPLE.COM",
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


def test_admin_settings_multiline_greenwave_waiver_comment_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET exposes multiline only on greenwave_default_waiver_comment; PUT keeps \\n."""
    db_path = tmp_path / "multiline_admin.db"
    admin_key = "test-multiline-admin-key"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("ADMIN_KEY", admin_key)
    monkeypatch.setenv("SECURE_COOKIES", "false")
    headers = {"Authorization": f"Bearer {admin_key}"}
    clear_db_settings_cache()
    clear_settings_cache()
    try:
        with TestClient(main.app) as client:
            initial = client.get("/api/admin/settings", headers=headers)
            assert initial.status_code == 200
            initial_by_key = {item["key"]: item for item in initial.json()}
            assert (
                initial_by_key["greenwave_default_waiver_comment"]["multiline"] is True
            )
            assert [k for k, v in initial_by_key.items() if "multiline" in v] == [
                "greenwave_default_waiver_comment"
            ]

            raw_comment = (
                "Reviewed by: {reviewed_by}.\r\n"
                "Waived by: {waived_by}.\n\n"
                "Ticket: {report_url}\n"
            )
            expected = (
                "Reviewed by: {reviewed_by}.\n"
                "Waived by: {waived_by}.\n\n"
                "Ticket: {report_url}"
            )
            saved = client.put(
                "/api/admin/settings",
                headers=headers,
                json={"settings": {"greenwave_default_waiver_comment": raw_comment}},
            )
            assert saved.status_code == 200, saved.text

            after = client.get("/api/admin/settings", headers=headers)
            assert after.status_code == 200
            after_by_key = {item["key"]: item for item in after.json()}
            entry = after_by_key["greenwave_default_waiver_comment"]
            assert entry["source"] == "db"
            assert entry["value"] == expected
            assert get_settings().greenwave_default_waiver_comment == expected
    finally:
        clear_db_settings_cache()
        clear_settings_cache()


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        (
            {"sensitive": True, "multiline": True},
            "cannot set both sensitive=True and multiline=True",
        ),
        (
            {"strict_normalizer": normalize_gitlab_url},
            "with strict_normalizer must set pre_validate_model=True",
        ),
    ],
)
def test_setting_spec_rejects_invalid_flag_combinations(
    kwargs: dict[str, object], match: str
) -> None:
    """SettingSpec rejects contradictory flag combinations at construction time."""
    with pytest.raises(ValueError, match=match):
        settings_registry.SettingSpec("test_spec", **kwargs)


@pytest.mark.asyncio
async def test_enable_jira_issues_defaults_true_and_respects_false_override(
    registry_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ENABLE_JIRA_ISSUES defaults to true when unset and honors a false override."""
    monkeypatch.delenv("ENABLE_JIRA_ISSUES", raising=False)
    clear_db_settings_cache()
    clear_settings_cache()

    default_settings = Settings()
    assert default_settings.enable_jira_issues is True
    assert main._jira_issue_creation_enabled(default_settings) is True

    items = {
        item["key"]: item for item in await settings_registry.list_admin_settings()
    }
    entry = items["enable_jira_issues"]
    assert entry["value"] == "true"
    assert entry["default"] == "true"
    assert entry["is_set"] is True
    assert entry["source"] == "default"

    hooks, _ = _recording_hooks()
    await settings_registry.update_settings(
        {"enable_jira_issues": "false"}, "admin", hooks=hooks
    )

    after_items = {
        item["key"]: item for item in await settings_registry.list_admin_settings()
    }
    assert after_items["enable_jira_issues"]["value"] == "false"
    assert after_items["enable_jira_issues"]["source"] == "db"
    overridden = get_settings()
    assert overridden.enable_jira_issues is False
    assert main._jira_issue_creation_enabled(overridden) is False


@pytest.mark.parametrize(
    ("raw", "expected_valid", "secret_marker"),
    [
        ("https://gitlab.example.com/", "https://gitlab.example.com", None),
        (
            "https://user:glpass@gitlab.example.com/sub/",  # pragma: allowlist secret
            "https://gitlab.example.com/sub",
            None,
        ),
        ("", "", None),
        (
            "ftp://user:glsecret@gitlab.example.com/",  # pragma: allowlist secret
            None,
            "glsecret",
        ),
        ("https://gitlab.example.com?token=glsecret", None, "glsecret"),
        ("https://gitlab.example.com#glsecret", None, "glsecret"),
        ("https://gitlab.example.com/\nglsecret", None, "glsecret"),
        (12345, None, None),
    ],
)
@pytest.mark.asyncio
async def test_validate_settings_updates_gitlab_url_strict_on_write(
    registry_db,
    raw: object,
    expected_valid: str | None,
    secret_marker: str | None,
) -> None:
    """Admin writes strictly validate gitlab_url without echoing secrets."""
    hooks, _ = _recording_hooks()
    updates: dict[str, object] = {"gitlab_url": raw}
    errs = await settings_registry.validate_settings_updates(updates, hooks=hooks)
    if expected_valid is not None:
        assert errs == []
        assert updates["gitlab_url"] == expected_valid
    else:
        assert len(errs) == 1
        assert "gitlab_url" in errs[0]
        if secret_marker is not None:
            assert secret_marker not in errs[0]
        with pytest.raises(HTTPException) as exc_info:
            await settings_registry.import_settings(
                {"version": 1, "settings": {"gitlab_url": raw}},
                "admin",
                hooks=hooks,
            )
        assert exc_info.value.status_code == 422
        if secret_marker is not None:
            assert secret_marker not in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_list_admin_settings_normalizes_gitlab_url_db_and_env_without_secret_leak(
    registry_db, monkeypatch
) -> None:
    """list_admin_settings normalizes gitlab_url DB and env values and omits invalid env values."""
    hooks, _ = _recording_hooks()
    monkeypatch.setenv(
        "GITLAB_URL",
        "https://gitlab.example.com/?token=secret-env-token#frag",
    )
    clear_settings_cache()

    await settings_registry.update_settings(
        {"gitlab_url": "https://gitlab.db.example.com/"},
        "admin",
        hooks=hooks,
    )
    items = await settings_registry.list_admin_settings()
    by_key = {item["key"]: item for item in items}
    gl = by_key["gitlab_url"]
    assert gl["source"] == "db"
    assert gl["value"] == "https://gitlab.db.example.com"
    assert gl["has_env_var"] is True
    assert "env_var_value" not in gl
    assert "secret-env-token" not in json.dumps(items)

    await storage.set_server_settings_batch(
        {"gitlab_url": "https://gitlab.db.example.com/?token=secret-db-token#frag"},
        "admin",
    )
    corrupted_items = await settings_registry.list_admin_settings()
    corrupted_gl = next(i for i in corrupted_items if i["key"] == "gitlab_url")
    assert corrupted_gl["value"] == ""
    assert corrupted_gl["has_env_var"] is True
    assert "env_var_value" not in corrupted_gl
    serialized = json.dumps(corrupted_items)
    assert "secret-db-token" not in serialized
    assert "secret-env-token" not in serialized

    monkeypatch.setenv(
        "GITLAB_URL",
        "https://user:envpass@gitlab.env.example.com/sub/",  # pragma: allowlist secret
    )
    clear_settings_cache()
    valid_env_items = await settings_registry.list_admin_settings()
    valid_env_gl = next(i for i in valid_env_items if i["key"] == "gitlab_url")
    assert valid_env_gl["has_env_var"] is True
    assert valid_env_gl["env_var_value"] == "https://gitlab.env.example.com/sub"
    assert "envpass" not in json.dumps(valid_env_items)


@pytest.mark.parametrize(
    (
        "key",
        "expected_strict",
        "expected_override",
        "raw",
        "expected_normalized",
        "invalid_override_raw",
        "invalid_override_expected",
    ),
    [
        (
            "prow_url",
            normalize_prow_url,
            None,
            "  https://prow.example.com  ",
            "https://prow.example.com",
            None,
            None,
        ),
        (
            "gitlab_url",
            normalize_gitlab_url,
            normalize_gitlab_url_or_empty,
            "https://gitlab.example.com/sub/",
            "https://gitlab.example.com/sub",
            "https://gitlab.example.com/?token=bad",
            "",
        ),
        (
            "feedback_repo_url",
            None,
            normalize_feedback_repo_url,
            "  https://github.com/acme/feedback  ",
            "https://github.com/acme/feedback",
            "   ",
            "https://github.com/myk-org/rootcoz",
        ),
    ],
)
@pytest.mark.asyncio
async def test_setting_spec_normalizer_descriptors_and_dispatch(
    registry_db,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    expected_strict,
    expected_override,
    raw: str,
    expected_normalized: str,
    invalid_override_raw: str | None,
    invalid_override_expected: str | None,
) -> None:
    """Normalizer-bearing SettingSpecs declare their callables and dispatch via them."""
    spec = settings_registry.REGISTRY[key]
    assert spec.strict_normalizer is expected_strict
    assert spec.override_normalizer is expected_override

    hooks, _ = _recording_hooks()
    if expected_strict is not None:
        assert key in settings_registry.PRE_VALIDATE_MODEL_KEYS
        updates: dict[str, object] = {key: raw}
        assert (
            await settings_registry.validate_settings_updates(updates, hooks=hooks)
            == []
        )
        assert updates[key] == expected_normalized

    if expected_override is not None:
        assert (
            settings_registry.normalize_setting_override(key, raw)
            == expected_normalized
        )
        if invalid_override_raw is not None:
            assert (
                settings_registry.normalize_setting_override(key, invalid_override_raw)
                == invalid_override_expected
            )

    strict_calls: list[object] = []
    override_calls: list[str] = []

    def _spy_strict(value: object) -> str:
        strict_calls.append(value)
        return "https://strict-dispatched.example.com"

    def _spy_override(value: str) -> str:
        override_calls.append(value)
        return "https://override-dispatched.example.com"

    patch_fields: dict[str, object] = {"override_normalizer": _spy_override}
    if expected_strict is not None:
        patch_fields["strict_normalizer"] = _spy_strict
    patched_registry = {
        **settings_registry.REGISTRY,
        key: replace(spec, **patch_fields),
    }
    monkeypatch.setattr(settings_registry, "REGISTRY", patched_registry)

    if expected_strict is not None:
        dispatched_updates: dict[str, object] = {key: raw}
        assert (
            await settings_registry.validate_settings_updates(
                dispatched_updates, hooks=hooks
            )
            == []
        )
        assert strict_calls == [raw]
        assert dispatched_updates[key] == "https://strict-dispatched.example.com"

    assert (
        settings_registry.normalize_setting_override(key, raw)
        == "https://override-dispatched.example.com"
    )
    assert override_calls == [raw]
