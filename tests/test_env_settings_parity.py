"""Env ↔ Server Settings parity (#347): sidecar bridge, unblocked settings,
notifications, and session TTL reading Settings instead of raw env."""

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import main, monitoring, settings_registry, storage, transcripts
from rootcoz.config import (
    GREENWAVE_AUTH_MODES,
    GREENWAVE_KNOWN_CLASSIFICATIONS,
    JIRA_AUTH_MODES,
    RESULTS_RETENTION_DAYS_MAX,
    SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS,
    SIDECAR_TRANSCRIPTS_MAX_SIZE_MB,
    SQLITE_INT_MAX,
    Settings,
    clear_db_settings_cache,
    clear_settings_cache,
    db_setting_is_set,
    get_settings,
    greenwave_method_missing_fields,
    update_db_settings_cache,
)
from rootcoz.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "parity.db")
    monkeypatch.setenv("ADMIN_KEY", "parity-bootstrap-key")
    monkeypatch.setenv("SECURE_COOKIES", "false")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "parity.db"))
    clear_settings_cache()
    with TestClient(app) as client:
        yield client
    clear_settings_cache()
    clear_db_settings_cache()


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    """Point the env bridge at a temp file."""
    path = tmp_path / "env"
    monkeypatch.setattr(transcripts, "ENV_BRIDGE_PATH", path)
    return path


def _admin_headers():
    return {"Authorization": "Bearer parity-bootstrap-key"}


# --- Bridge writer ---


def test_bridge_writes_only_overrides_and_quotes_values(bridge):
    transcripts.write_sidecar_env_bridge(
        {
            "SIDECAR_HOST": "127.0.0.1",
            "SIDECAR_PORT": None,
            "NODE_BINARY": "/opt/my node/bin/node",  # value with a space must survive `source`
        }
    )
    content = bridge.read_text()
    assert "SIDECAR_HOST=127.0.0.1" in content
    assert "NODE_BINARY='/opt/my node/bin/node'" in content
    assert "SIDECAR_PORT" not in content  # no override → no assignment


def test_bridge_empty_writes_comment_only(bridge):
    transcripts.write_sidecar_env_bridge({"SIDECAR_HOST": None})
    assert bridge.read_text() == "# no DB overrides for the sidecar\n"


def test_transcript_bridge_wrapper_still_works(bridge):
    transcripts.write_transcript_env_bridge(True)
    assert bridge.read_text() == "RECORD_TRANSCRIPTS=true\n"


# --- Save / reset flow ---


def test_save_sidecar_settings_writes_bridge_and_warns_on_non_loopback(client, bridge):
    response = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "sidecar_host": "0.0.0.0",
                "sidecar_port": "9200",
                "pi_sidecar_log_level": "debug",
            }
        },
    )
    assert response.status_code == 200
    warnings = response.json().get("warnings", [])
    assert any("sidecar_host" in w and "loopback" in w for w in warnings)
    content = bridge.read_text()
    assert "SIDECAR_HOST=0.0.0.0" in content
    assert "SIDECAR_PORT=9200" in content
    assert "PI_SIDECAR_LOG_LEVEL=debug" in content
    assert "RECORD_TRANSCRIPTS" not in content  # no override for it


@pytest.mark.asyncio
async def test_stale_removed_db_setting_rows_do_not_crash_startup_or_settings_api(
    tmp_path, monkeypatch
):
    """Upgrade safety (#622): init_db one-time migration deletes stale
    acpx_agents/cli_agents/cursor_api_key rows idempotently, and
    load_db_settings + settings API still ignore unknown keys cleanly without
    dropping valid DB overrides."""
    from rootcoz.config import load_db_settings

    db_path = tmp_path / "upgrade.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("ADMIN_KEY", "parity-bootstrap-key")
    monkeypatch.setenv("SECURE_COOKIES", "false")
    monkeypatch.setenv("DB_PATH", str(db_path))
    clear_db_settings_cache()
    clear_settings_cache()

    await storage.init_db()
    # Simulate a pre-#622 database: seed legacy rows and clear the migration
    # marker so the next init_db() runs the one-time cleanup migration.
    await storage.set_server_settings_batch(
        {
            "acpx_agents": "cursor",
            "cli_agents": "claude,gemini",
            "cursor_api_key": "stale-secret",  # pragma: allowlist secret
            "ai_provider": "claude",
        },
        updated_by="pre-622-admin",
    )
    async with storage._connect_db() as db:
        await db.execute(
            "DELETE FROM _migrations_applied WHERE key = ?",
            ("remove_legacy_agent_settings_v1",),
        )
        await db.commit()

    try:
        # 1. init_db migration removes the 3 obsolete rows and keeps valid ones.
        await storage.init_db()
        stored_after_migration = await storage.get_server_settings()
        assert "acpx_agents" not in stored_after_migration
        assert "cli_agents" not in stored_after_migration
        assert "cursor_api_key" not in stored_after_migration
        assert stored_after_migration["ai_provider"]["value"] == "claude"

        # Migration is idempotent (re-running init_db is a safe no-op).
        await storage.init_db()
        assert set((await storage.get_server_settings()).keys()) == {"ai_provider"}

        # 2. Even if an unknown row exists in server_settings, load_db_settings
        # and the settings API ignore it cleanly without dropping valid overrides.
        await storage.set_server_settings_batch(
            {"unknown_future_setting": "ignored-value"},
            updated_by="pre-622-admin",
        )
        await load_db_settings()
        settings = get_settings()
        assert settings.ai_provider == "claude"
        assert not hasattr(settings, "acpx_agents")
        assert not hasattr(settings, "cli_agents")
        assert not hasattr(settings, "cursor_api_key")
        assert not hasattr(settings, "unknown_future_setting")

        with TestClient(app) as test_client:
            listed = test_client.get("/api/admin/settings", headers=_admin_headers())
            assert listed.status_code == 200
            keys = {item["key"] for item in listed.json()}
            assert "acpx_agents" not in keys
            assert "cli_agents" not in keys
            assert "cursor_api_key" not in keys
            assert "unknown_future_setting" not in keys

            exported = test_client.get(
                "/api/admin/settings/export", headers=_admin_headers()
            )
            assert exported.status_code == 200
            exported_settings = exported.json()["settings"]
            assert exported_settings == {"ai_provider": "claude"}
    finally:
        clear_db_settings_cache()
        clear_settings_cache()


def test_save_loopback_sidecar_host_has_no_warning(client, bridge):
    response = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"sidecar_host": "127.0.0.1"}},
    )
    assert response.status_code == 200
    assert not response.json().get("warnings")


def test_empty_sidecar_host_rejected(client, bridge):
    # An empty sidecar_host override would export SIDECAR_HOST='' — pi-config's
    # nullish coalescing selects the empty string over its loopback default,
    # binding an unspecified address. Empty is rejected; Reset falls back to
    # env/default instead (Qodo r1 finding 3).
    response = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"sidecar_host": ""}},
    )
    assert response.status_code == 400
    assert "cannot be empty" in response.json()["detail"]


@pytest.mark.parametrize("blank", ["", "   ", "\u200b"])
def test_empty_greenwave_subject_type_rejected_preserves_env(
    client, monkeypatch, blank: str
):
    """PUT and import reject blank/whitespace/invisible greenwave_subject_type,
    preserving a non-default GREENWAVE_SUBJECT_TYPE env var."""
    monkeypatch.setenv("GREENWAVE_SUBJECT_TYPE", "koji_build")
    clear_settings_cache()
    assert get_settings().greenwave_subject_type == "koji_build"

    put_resp = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"greenwave_subject_type": blank}},
    )
    assert put_resp.status_code == 400
    assert "cannot be empty" in put_resp.json()["detail"]
    assert "Reset" in put_resp.json()["detail"]
    assert get_settings().greenwave_subject_type == "koji_build"

    import_resp = client.post(
        "/api/admin/settings/import",
        headers=_admin_headers(),
        json={"version": 1, "settings": {"greenwave_subject_type": blank}},
    )
    assert import_resp.status_code == 422
    assert "cannot be empty" in import_resp.json()["detail"]
    assert "Reset" in import_resp.json()["detail"]
    assert get_settings().greenwave_subject_type == "koji_build"


def test_reset_sidecar_setting_clears_bridge_assignment(client, bridge):
    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"sidecar_port": "9200"}},
    )
    assert saved.status_code == 200
    assert "SIDECAR_PORT=9200" in bridge.read_text()
    reset = client.delete("/api/admin/settings/sidecar_port", headers=_admin_headers())
    assert reset.status_code == 200
    assert "SIDECAR_PORT" not in bridge.read_text()


def test_sidecar_settings_metadata_category_and_restart(client):
    response = client.get("/api/admin/settings", headers=_admin_headers())
    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()}
    for key in settings_registry.SIDECAR_BRIDGE_SETTINGS:
        assert by_key[key]["restart_required"] is True, key
    # The bridge keys split by purpose (#585): what the sidecar process binds
    # and runs, its own log level, and where its transcripts land.
    assert by_key["sidecar_host"]["category"] == "Advanced"
    assert by_key["pi_sidecar_log_level"]["category"] == "Logging"
    assert by_key["pi_sidecar_transcripts_dir"]["category"] == "Advanced"
    assert by_key["sidecar_host"]["restart_required"] is True
    # Notifications category with a sensitive SMTP password.
    assert by_key["smtp_host"]["category"] == "Notifications"
    assert by_key["smtp_password"]["sensitive"] is True
    assert by_key["slack_webhook_url"]["sensitive"] is True
    assert by_key["session_ttl_hours"]["category"] == "Auth & Security"
    # Restart-required metadata for the previously blocked restart class.
    for key in (
        "default_user_role",
        "secure_cookies",
        "trust_proxy_headers",
        "log_level",
        "metadata_rules_file",
    ):
        assert by_key[key]["restart_required"] is True, key


def test_every_setting_has_a_human_label():
    """Every Settings field gets a label that is not the machine key (#379)."""
    for name in Settings.model_fields:
        label = settings_registry.setting_label(name)
        assert label, name
        assert label not in {name, name.upper()}, name
        assert not label.isupper(), name


def test_setting_label_overrides_target_real_fields():
    """An override for a field that no longer exists is dead metadata."""
    assert set(settings_registry.SETTING_LABEL_OVERRIDES) <= set(Settings.model_fields)


@pytest.mark.parametrize(
    ("key", "label"),
    [
        ("wait_for_completion", "Wait for completion"),
        ("audit_max_rows", "Audit max rows"),
        ("audit_retention_days", "Audit retention (days)"),
        ("poll_interval_minutes", "Poll interval (minutes)"),
        ("jenkins_artifacts_max_size_mb", "Jenkins artifacts max size (MB)"),
        ("enable_github_issues", "Enable GitHub issues"),
        ("ai_model", "AI model"),
        ("mcp_sso_rbac_url_id", "MCP SSO RBAC URL ID"),
    ],
)
def test_humanize_setting_key(key, label):
    assert settings_registry.humanize_setting_key(key) == label


def test_setting_label_override_wins_over_the_humaniser():
    assert (
        settings_registry.humanize_setting_key("session_ttl_hours")
        == "Session TTL (hours)"
    )
    assert (
        settings_registry.setting_label("session_ttl_hours")
        == "Session lifetime (hours)"
    )


def test_settings_endpoint_labels_every_entry(client):
    response = client.get("/api/admin/settings", headers=_admin_headers())
    assert response.status_code == 200
    entries = response.json()
    assert {item["key"] for item in entries} == set(Settings.model_fields)
    for item in entries:
        assert item["label"], item["key"]
        assert item["label"] != item["key"], item["key"]
    by_key = {item["key"]: item for item in entries}
    assert by_key["audit_retention_days"]["label"] == "Audit retention (days)"
    assert by_key["admin_key"]["label"] == "Admin API key"
    # Labels do not change the machine key or the DB-only row's empty env_var.
    assert by_key["jira_auth_mode"]["env_var"] == ""
    assert by_key["admin_key"]["env_var"] == "ADMIN_KEY"


def test_sso_settings_carry_the_provider_that_owns_them(client):
    """The provider registry decides the sub-section, not a list in the UI.

    A provider declares the fields it reads, so a provider the frontend has never
    heard of still reaches its own section — the UI used to guess from the key
    against a hand-written map, which filed a new provider's fields under the
    generic policy block.
    """
    response = client.get("/api/admin/settings", headers=_admin_headers())
    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()}

    # Declared per provider class: collapsible sub-sections.
    from rootcoz.auth import sso as auth_sso

    for provider in auth_sso.PROVIDER_CLASSES:
        for field in provider.settings_fields:
            assert by_key[field]["section"] == provider.name, field
            assert by_key[field]["section_label"] == provider.display_name, field
            assert by_key[field]["section_collapsible"] is True, field

    # Generic SSO policy: non-collapsible "sso" section.
    for generic in (
        "sso_allowed_domains",
        "sso_state_ttl_seconds",
        "sso_device_code_ttl_seconds",
        "sso_device_poll_interval_seconds",
    ):
        assert by_key[generic]["section"] == "sso", generic
        assert by_key[generic]["section_label"] == "SSO", generic
        assert "section_collapsible" not in by_key[generic], generic

    # Nothing outside SSO claims a section.
    assert "section" not in by_key["admin_key"]
    assert "section" not in by_key["ai_model"]
    assert "section" not in by_key["jenkins_url"]


def test_jira_atst_setting_registration(client):
    """jira_atst_token is registered like every Jira method credential."""
    response = client.get("/api/admin/settings", headers=_admin_headers())
    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()}
    assert by_key["jira_atst_token"]["category"] == "Jira"
    assert by_key["jira_atst_token"]["sensitive"] is True
    assert by_key["jira_atst_token"]["env_var"] == "JIRA_ATST_TOKEN"
    # 'atst' is an accepted jira_auth_mode value on the admin write path
    good = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"jira_auth_mode": "atst"}},
    )
    assert good.status_code == 200
    bad = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"jira_auth_mode": "kerberos"}},
    )
    assert bad.status_code == 400


def test_log_level_validation(client):
    bad = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"log_level": "LOUD"}},
    )
    assert bad.status_code == 400
    assert "log_level" in bad.json()["detail"]
    good = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"log_level": "DEBUG"}},
    )
    assert good.status_code == 200


def test_default_user_role_validation_on_save(client):
    bad = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"default_user_role": "superuser"}},
    )
    assert bad.status_code == 400
    good = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"default_user_role": "operator"}},
    )
    assert good.status_code == 200


def test_apply_log_level_setting_levels_rootcoz_loggers():
    import logging

    parent = logging.getLogger("rootcoz")
    previous = parent.level
    update_db_settings_cache({"log_level": "ERROR"})
    try:
        main._apply_log_level_setting()
        # The parent carries the level; NOTSET children inherit it.
        assert parent.level == logging.ERROR
        assert logging.getLogger("rootcoz.storage").getEffectiveLevel() == logging.ERROR
        # A module first imported after the override (lazily) creates its
        # logger through the same helper — it inherits too. The old
        # walk-existing-loggers approach missed exactly these.
        from rootcoz import get_child_logger

        lazy = get_child_logger("rootcoz.lazily_imported")
        assert lazy.getEffectiveLevel() == logging.ERROR
    finally:
        clear_db_settings_cache()
        parent.setLevel(previous)


def test_module_loggers_inherit_parent_level():
    """Import-time env snapshots no longer pin module logger levels (#347).

    Every rootcoz module logger is NOTSET and follows the rootcoz parent,
    so a level change on the parent reaches modules that simple_logger
    created with their own handlers and propagate=False.
    """
    import logging

    parent = logging.getLogger("rootcoz")
    previous = parent.level
    try:
        parent.setLevel(logging.DEBUG)
        for name in ("rootcoz.storage", "rootcoz.ai_client", "rootcoz.main"):
            assert logging.getLogger(name).level == logging.NOTSET, name
            assert logging.getLogger(name).getEffectiveLevel() == logging.DEBUG, name
    finally:
        parent.setLevel(previous)


# --- Notifications read Settings ---


def test_send_email_alert_reads_settings_over_env(monkeypatch):
    update_db_settings_cache(
        {
            "smtp_host": "smtp.example.com",
            "smtp_port": "2525",
            "alert_email_to": "oncall@example.com",
        }
    )
    try:
        captured = {}

        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                captured["host"], captured["port"] = host, port

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def send_message(self, msg):
                captured["to"] = msg["To"]

        monkeypatch.setattr(monitoring.smtplib, "SMTP", FakeSMTP)
        assert monitoring.send_email_alert("subject", "body")
        assert captured == {
            "host": "smtp.example.com",
            "port": 2525,
            "to": "oncall@example.com",
        }
    finally:
        clear_db_settings_cache()


def test_send_email_alert_without_config_is_a_no_op():
    clear_db_settings_cache()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.delenv("SMTP_HOST", raising=False)
    try:
        assert not monitoring.send_email_alert("subject", "body")
    finally:
        monkeypatch.undo()


async def test_send_slack_alert_reads_settings(monkeypatch):
    update_db_settings_cache({"slack_webhook_url": "https://hooks.example.com/x"})
    try:
        sent = {}

        async def fake_post(self, url, json=None):
            sent["url"] = url
            return MagicMock(status_code=200)

        with patch.object(monitoring.httpx.AsyncClient, "post", fake_post):
            assert await monitoring.send_slack_alert("hello")
        assert sent["url"] == "https://hooks.example.com/x"
    finally:
        clear_db_settings_cache()


# --- Session TTL from Settings ---


async def test_session_ttl_follows_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "ttl.db")
    await storage.init_db()
    update_db_settings_cache({"session_ttl_hours": "2"})
    try:
        assert storage.current_session_ttl_hours() == 2
        assert storage.current_session_ttl_seconds() == 7200
        token = await storage.create_session("alice")
        session = await storage.get_session(token)
        expires = datetime.strptime(session["expires_at"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=UTC
        )
        remaining = expires - datetime.now(UTC)
        assert timedelta_hours(1.5) < remaining < timedelta_hours(2.5)
    finally:
        clear_db_settings_cache()


def timedelta_hours(hours: float):
    from datetime import timedelta

    return timedelta(hours=hours)


async def test_session_ttl_invalid_env_keeps_default(monkeypatch):
    monkeypatch.setenv("SESSION_TTL_HOURS", "not-a-number")
    clear_settings_cache()
    try:
        assert get_settings().session_ttl_hours == 720
    finally:
        monkeypatch.delenv("SESSION_TTL_HOURS")
        clear_settings_cache()


# --- Save-to-DB persist (env → DB promotion, #347 add-on) ---


def test_persist_promotes_env_value_to_db(client, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.parity.example.com")
    clear_settings_cache()
    before = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    assert before["smtp_host"]["source"] == "env"

    response = client.post(
        "/api/admin/settings/smtp_host/persist", headers=_admin_headers()
    )
    assert response.status_code == 200
    assert response.json() == {"key": "smtp_host", "source": "db"}

    after = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    assert after["smtp_host"]["source"] == "db"
    assert after["smtp_host"]["value"] == "smtp.parity.example.com"

    # Dropping the deployment env no longer reverts the setting — the DB
    # override (and the updated cache) keeps the persisted value.
    monkeypatch.delenv("SMTP_HOST")
    clear_settings_cache()
    assert get_settings().smtp_host == "smtp.parity.example.com"


async def test_persist_sensitive_key_stored_encrypted(client, monkeypatch):
    from rootcoz.encryption import decrypt_value

    secret = "https://hooks.example.com/secret-path"  # pragma: allowlist secret
    monkeypatch.setenv("SLACK_WEBHOOK_URL", secret)
    response = client.post(
        "/api/admin/settings/slack_webhook_url/persist", headers=_admin_headers()
    )
    assert response.status_code == 200
    row = (await storage.get_server_settings())["slack_webhook_url"]
    assert row["value"] != secret  # stored encrypted, not plaintext
    assert decrypt_value(row["value"]) == secret


def test_persist_rejections(client, monkeypatch):
    # No env value set
    monkeypatch.delenv("SMTP_HOST", raising=False)
    missing = client.post(
        "/api/admin/settings/smtp_host/persist", headers=_admin_headers()
    )
    assert missing.status_code == 400
    assert "no env value" in missing.json()["detail"]
    # Unknown key
    unknown = client.post(
        "/api/admin/settings/not_a_setting/persist", headers=_admin_headers()
    )
    assert unknown.status_code == 400
    assert "Unknown setting" in unknown.json()["detail"]
    # Server-only key
    server_only = client.post(
        "/api/admin/settings/db_path/persist", headers=_admin_headers()
    )
    assert server_only.status_code == 400


# --- DB-only settings are never promoted from the environment (#346, #183) ---


def test_greenwave_auth_mode_is_never_promoted_from_env(client, monkeypatch):
    """A stray GREENWAVE_AUTH_MODE is ignored: the mode is DB-only."""
    monkeypatch.setenv("GREENWAVE_AUTH_MODE", "bearer")
    clear_settings_cache()
    try:
        response = client.post(
            "/api/admin/settings/greenwave_auth_mode/persist",
            headers=_admin_headers(),
        )
        assert response.status_code == 400
        assert "no env value" in response.json()["detail"]
        # The env var never became the effective mode either.
        assert get_settings().greenwave_auth_mode != "bearer"
    finally:
        monkeypatch.delenv("GREENWAVE_AUTH_MODE")
        clear_settings_cache()


def test_persist_applies_the_same_cross_field_rules_as_put(client, monkeypatch):
    """An env value the PUT path would refuse is not promoted either.

    The OIDC token endpoint carries the client secret, so it stays HTTPS-only
    in every auth mode — an http:// value must not slip in through the env door.
    """
    monkeypatch.setenv("GREENWAVE_OIDC_TOKEN_URL", "http://sso.example.com/token")
    clear_settings_cache()
    try:
        response = client.post(
            "/api/admin/settings/greenwave_oidc_token_url/persist",
            headers=_admin_headers(),
        )
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "Invalid env value for 'greenwave_oidc_token_url'" in detail
        assert "GREENWAVE_OIDC_TOKEN_URL" in detail
    finally:
        monkeypatch.delenv("GREENWAVE_OIDC_TOKEN_URL")
        clear_settings_cache()


def test_db_only_settings_are_not_advertised_as_persistable(client):
    """Metadata states the same rule the persist endpoint enforces.

    A DB-only setting has no env value to promote, so `persistable: true`
    would promise a "Save to DB" action the endpoint answers with 400.
    """
    items = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    for key in ("jira_auth_mode", "greenwave_auth_mode"):
        assert items[key]["env_var"] == ""
        assert items[key]["persistable"] is False


def test_persist_judges_a_key_on_its_own_effective_pair(client, monkeypatch):
    """Cross-field rules apply, and a valid value is still promoted.

    The persist endpoint now runs the same validator as PUT, so a greenwave URL
    is judged against the mode currently in effect — an https URL persists, an
    http one is refused for a credential-bearing mode.
    """
    put = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "greenwave_auth_mode": "bearer",
                "greenwave_api_token": "fake-placeholder-token",  # notsecret  # pragma: allowlist secret
            }
        },
    )
    assert put.status_code == 200, put.text
    try:
        monkeypatch.setenv("GREENWAVE_URL", "https://waiverdb.example.com")
        clear_settings_cache()
        promoted = client.post(
            "/api/admin/settings/greenwave_url/persist", headers=_admin_headers()
        )
        assert promoted.status_code == 200, promoted.text
        assert promoted.json() == {"key": "greenwave_url", "source": "db"}
        # The override survives losing the env var — that is the point of the
        # env→DB promotion, and the cross-field rule must not stand in its way.
        monkeypatch.delenv("GREENWAVE_URL")
        clear_settings_cache()
        assert get_settings().greenwave_url == "https://waiverdb.example.com"

        monkeypatch.setenv("GREENWAVE_URL", "http://waiverdb.example.com")
        clear_settings_cache()
        refused = client.post(
            "/api/admin/settings/greenwave_url/persist", headers=_admin_headers()
        )
        assert refused.status_code == 400
        assert "GREENWAVE_URL" in refused.json()["detail"]
    finally:
        monkeypatch.delenv("GREENWAVE_URL", raising=False)
        clear_settings_cache()


def test_greenwave_none_mode_accepts_loopback_http_and_refuses_remote_http(
    client, monkeypatch
):
    """Loopback http:// is accepted only in none mode; remote http:// is refused."""
    switch = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"greenwave_auth_mode": "none"}},
    )
    assert switch.status_code == 200, switch.text

    try:
        for loopback in ("http://127.0.0.1:8899", "http://localhost:8080"):
            monkeypatch.setenv("GREENWAVE_URL", loopback)
            clear_settings_cache()
            promoted = client.post(
                "/api/admin/settings/greenwave_url/persist",
                headers=_admin_headers(),
            )
            assert promoted.status_code == 200, (loopback, promoted.text)

            for mode in ("bearer", "sso"):
                refused_cred = client.put(
                    "/api/admin/settings",
                    headers=_admin_headers(),
                    json={
                        "settings": {
                            "greenwave_auth_mode": mode,
                            "greenwave_url": loopback,
                        }
                    },
                )
                assert refused_cred.status_code == 400, (mode, loopback)
                assert "GREENWAVE_URL" in refused_cred.json()["detail"]

        monkeypatch.setenv("GREENWAVE_URL", "http://waiverdb.example.com")
        clear_settings_cache()
        refused_remote = client.post(
            "/api/admin/settings/greenwave_url/persist",
            headers=_admin_headers(),
        )
        assert refused_remote.status_code == 400
        assert "GREENWAVE_URL" in refused_remote.json()["detail"]
    finally:
        monkeypatch.delenv("GREENWAVE_URL", raising=False)
        clear_settings_cache()


def test_persist_names_the_setting_a_cross_field_refusal_came_from(client, monkeypatch):
    """A refusal caused by another setting says so, and names it.

    The cross-field rules judge the merged effective configuration, so
    persisting one key can be blocked by a value the admin did not touch (an
    http GREENWAVE_URL in the environment while the DB mode is bearer). The
    message has to attribute that to the configuration — not to the value being
    promoted — or a one-key env→DB migration looks like the wrong field failed.
    """
    put = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"greenwave_auth_mode": "bearer"}},
    )
    assert put.status_code == 200, put.text
    try:
        monkeypatch.setenv("GREENWAVE_URL", "http://waiverdb.example.com")
        monkeypatch.setenv("GREENWAVE_API_TOKEN", "fake-placeholder-token")  # notsecret
        clear_settings_cache()
        refused = client.post(
            "/api/admin/settings/greenwave_api_token/persist",
            headers=_admin_headers(),
        )
        assert refused.status_code == 400
        detail = refused.json()["detail"]
        # The offending setting is still named, and the blame is attributed.
        assert "GREENWAVE_URL" in detail
        assert "rejected by the current effective configuration" in detail
    finally:
        monkeypatch.delenv("GREENWAVE_URL", raising=False)
        monkeypatch.delenv("GREENWAVE_API_TOKEN", raising=False)
        clear_settings_cache()


def test_write_paths_refuse_a_token_the_transport_cannot_send(client, monkeypatch):
    """A bearer token that cannot be a header is refused on every write path.

    The scheme rule is enforced at save time so a stored configuration can
    never guarantee a refusal on every push; the token-shape rule joins it
    (PUT here, the env→DB promotion below).
    """
    put = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "greenwave_auth_mode": "bearer",
                "greenwave_api_token": "fake-placeholder\nvalue",  # notsecret
            }
        },
    )
    assert put.status_code == 400, put.text
    assert "GREENWAVE_API_TOKEN" in put.json()["detail"]

    # The mode has to exist before the promotion is judged: with no mode the
    # exporter is disabled and the token is inert (the same reason an
    # incomplete mode is storable at all).
    mode = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"greenwave_auth_mode": "bearer"}},
    )
    assert mode.status_code == 200, mode.text
    monkeypatch.setenv("GREENWAVE_API_TOKEN", "fake-placeholder\nvalue")  # notsecret
    clear_settings_cache()
    try:
        promoted = client.post(
            "/api/admin/settings/greenwave_api_token/persist",
            headers=_admin_headers(),
        )
    finally:
        monkeypatch.delenv("GREENWAVE_API_TOKEN", raising=False)
        clear_settings_cache()
    assert promoted.status_code == 400, promoted.text
    assert "GREENWAVE_API_TOKEN" in promoted.json()["detail"]


def test_padded_bearer_tokens_are_stripped_rather_than_refused(client, monkeypatch):
    """Padding is a paste artefact, not a broken token.

    Settings strips secret fields, so the write path judges — and stores — the
    stripped value. Refusing ``"  fake-placeholder-token  "`` would reject a
    token the push would have sent just fine, and it is the wrapped token in a
    copied env value (``"fake-placeholder-env\\n"``) that makes this bite in
    practice.
    """
    put = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "greenwave_auth_mode": "bearer",
                "greenwave_api_token": "  fake-placeholder-token  ",  # notsecret
            }
        },
    )
    assert put.status_code == 200, put.text
    written = get_settings().greenwave_api_token
    assert written is not None
    assert written.get_secret_value() == "fake-placeholder-token"

    monkeypatch.setenv("GREENWAVE_API_TOKEN", "fake-placeholder-env\n")  # notsecret
    clear_settings_cache()
    try:
        promoted = client.post(
            "/api/admin/settings/greenwave_api_token/persist",
            headers=_admin_headers(),
        )
    finally:
        monkeypatch.delenv("GREENWAVE_API_TOKEN", raising=False)
        clear_settings_cache()
    assert promoted.status_code == 200, promoted.text
    # Read it back without the env var, so this proves what the DB stored.
    promoted_value = get_settings().greenwave_api_token
    assert promoted_value is not None
    assert promoted_value.get_secret_value() == "fake-placeholder-env"


@pytest.mark.parametrize("mode", ["none", "basic"])
def test_token_punctuation_is_accepted_and_internal_whitespace_is_not(client, mode):
    """The shape rule is not a bearer-mode rule.

    Punctuation is left to the token issuer (a JWT is dots, ``+`` and ``/``),
    but a token saved while the mode is inert outlives the save, so internal
    whitespace is refused in every mode — the push would mangle it later.
    """
    switch = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"greenwave_auth_mode": mode}},
    )
    assert switch.status_code == 200, switch.text

    accepted = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "greenwave_api_token": "fake.placeholder+a/b=",  # notsecret
            }
        },
    )
    assert accepted.status_code == 200, accepted.text

    refused = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "greenwave_api_token": "fake placeholder",  # notsecret
            }
        },
    )
    assert refused.status_code == 400, refused.text
    assert "cannot be sent in an HTTP header" in refused.json()["detail"]


def test_a_mode_switch_stays_savable_with_an_unusable_token_in_place(
    client, monkeypatch
):
    """A mode switch must not be blocked by a token it does not write.

    The UI renders a mode's fields only once that mode is saved, so refusing
    the switch would lock the admin out of the very field that fixes the token.
    The exporter stays disabled meanwhile (`greenwave_enabled`), and the
    connection test names the setting.
    """
    monkeypatch.setenv("GREENWAVE_API_TOKEN", "fake-placeholder\nvalue")  # notsecret
    monkeypatch.setenv("GREENWAVE_URL", "https://waiverdb.example.com")
    clear_settings_cache()
    try:
        response = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"greenwave_auth_mode": "bearer"}},
        )
        assert response.status_code == 200, response.text
        # Stored and inert: not advertised as a usable exporter.
        assert get_settings().greenwave_auth_mode == "bearer"
        assert get_settings().greenwave_enabled is False
    finally:
        monkeypatch.delenv("GREENWAVE_API_TOKEN", raising=False)
        monkeypatch.delenv("GREENWAVE_URL", raising=False)
        clear_settings_cache()


def test_switching_to_oidc_is_not_blocked_by_an_inherited_http_token_url(
    client, monkeypatch
):
    """An inherited http token endpoint must not lock the admin out of oidc.

    ``greenwave_oidc_token_url`` only renders in oidc mode, so refusing the
    switch would leave the admin unable to reach the field that fixes the
    URL. The inherited value stays inert until oidc is actually in effect;
    writing it directly is still refused, which is the moment the scheme
    rule has to fire.
    """
    monkeypatch.setenv("GREENWAVE_URL", "https://waiverdb.example.com")
    monkeypatch.setenv("GREENWAVE_OIDC_TOKEN_URL", "http://sso.example.com/token")
    clear_settings_cache()
    try:
        switched = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"greenwave_auth_mode": "oidc"}},
        )
        assert switched.status_code == 200, switched.text
        assert get_settings().greenwave_auth_mode == "oidc"

        written = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={
                "settings": {"greenwave_oidc_token_url": "http://sso.example.com/token"}
            },
        )
        assert written.status_code == 400, written.text
        assert "GREENWAVE_OIDC_TOKEN_URL" in written.json()["detail"]
    finally:
        monkeypatch.delenv("GREENWAVE_URL", raising=False)
        monkeypatch.delenv("GREENWAVE_OIDC_TOKEN_URL", raising=False)
        clear_settings_cache()


def test_inactive_http_urls_do_not_disable_or_block_greenwave(client, monkeypatch):
    """An http URL no mode uses is inert: it disables and blocks nothing.

    In bearer mode the OIDC token endpoint is never called, so an inherited
    http:// token URL may neither disable an otherwise complete exporter nor
    veto an unrelated auth save.
    """
    monkeypatch.setenv("GREENWAVE_URL", "https://waiverdb.example.com")
    monkeypatch.setenv("GREENWAVE_OIDC_TOKEN_URL", "http://sso.example.com/token")
    clear_settings_cache()
    try:
        saved = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={
                "settings": {
                    "greenwave_auth_mode": "bearer",
                    "greenwave_api_token": "fake-placeholder-token-1",  # notsecret  # pragma: allowlist secret
                }
            },
        )
        assert saved.status_code == 200, saved.text
        settings = get_settings()
        assert settings.greenwave_auth_mode == "bearer"
        assert settings.greenwave_enabled is True

        # An unrelated auth save is not vetoed by the inherited http value.
        again = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={
                "settings": {
                    "greenwave_api_token": "fake-placeholder-token-2",  # notsecret  # pragma: allowlist secret
                }
            },
        )
        assert again.status_code == 200, again.text
    finally:
        monkeypatch.delenv("GREENWAVE_URL", raising=False)
        monkeypatch.delenv("GREENWAVE_OIDC_TOKEN_URL", raising=False)
        clear_settings_cache()


# --- ADMIN_KEY stays a server-only bootstrap secret (#347 review) ---


def test_admin_key_is_rejected_by_every_write_path(client):
    put = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"admin_key": "runtime-set-key"}},  # pragma: allowlist secret
    )
    assert put.status_code == 400
    assert "Server-only setting" in put.json()["detail"]
    persist = client.post(
        "/api/admin/settings/admin_key/persist", headers=_admin_headers()
    )
    assert persist.status_code == 400
    assert "Server-only setting" in persist.json()["detail"]
    reset = client.delete("/api/admin/settings/admin_key", headers=_admin_headers())
    assert reset.status_code == 400
    assert "Server-only setting" in reset.json()["detail"]
    # Read-only env usage keeps working: the fixture authenticates every
    # request above with the env-sourced ADMIN_KEY itself.
    assert (
        client.get("/api/admin/settings", headers=_admin_headers()).status_code == 200
    )


# --- Unvalidated sidecar host/port cannot brick startup (#347 review) ---


def test_sidecar_port_and_host_validation_on_save(client):
    for bad_port in ("not-a-port", "0", "-1", "65536", "99999"):
        response = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"sidecar_port": bad_port}},
        )
        assert response.status_code == 400, bad_port
        assert "sidecar_port" in response.json()["detail"]
    # A specific non-loopback bind would break the entrypoint's loopback
    # health probe on every restart — rejected outright. Only empty,
    # 0.0.0.0, and 127.0.0.1 are accepted (#347 r4): the probe is a fixed
    # IPv4 call to 127.0.0.1, so every other loopback spelling (::1,
    # 127.0.0.2, localhost, ::) can bind an address it never reaches.
    for bad_host in (
        "10.0.0.5",
        "sidecar.example.com",
        "::1",
        "::",
        "127.0.0.2",
        "127.1.2.3",
        "localhost",
    ):
        response = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"sidecar_host": bad_host}},
        )
        assert response.status_code == 400, bad_host
        assert "sidecar_host" in response.json()["detail"]
        assert "127.0.0.1" in response.json()["detail"]
    # The exact probe address and the wildcard stay saveable; the deployment
    # default ("") is NOT — an empty override is rejected (see
    # test_empty_sidecar_host_rejected); Reset falls back to the env default.
    for host in ("127.0.0.1", "0.0.0.0"):
        response = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"sidecar_host": host}},
        )
        assert response.status_code == 200, host
    good_port = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"sidecar_port": "9200"}},
    )
    assert good_port.status_code == 200


# --- Shared log-level validation reaches the persist path (#347 review) ---


def test_persist_rejects_invalid_log_level(client, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    response = client.post(
        "/api/admin/settings/log_level/persist", headers=_admin_headers()
    )
    assert response.status_code == 400
    assert "log_level" in response.json()["detail"]
    assert "DEBUG" in response.json()["detail"]
    monkeypatch.setenv("LOG_LEVEL", "debug")
    ok = client.post("/api/admin/settings/log_level/persist", headers=_admin_headers())
    assert ok.status_code == 200


def test_persist_applies_ambient_provider_validation(client, monkeypatch):
    """An env AMBIENT_AUTH_PROVIDERS gets the PUT/import rules (#378)."""

    async def _known():
        return {"google-vertex-claude": "google-vertex-claude"}

    monkeypatch.setattr(main, "_live_provider_spellings", _known)
    # The deployment-credential rule itself is covered in test_main; here it
    # only has to reach the persist path, so pin it as satisfied.
    monkeypatch.setattr(
        main,
        "_deployment_authenticated_provider_ids",
        AsyncMock(return_value=frozenset({"google-vertex-claude"})),
    )
    monkeypatch.setenv("AMBIENT_AUTH_PROVIDERS", "google-vertex-claud")
    response = client.post(
        "/api/admin/settings/ambient_auth_providers/persist",
        headers=_admin_headers(),
    )
    assert response.status_code == 400
    assert (
        "Unknown provider id(s) in AMBIENT_AUTH_PROVIDERS" in response.json()["detail"]
    )
    # Nothing was promoted, so the env typo is not a DB override.
    item = next(
        s
        for s in client.get("/api/admin/settings", headers=_admin_headers()).json()
        if s["key"] == "ambient_auth_providers"
    )
    assert item["source"] == "env"

    # A valid value is promoted in the registered spelling, not the env's.
    monkeypatch.setenv("AMBIENT_AUTH_PROVIDERS", "Google-Vertex-Claude")
    ok = client.post(
        "/api/admin/settings/ambient_auth_providers/persist",
        headers=_admin_headers(),
    )
    assert ok.status_code == 200, ok.json()
    assert get_settings().ambient_auth_providers == "google-vertex-claude"
    item = next(
        s
        for s in client.get("/api/admin/settings", headers=_admin_headers()).json()
        if s["key"] == "ambient_auth_providers"
    )
    assert (item["value"], item["source"]) == (
        "google-vertex-claude",
        "db",
    )


# --- Persist resolves env values from dotenv too (#347 review) ---


def test_persist_reads_dotenv_value(client, monkeypatch, tmp_path):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    (tmp_path / ".env").write_text("SMTP_HOST=smtp.dotenv.example.com\n")
    monkeypatch.chdir(tmp_path)
    response = client.post(
        "/api/admin/settings/smtp_host/persist", headers=_admin_headers()
    )
    assert response.status_code == 200
    assert get_settings().smtp_host == "smtp.dotenv.example.com"


def test_persist_reports_no_env_value_when_only_db_override_exists(client):
    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"smtp_host": "smtp.db.example.com"}},
    )
    assert saved.status_code == 200
    # The effective value comes from the DB override — there is no env value
    # to persist, and the DB's own value must not be re-persisted as "env".
    response = client.post(
        "/api/admin/settings/smtp_host/persist", headers=_admin_headers()
    )
    assert response.status_code == 400
    assert "no env value" in response.json()["detail"]


# --- Metadata source/flags contract (#347 review) ---


def test_dotenv_sourced_setting_is_labeled_env_and_persistable(
    client, monkeypatch, tmp_path
):
    """A dotenv-only value resolves like Settings does — source env, not default.

    The persist endpoint can promote it (DotEnvSettingsSource), so the
    metadata must label it env for the UI to offer Save to DB.
    """
    monkeypatch.delenv("SMTP_HOST", raising=False)
    (tmp_path / ".env").write_text("SMTP_HOST=smtp.metadata.example.com\n")
    monkeypatch.chdir(tmp_path)
    clear_settings_cache()
    try:
        by_key = {
            item["key"]: item
            for item in client.get(
                "/api/admin/settings", headers=_admin_headers()
            ).json()
        }
        assert by_key["smtp_host"]["source"] == "env"
        assert by_key["smtp_host"]["value"] == "smtp.metadata.example.com"
        promoted = client.post(
            "/api/admin/settings/smtp_host/persist", headers=_admin_headers()
        )
        assert promoted.status_code == 200
    finally:
        clear_settings_cache()


def test_metadata_flags_persistability(client):
    """server_only/derived settings are marked so the UI can hide Save to DB."""
    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    # ADMIN_KEY: Settings field, but every write path rejects it.
    assert by_key["admin_key"]["server_only"] is True
    assert by_key["admin_key"]["persistable"] is False
    assert by_key["admin_key"]["derived"] is False
    # SIDECAR_URL is derived from sidecar_port — never persistable.
    assert by_key["sidecar_url"]["derived"] is True
    assert by_key["sidecar_url"]["persistable"] is False
    assert by_key["sidecar_url"]["server_only"] is False
    # Regular settings stay persistable.
    assert by_key["smtp_host"]["persistable"] is True
    assert by_key["smtp_host"]["server_only"] is False
    assert by_key["smtp_host"]["derived"] is False


def test_persist_rejects_derived_sidecar_url(client, monkeypatch):
    """The entrypoint exports the DERIVED SIDECAR_URL — persisting it would
    pin an explicit URL that beats the port derivation after a later
    sidecar_port change."""
    monkeypatch.setenv("SIDECAR_URL", "http://127.0.0.1:9200")
    response = client.post(
        "/api/admin/settings/sidecar_url/persist", headers=_admin_headers()
    )
    assert response.status_code == 400
    assert "derived from sidecar_port" in response.json()["detail"]
    assert "persist sidecar_port instead" in response.json()["detail"]


# --- session_ttl_hours bounds (#347 review) ---


def test_session_ttl_bounds_on_save(client):
    for bad in ("0", "-1", "87601", "999999999"):
        response = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"session_ttl_hours": bad}},
        )
        assert response.status_code == 400, bad
        assert "session_ttl_hours" in response.json()["detail"]
    for good in ("1", "720", "87600"):
        response = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"session_ttl_hours": good}},
        )
        assert response.status_code == 200, good


def test_session_ttl_out_of_range_env_is_clamped(monkeypatch):
    monkeypatch.setenv("SESSION_TTL_HOURS", "999999999")
    clear_settings_cache()
    try:
        # Settings() never fails app-wide; the env value is clamped into
        # the field's 1-87600 range instead of overflowing datetime math.
        assert get_settings().session_ttl_hours == 87600
    finally:
        monkeypatch.delenv("SESSION_TTL_HOURS")
        clear_settings_cache()


# --- Malformed SMTP_PORT no longer bricks Settings() (#347 review) ---


def test_smtp_port_invalid_env_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("SMTP_PORT", "not-a-port")
    clear_settings_cache()
    try:
        assert get_settings().smtp_port == 587
    finally:
        monkeypatch.delenv("SMTP_PORT")
        clear_settings_cache()


def test_smtp_port_zero_env_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("SMTP_PORT", "0")
    clear_settings_cache()
    try:
        assert get_settings().smtp_port == 587
    finally:
        monkeypatch.delenv("SMTP_PORT")
        clear_settings_cache()


def test_send_email_alert_never_raises_when_settings_fail(monkeypatch):
    def boom():
        raise RuntimeError("settings store unavailable")

    monkeypatch.setattr("rootcoz.config.get_settings", boom)
    assert monitoring.send_email_alert("subject", "body") is False


# --- SIDECAR_PORT override reaches the Python client (#347 review) ---


def test_derive_sidecar_url_from_port(monkeypatch):
    monkeypatch.delenv("SIDECAR_URL", raising=False)
    monkeypatch.delenv("SIDECAR_PORT", raising=False)
    main._derive_sidecar_url_from_port()
    assert "SIDECAR_URL" not in os.environ  # default port: no-op

    monkeypatch.setenv("SIDECAR_PORT", "9200")
    main._derive_sidecar_url_from_port()
    assert os.environ["SIDECAR_URL"] == "http://127.0.0.1:9200"

    # An explicitly configured URL always wins.
    monkeypatch.setenv("SIDECAR_URL", "http://sidecar.example.com:9300")
    main._derive_sidecar_url_from_port()
    assert os.environ["SIDECAR_URL"] == "http://sidecar.example.com:9300"


# --- The built-in health monitor (#464) ---


HEALTH_MONITOR_SETTINGS = (
    "enable_health_monitor",
    "health_monitor_interval_seconds",
    "health_alert_unhealthy_seconds",
    "health_alert_error_rate_percent",
    "health_alert_error_rate_seconds",
    "health_alert_stuck_analysis_seconds",
)


def test_health_monitor_settings_are_registered_runtime_applied(client):
    """Six rows in Notifications, hidden from the defaults payload, no restart."""
    for key in HEALTH_MONITOR_SETTINGS:
        assert key in settings_registry.SETTINGS_CATEGORIES["Notifications"], key
        assert key in settings_registry.DEFAULTS_HIDDEN_SETTINGS, key
        # Applied by the monitor's own settings poll: a restart is not required.
        assert key not in settings_registry.RESTART_REQUIRED_SETTINGS, key
        assert key not in settings_registry.SENSITIVE_SETTINGS, key
        assert key in settings_registry.FIELD_TO_CATEGORY, key
        label = settings_registry.setting_label(key)
        assert label and label != key, key

    response = client.get("/api/admin/settings", headers=_admin_headers())
    by_key = {item["key"]: item for item in response.json()}
    for key in HEALTH_MONITOR_SETTINGS:
        assert by_key[key]["category"] == "Notifications", key
        assert by_key[key]["restart_required"] is False, key

    # The endpoint's wrapper is required: a bare body is a 400, not a save.
    assert (
        client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"health_monitor_interval_seconds": "2"},
        ).status_code
        == 400
    )

    # Below the ge=5 floor: a 400 naming the bound, never a silent clamp.
    too_fast = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"health_monitor_interval_seconds": "2"}},
    )
    assert too_fast.status_code == 400
    assert "5" in too_fast.json()["detail"]

    # Above 100 percent is not a share.
    assert (
        client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"health_alert_error_rate_percent": "101"}},
        ).status_code
        == 400
    )

    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "enable_health_monitor": "true",
                "health_monitor_interval_seconds": "30",
            }
        },
    )
    assert saved.status_code == 200
    clear_settings_cache()
    fresh = get_settings()
    assert fresh.enable_health_monitor is True
    assert fresh.health_monitor_interval_seconds == 30


# --- results retention (#455) ----------------------------------------------


def test_results_retention_settings_metadata(client):
    response = client.get("/api/admin/settings", headers=_admin_headers())
    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()}
    for key in ("results_retention_days", "results_max_rows"):
        assert by_key[key]["category"] == "Data & retention", key
        assert by_key[key]["default"] == "0", key
        assert by_key[key]["sensitive"] is False, key
        assert by_key[key]["restart_required"] is False, key
        assert by_key[key]["server_only"] is False, key
    assert by_key["results_retention_days"]["env_var"] == "RESULTS_RETENTION_DAYS"
    assert by_key["results_max_rows"]["env_var"] == "RESULTS_MAX_ROWS"
    # Rows and files pruned by the same pass share one tab (#585).


def test_results_retention_write_path_bounds(client):
    negative = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"results_retention_days": -1}},
    )
    assert negative.status_code == 400
    assert "results_retention_days: must be >= 0" in negative.json()["detail"]

    too_many_days = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"results_retention_days": RESULTS_RETENTION_DAYS_MAX + 1}},
    )
    assert too_many_days.status_code == 400
    assert (
        f"results_retention_days: must be <= {RESULTS_RETENTION_DAYS_MAX}"
        in too_many_days.json()["detail"]
    )

    # One past SQLite's signed INTEGER would look legal and then never bind.
    too_many_rows = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"results_max_rows": SQLITE_INT_MAX + 1}},
    )
    assert too_many_rows.status_code == 400
    assert (
        f"results_max_rows: must be <= {SQLITE_INT_MAX}"
        in too_many_rows.json()["detail"]
    )


def test_results_retention_setting_round_trips(client):
    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"results_retention_days": 30}},
    )
    assert saved.status_code == 200
    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    assert by_key["results_retention_days"]["value"] == "30"
    assert by_key["results_retention_days"]["source"] == "db"

    reset = client.delete(
        "/api/admin/settings/results_retention_days", headers=_admin_headers()
    )
    assert reset.status_code == 200
    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    assert by_key["results_retention_days"]["value"] == "0"


def test_results_retention_bounds_are_single_sourced():
    """The field, the route and the CLI all take their bounds from ``config``."""
    field = Settings.model_fields["results_retention_days"]
    limits = {meta.le for meta in field.metadata if hasattr(meta, "le")}
    assert RESULTS_RETENTION_DAYS_MAX in limits
    rows_field = Settings.model_fields["results_max_rows"]
    row_limits = {meta.le for meta in rows_field.metadata if hasattr(meta, "le")}
    assert SQLITE_INT_MAX in row_limits
    assert storage.SQLITE_INT_MAX is SQLITE_INT_MAX


# --- the analysis concurrency cap (#544) -----------------------------------


def test_max_concurrent_analyses_metadata(client):
    """T16: one Analysis-category integer, env-backed and runtime-applied."""
    response = client.get("/api/admin/settings", headers=_admin_headers())
    assert response.status_code == 200
    item = {row["key"]: row for row in response.json()}["max_concurrent_analyses"]

    assert item["category"] == "Analysis"
    assert item["default"] == "10"
    assert item["type"] == "integer"
    assert item["sensitive"] is False
    assert item["restart_required"] is False
    assert item["server_only"] is False
    assert item["env_var"] == "MAX_CONCURRENT_ANALYSES"
    assert item["label"] == "Max concurrent analyses"
    # Beside the concurrency limits it belongs with, not on a page of its own.
    assert (
        "max_concurrent_analyses" in settings_registry.SETTINGS_CATEGORIES["Analysis"]
    )


def test_max_concurrent_analyses_rejects_zero_and_applies_a_db_override(client):
    refused = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"max_concurrent_analyses": 0}},
    )
    assert refused.status_code == 400
    assert "max_concurrent_analyses: must be > 0" in refused.json()["detail"]

    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"max_concurrent_analyses": 3}},
    )
    assert saved.status_code == 200, saved.text
    clear_settings_cache()
    assert get_settings().max_concurrent_analyses == 3


def test_max_concurrent_analyses_change_is_audited_once(client):
    """T16b: the successful PUT is audited; the refused one is not."""
    import asyncio

    assert (
        client.get("/api/admin/settings", headers=_admin_headers()).status_code == 200
    )

    refused = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"max_concurrent_analyses": 0}},
    )
    assert refused.status_code == 400
    accepted = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"max_concurrent_analyses": 2}},
    )
    assert accepted.status_code == 200, accepted.text

    events = asyncio.run(storage.list_audit_events(action="settings.update"))["events"]
    assert len(events) == 1
    assert events[0]["details"]["changed_keys"] == ["max_concurrent_analyses"]
    assert events[0]["target_type"] == "setting"


def test_queue_is_an_advertised_sparse_field(client):
    """T16c: the CLI can select it, so it must be in the allowlist."""
    from rootcoz.result_fields import RESULT_FIELD_PATHS

    response = client.get("/api/results/fields", headers=_admin_headers())
    assert response.status_code == 200
    assert "queue" in response.json()["fields"]
    assert "queue" in RESULT_FIELD_PATHS


def test_repo_clone_timeout_is_a_repos_setting(client):
    """Registered, default 900, env-supplied, and 0 (no deadline at all) is refused."""
    assert (
        "repo_clone_timeout_seconds"
        in settings_registry.SETTINGS_CATEGORIES["Repos & workspace"]
    )
    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    row = by_key["repo_clone_timeout_seconds"]
    assert (row["category"], row["default"], row["env_var"]) == (
        "Repos & workspace",
        "900",
        "REPO_CLONE_TIMEOUT_SECONDS",
    )
    assert (row["restart_required"], row["sensitive"]) == (False, False)
    assert "Known limit" not in row["description"]
    assert "by-id fetch and clone run in their own process group" in row["description"]

    rejected = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"repo_clone_timeout_seconds": 0}},
    )
    assert rejected.status_code == 400

    clear_settings_cache()
    assert get_settings().repo_clone_timeout_seconds == 900


# --- chat clone depth (#547) ---


def test_analysis_clone_depth_is_a_repos_setting(client, monkeypatch):
    """Registered in Repos & workspace, default 1, env default, DB override wins, >= 1 enforced."""
    assert (
        "analysis_clone_depth"
        in settings_registry.SETTINGS_CATEGORIES["Repos & workspace"]
    )
    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    row = by_key["analysis_clone_depth"]
    assert (row["category"], row["default"], row["env_var"]) == (
        "Repos & workspace",
        "1",
        "ANALYSIS_CLONE_DEPTH",
    )
    assert (row["restart_required"], row["sensitive"]) == (False, False)

    rejected = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"analysis_clone_depth": 0}},
    )
    assert rejected.status_code == 400

    boolean = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"analysis_clone_depth": True}},
    )
    assert boolean.status_code == 400
    clear_settings_cache()
    assert get_settings().analysis_clone_depth == 1

    monkeypatch.setenv("ANALYSIS_CLONE_DEPTH", "4")
    clear_settings_cache()
    assert get_settings().analysis_clone_depth == 4
    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"analysis_clone_depth": "2"}},
    )
    assert saved.status_code == 200
    clear_settings_cache()
    assert get_settings().analysis_clone_depth == 2


def test_chat_clone_depth_is_a_repos_setting(client, monkeypatch):
    """Registered, default 1, env-supplied default, DB override wins, ≥ 1 enforced."""
    assert (
        "chat_clone_depth" in settings_registry.SETTINGS_CATEGORIES["Repos & workspace"]
    )
    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    row = by_key["chat_clone_depth"]
    assert (row["category"], row["default"], row["env_var"]) == (
        "Repos & workspace",
        "1",
        "CHAT_CLONE_DEPTH",
    )
    assert (row["restart_required"], row["sensitive"]) == (False, False)

    # 0 commits is not a clone. The bound is named, never applied silently.
    rejected = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"chat_clone_depth": 0}},
    )
    assert rejected.status_code == 400

    # A JSON boolean is not a depth: int(True) passes the bound, and "True"
    # persisted would fail the merged-settings build and drop every DB override.
    boolean = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"chat_clone_depth": True}},
    )
    assert boolean.status_code == 400
    clear_settings_cache()
    assert get_settings().chat_clone_depth == 1

    monkeypatch.setenv("CHAT_CLONE_DEPTH", "4")
    clear_settings_cache()
    assert get_settings().chat_clone_depth == 4
    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"chat_clone_depth": "2"}},
    )
    assert saved.status_code == 200
    clear_settings_cache()
    assert get_settings().chat_clone_depth == 2


def test_boolean_is_refused_for_any_integer_setting(client):
    """The guard is in the shared integer validator, not on ``chat_clone_depth``.

    ``int(True)`` passes every bound, and the save path persisted ``"True"``,
    which made ``_build_settings`` fall back and drop *every* DB override — so
    the rejection must be key-agnostic, must store nothing, and a saved integer
    must leave the other overrides in effect.
    """
    clear_settings_cache()
    baseline = get_settings()
    for key in (
        "chat_clone_depth",
        "max_concurrent_repo_clones",
        "results_retention_days",
        "max_concurrent_ai_calls",
        "session_ttl_hours",
    ):
        refused = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {key: True}},
        )
        assert refused.status_code == 400, key
        assert not db_setting_is_set(key), key
        clear_settings_cache()
        assert getattr(get_settings(), key) == getattr(baseline, key), key

    # Through the save path, not the cache: that is where the bug wrote "True".
    for key, value in (("chat_clone_depth", 2), ("results_retention_days", 45)):
        saved = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {key: value}},
        )
        assert saved.status_code == 200, key
    clear_settings_cache()
    merged = get_settings()
    assert (merged.chat_clone_depth, merged.results_retention_days) == (2, 45)


def test_feedback_repo_url_is_a_github_setting_with_blank_coercion_and_userinfo_strip(
    client, monkeypatch
):
    """Registered under GitHub issues, defaults to upstream repo, blank coerces, userinfo stripped."""
    assert "feedback_repo_url" in settings_registry.SETTINGS_CATEGORIES["GitHub issues"]
    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    row = by_key["feedback_repo_url"]
    assert (row["category"], row["default"], row["env_var"]) == (
        "GitHub issues",
        "https://github.com/myk-org/rootcoz",
        "FEEDBACK_REPO_URL",
    )
    assert (row["restart_required"], row["sensitive"], row["server_only"]) == (
        False,
        False,
        False,
    )

    monkeypatch.setenv("FEEDBACK_REPO_URL", "   ")
    clear_settings_cache()
    assert get_settings().feedback_repo_url == "https://github.com/myk-org/rootcoz"

    monkeypatch.setenv(
        "FEEDBACK_REPO_URL",
        "https://user:secret_tok@github.com/acme/feedback",  # pragma: allowlist secret
    )
    clear_settings_cache()
    defaults = client.get("/api/default-server-settings", headers=_admin_headers())
    assert defaults.status_code == 200
    assert defaults.json()["feedback_repo_url"] == "https://github.com/acme/feedback"
    assert "secret_tok" not in defaults.text

    # Round-trip blank and whitespace DB overrides: both persist and display the
    # normalized default URL in Server Settings rather than a blank string.
    for blank in ("", "   "):
        saved = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"feedback_repo_url": blank}},
        )
        assert saved.status_code == 200
        clear_settings_cache()
        assert get_settings().feedback_repo_url == "https://github.com/myk-org/rootcoz"
        round_trip = {
            item["key"]: item
            for item in client.get(
                "/api/admin/settings", headers=_admin_headers()
            ).json()
        }["feedback_repo_url"]
        assert round_trip["source"] == "db"
        assert round_trip["value"] == "https://github.com/myk-org/rootcoz"


# --- Sidecar transcript retention (#570) -----------------------------------


def _audit_events(client, action: str) -> list[dict]:
    response = client.get(
        "/api/admin/audit", headers=_admin_headers(), params={"action": action}
    )
    assert response.status_code == 200
    return response.json()["events"]


def test_sidecar_transcript_retention_metadata_and_defaults_exclusion(client):
    response = client.get("/api/admin/settings", headers=_admin_headers())
    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()}
    for key, env_var in (
        ("pi_sidecar_transcripts_max_age_days", "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS"),
        ("pi_sidecar_transcripts_max_size_mb", "PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB"),
    ):
        item = by_key[key]
        assert item["category"] == "Data & retention", key
        assert item["type"] == "integer", key
        assert item["default"] == "0", key
        assert item["restart_required"] is True, key
        assert item["sensitive"] is False, key
        assert item["server_only"] is False, key
        assert item["derived"] is False, key
        assert item["persistable"] is True, key
        assert "0 disables" in item["description"], key
        assert "Restart required" in item["description"], key
        # The env var lives in the label tooltip, never in permanent row text.
        assert env_var not in item["description"], key
        assert item["env_var"] == env_var, key
        assert item["label"] == settings_registry.humanize_setting_key(key), key

    defaults = client.get("/api/default-server-settings", headers=_admin_headers())
    assert defaults.status_code == 200
    payload = defaults.json()
    assert "pi_sidecar_transcripts_max_age_days" not in payload
    assert "pi_sidecar_transcripts_max_size_mb" not in payload


def test_sidecar_transcript_retention_validation_bridge_and_audit(
    client, bridge, monkeypatch
):
    before = len(_audit_events(client, "settings.update"))
    for payload in (
        {"pi_sidecar_transcripts_max_age_days": -1},
        {"pi_sidecar_transcripts_max_age_days": SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS + 1},
        {"pi_sidecar_transcripts_max_size_mb": SIDECAR_TRANSCRIPTS_MAX_SIZE_MB + 1},
        {"pi_sidecar_transcripts_max_age_days": True},
        {"pi_sidecar_transcripts_max_age_days": "1.5"},
        # A JSON float truncates past the manual bound check and lands on the
        # validator fallback 0 — persisting that would disable pruning.
        {"pi_sidecar_transcripts_max_age_days": 1.5},
        {"pi_sidecar_transcripts_max_size_mb": 1500.5},
        {"pi_sidecar_transcripts_max_age_days": "abc"},
        {"pi_sidecar_transcripts_max_age_days": ""},
    ):
        refused = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": payload},
        )
        assert refused.status_code == 400, payload
        assert not db_setting_is_set(next(iter(payload))), payload
    # A refusal never writes the bridge assignment nor an audit row.
    assert not bridge.exists() or "PI_SIDECAR_TRANSCRIPTS_MAX" not in bridge.read_text()
    assert len(_audit_events(client, "settings.update")) == before

    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "pi_sidecar_transcripts_max_age_days": 14,
                "pi_sidecar_transcripts_max_size_mb": " 256 ",
            }
        },
    )
    assert saved.status_code == 200, saved.text
    content = bridge.read_text()
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS=14" in content
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB=256" in content
    update_event = _audit_events(client, "settings.update")[0]
    assert set(update_event["details"]["changed_keys"]) == {
        "pi_sidecar_transcripts_max_age_days",
        "pi_sidecar_transcripts_max_size_mb",
    }
    assert update_event["details"]["redacted_keys"] == []

    # A whole JSON float is the integer the admin meant, never the "30.0"
    # string the validator cannot parse (which would read as 0 = disabled).
    whole_float = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"pi_sidecar_transcripts_max_size_mb": 30.0}},
    )
    assert whole_float.status_code == 200, whole_float.text
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB=30" in bridge.read_text()

    # 0 is a real override (disabled), not "no override".
    zeroed = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"pi_sidecar_transcripts_max_age_days": 0}},
    )
    assert zeroed.status_code == 200, zeroed.text
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS=0" in bridge.read_text()

    reset = client.delete(
        "/api/admin/settings/pi_sidecar_transcripts_max_age_days",
        headers=_admin_headers(),
    )
    assert reset.status_code == 200
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS" not in bridge.read_text()
    reset_event = _audit_events(client, "settings.reset")[0]
    assert reset_event["target_id"] == "pi_sidecar_transcripts_max_age_days"

    # A blank env line is "disabled" (the sidecar's Number("")), and reports
    # the default source so no Save to DB is offered for a value a save rejects.
    monkeypatch.setenv("PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS", "")
    clear_settings_cache()
    assert Settings().pi_sidecar_transcripts_max_age_days == 0
    metadata = client.get("/api/admin/settings", headers=_admin_headers()).json()
    by_key = {item["key"]: item for item in metadata}
    assert by_key["pi_sidecar_transcripts_max_age_days"]["source"] == "default"


def test_retention_budget_env_values_the_sidecar_accepted_do_not_block_boot(
    monkeypatch,
) -> None:
    """A pre-#570 deployment may hold ``0.5`` (the sidecar parses Number()).

    ``_build_settings()`` builds ``Settings()`` with no fallback, so anything
    that is not a whole number in range must read as 0 (disabled) instead of
    keeping the container from starting.
    """
    monkeypatch.setenv("PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS", "0.5")
    monkeypatch.setenv("PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB", "1500.5")
    clear_settings_cache()
    try:
        settings = Settings()
        assert settings.pi_sidecar_transcripts_max_age_days == 0
        assert settings.pi_sidecar_transcripts_max_size_mb == 0
        # Out of range is the same class of typo, and still boots.
        monkeypatch.setenv("PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS", str(10**9))
        clear_settings_cache()
        assert Settings().pi_sidecar_transcripts_max_age_days == 0
    finally:
        monkeypatch.delenv("PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS")
        monkeypatch.delenv("PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB")
        clear_settings_cache()


# --- Server Settings reorganisation (#585) ---------------------------------

# The agreed tab layout (#585): one source per tab — Jenkins-only settings on
# the Jenkins tab, Prow-only on Prow — no "Sources" and no "General" tab, and
# Server keeps exactly two settings.
_EXPECTED_CATEGORIES: dict[str, set[str]] = {
    "Server": {"public_base_url", "auto_push_exporters"},
    "Jenkins": {
        "jenkins_url",
        "jenkins_user",
        "jenkins_password",
        "jenkins_ssl_verify",
        "jenkins_timeout",
        "jenkins_artifacts_max_size_mb",
        "wait_for_completion",
        "poll_interval_minutes",
        "max_wait_minutes",
    },
    "Prow": {
        "prow_url",
        "gcs_bucket",
        "prow_artifacts_max_size_mb",
        "prow_artifact_max_file_size_mb",
        "prow_artifacts_max_objects",
    },
    "Analysis": {
        "ai_provider",
        "ai_model",
        "ai_call_timeout",
        "max_concurrent_ai_calls",
        "peer_ai_configs",
        "peer_analysis_max_rounds",
        "enable_free_models",
        "ambient_auth_providers",
        "active_server_providers",
        "record_transcripts",
        "enable_auto_review",
        "max_concurrent_analyses",
        "metadata_rules_file",
        "tag_facets",
        # The only setting both sources read (Jenkins and Prow).
        "get_job_artifacts",
    },
    "Jira": {
        "jira_auth_mode",
        "jira_email",
        "jira_api_token",
        "jira_cloud_url",
        "jira_cloud_ssl_verify",
        "jira_pat",
        "jira_server_url",
        "jira_server_ssl_verify",
        "jira_oauth_client_secret",
        "atlassian_oauth_cloud_id",
        "atlassian_oauth_client_id",
        "jira_atst_token",
        "jira_oauth_ssl_verify",
        "jira_site_url",
        "jira_project_key",
        "jira_max_results",
        "enable_jira",
        "enable_jira_issues",
    },
    "GitHub issues": {
        "github_token",
        "feedback_repo_url",
        "enable_github_issues",
    },
    # The three exporters share ONE tab (#183): three collapsible sections,
    # ordered alphabetically by label.
    "Results exporters": {
        "datadog_api_key",
        "datadog_app_key",
        "datadog_site",
        "datadog_service",
        "datadog_env",
        "enable_datadog",
        "dd_push_classifications",
        "dd_push_rootcoz_url",
        "dd_push_tracker_links",
        "dd_allow_unreviewed_push",
        "greenwave_auth_mode",
        "greenwave_url",
        "greenwave_api_token",
        "greenwave_oidc_token_url",
        "greenwave_oidc_client_id",
        "greenwave_oidc_client_secret",
        "greenwave_keytab_path",
        "greenwave_keytab_principal",
        "greenwave_krb5_realm",
        "greenwave_krb5_service",
        "greenwave_client_cert",
        "greenwave_client_key",
        "greenwave_ca_bundle",
        "greenwave_basic_user",
        "greenwave_basic_password",
        "greenwave_sso_audience",
        "greenwave_waivable_classifications",
        "greenwave_subject_type",
        "greenwave_tag_pattern",
        "greenwave_default_subject_identifier",
        "greenwave_default_testcase",
        "greenwave_default_product_version",
        "greenwave_default_waiver_comment",
        "greenwave_verify_ssl",
        "enable_greenwave",
        "reportportal_url",
        "reportportal_api_token",
        "reportportal_project",
        "reportportal_verify_ssl",
        "enable_reportportal",
        "rp_push_classifications",
        "rp_push_rootcoz_url",
        "rp_push_tracker_links",
        "rp_allow_unreviewed_push",
    },
    "Auth & Security": {
        "admin_key",
        "secure_cookies",
        "trust_proxy_headers",
        "require_approval",
        "admin_wait_approve_msg",
        "allowed_users",
        "default_user_role",
        "session_ttl_hours",
        "login_lockout_enabled",
        "login_lockout_threshold",
        # SSO merged into Auth & Security (#197).
        "sso_allowed_domains",
        "sso_state_ttl_seconds",
        "sso_device_code_ttl_seconds",
        "sso_device_poll_interval_seconds",
        "sso_github_client_id",
        "sso_github_client_secret",
        "sso_google_client_id",
        "sso_google_client_secret",
        "sso_openshift_api_url",
        "sso_openshift_client_id",
        "sso_openshift_client_secret",
        "sso_openshift_issuer",
        "sso_redhat_client_id",
        "sso_redhat_client_secret",
        "sso_redhat_issuer",
    },
    "Notifications": {
        "smtp_host",
        "smtp_port",
        "smtp_user",
        "smtp_password",
        "smtp_from",
        "alert_email_to",
        "slack_webhook_url",
        "enable_health_monitor",
        "health_monitor_interval_seconds",
        "health_alert_unhealthy_seconds",
        "health_alert_error_rate_percent",
        "health_alert_error_rate_seconds",
        "health_alert_stuck_analysis_seconds",
        "vapid_public_key",
        "vapid_private_key",
        "vapid_claim_email",
    },
    "Data & retention": {
        "audit_retention_days",
        "audit_max_rows",
        "audit_auth_failure_max_per_minute",
        "results_retention_days",
        "results_max_rows",
        "pi_sidecar_transcripts_max_age_days",
        "pi_sidecar_transcripts_max_size_mb",
    },
    "Repos & workspace": {
        "tests_repo_url",
        "tests_repo_token",
        "additional_repos",
        "max_concurrent_repo_clones",
        "analysis_clone_depth",
        "chat_clone_depth",
        "repo_clone_timeout_seconds",
        "max_workspace_graph_mb",
        "graft_build_timeout_seconds",
        "max_concurrent_graft_builds",
    },
    "Logging": {
        "log_level",
        "log_max_bytes",
        "log_backup_count",
        "log_min_free_bytes",
        "pi_sidecar_log_level",
    },
    "Advanced": {
        "sidecar_host",
        "sidecar_port",
        "sidecar_url",
        "node_binary",
        "pi_sidecar_transcripts_dir",
    },
}

# The fields only the selected Jira auth mode shows (#585). The shared ones
# list every mode that uses them.
_JIRA_VISIBLE_WHEN: dict[str, list[str]] = {
    "jira_email": ["basic"],
    "jira_api_token": ["basic"],
    "jira_cloud_url": ["basic"],
    "jira_cloud_ssl_verify": ["basic"],
    "jira_pat": ["pat"],
    "jira_server_url": ["pat"],
    "jira_server_ssl_verify": ["pat"],
    "jira_oauth_client_secret": ["oauth"],
    "atlassian_oauth_client_id": ["oauth"],
    "atlassian_oauth_cloud_id": ["oauth", "atst"],
    "jira_oauth_ssl_verify": ["oauth", "atst"],
    "jira_atst_token": ["atst"],
}

# Rows that stay visible whatever the auth mode is.
_JIRA_ALWAYS_VISIBLE = {
    "enable_jira",
    "enable_jira_issues",
    "jira_auth_mode",
    "jira_project_key",
    "jira_site_url",
    "jira_max_results",
}

# The fields only the selected Greenwave auth mode shows (#183). The shared
# rows below stay visible whatever the mode is.
_GREENWAVE_VISIBLE_WHEN: dict[str, list[str]] = {
    "greenwave_api_token": ["bearer"],
    "greenwave_oidc_token_url": ["oidc"],
    "greenwave_oidc_client_id": ["oidc"],
    "greenwave_oidc_client_secret": ["oidc"],
    "greenwave_keytab_path": ["kerberos"],
    "greenwave_keytab_principal": ["kerberos"],
    "greenwave_krb5_realm": ["kerberos"],
    "greenwave_krb5_service": ["kerberos"],
    "greenwave_client_cert": ["mtls"],
    "greenwave_client_key": ["mtls"],
    "greenwave_basic_user": ["basic"],
    "greenwave_basic_password": ["basic"],
    "greenwave_sso_audience": ["sso"],
}

_GREENWAVE_ALWAYS_VISIBLE = {
    "enable_greenwave",
    "greenwave_auth_mode",
    "greenwave_url",
    "greenwave_subject_type",
    "greenwave_tag_pattern",
    "greenwave_default_subject_identifier",
    "greenwave_default_testcase",
    "greenwave_default_product_version",
    "greenwave_default_waiver_comment",
    "greenwave_waivable_classifications",
    "greenwave_verify_ssl",
    # A private CA is deployment trust config for EVERY mode, not just mtls
    # (Qodo #46): hiding it outside mtls left a pinned-CA deployment unable
    # to configure the trust store for bearer/oidc/kerberos/basic/none/sso.
    "greenwave_ca_bundle",
}


def test_settings_categories_match_the_agreed_tabs():
    """Every one of the 164 settings sits in its agreed tab (#585, #622)."""
    actual = {
        cat: set(fields)
        for cat, fields in settings_registry.SETTINGS_CATEGORIES.items()
    }
    assert actual == _EXPECTED_CATEGORIES
    # Tab order is the page order — pinned so a reorder is a visible change.
    assert list(settings_registry.SETTINGS_CATEGORIES) == list(_EXPECTED_CATEGORIES)
    assert "Sources" not in settings_registry.SETTINGS_CATEGORIES
    assert "General" not in settings_registry.SETTINGS_CATEGORIES
    assert set(settings_registry.SETTINGS_CATEGORIES["Server"]) == {
        "public_base_url",
        "auto_push_exporters",
    }
    assert "get_job_artifacts" in settings_registry.SETTINGS_CATEGORIES["Analysis"]
    placed = [key for fields in _EXPECTED_CATEGORIES.values() for key in fields]
    assert len(placed) == len(set(placed)), "a setting sits in two tabs"
    assert set(placed) == set(Settings.model_fields)
    assert len(placed) == 164


def test_graft_build_settings_are_server_only_repos_settings(client, monkeypatch):
    """graft_build_timeout_seconds & max_concurrent_graft_builds (#718):
    registered under Repos & workspace, runtime-tunable, bounded, and server-only."""
    from rootcoz.cli.config import ServerConfig
    from rootcoz.models import BaseAnalysisRequest, UnifiedAnalyzeRequest

    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    expected = {
        "graft_build_timeout_seconds": (
            "Code-graph build timeout (seconds)",
            "120",
            "GRAFT_BUILD_TIMEOUT_SECONDS",
            (29, 1801, True),
            300,
        ),
        "max_concurrent_graft_builds": (
            "Max concurrent code-graph builds",
            "4",
            "MAX_CONCURRENT_GRAFT_BUILDS",
            (0, 17, True),
            6,
        ),
    }
    for key, (label, default, env_var, invalid_values, valid_value) in expected.items():
        assert key in settings_registry.SETTINGS_CATEGORIES["Repos & workspace"]
        # Server-only configuration parity disposition: not per-request or CLI config.
        assert key not in BaseAnalysisRequest.model_fields
        assert key not in UnifiedAnalyzeRequest.model_fields
        assert not hasattr(ServerConfig, key)

        row = by_key[key]
        assert (row["category"], row["label"], row["default"], row["env_var"]) == (
            "Repos & workspace",
            label,
            default,
            env_var,
        )
        assert (row["restart_required"], row["sensitive"]) == (False, False)

        for bad in invalid_values:
            refused = client.put(
                "/api/admin/settings",
                headers=_admin_headers(),
                json={"settings": {key: bad}},
            )
            assert refused.status_code == 400, (key, bad)

        saved = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {key: valid_value}},
        )
        assert saved.status_code == 200, (key, saved.text)
        clear_settings_cache()
        assert getattr(get_settings(), key) == valid_value


def test_every_setting_has_a_description():
    """A setting may not ship bare (#585 decision 5)."""
    for category, fields in settings_registry.SETTINGS_CATEGORIES.items():
        for key in fields:
            description = (Settings.model_fields[key].description or "").strip()
            assert description, f"{category}/{key} has no description"
            assert description != settings_registry.setting_label(key), key


def test_jira_visible_when_shape():
    """The rule sits beside the setting, keyed on jira_auth_mode (#585)."""
    for key, modes in _JIRA_VISIBLE_WHEN.items():
        assert settings_registry.SETTING_VISIBLE_WHEN[key] == {
            "key": "jira_auth_mode",
            "in": modes,
        }, key
    jira_fields = set(settings_registry.SETTINGS_CATEGORIES["Jira"])
    assert jira_fields - _JIRA_ALWAYS_VISIBLE == set(_JIRA_VISIBLE_WHEN)
    assert not _JIRA_ALWAYS_VISIBLE & set(settings_registry.SETTING_VISIBLE_WHEN)


def test_greenwave_visible_when_shape():
    """The rule sits beside the setting, keyed on greenwave_auth_mode (#183)."""
    for key, modes in _GREENWAVE_VISIBLE_WHEN.items():
        assert settings_registry.SETTING_VISIBLE_WHEN[key] == {
            "key": "greenwave_auth_mode",
            "in": modes,
        }, key
    greenwave_fields = {
        spec.key
        for spec in settings_registry.SETTINGS_SPECS
        if spec.section == "greenwave"
    }
    assert greenwave_fields - _GREENWAVE_ALWAYS_VISIBLE == set(_GREENWAVE_VISIBLE_WHEN)
    # 13 mode-gated rows + 12 always-visible ones, and the CA bundle is one of
    # the latter (Qodo #46).
    assert len(_GREENWAVE_VISIBLE_WHEN) == 13
    assert len(_GREENWAVE_ALWAYS_VISIBLE) == 12
    assert "greenwave_ca_bundle" not in settings_registry.SETTING_VISIBLE_WHEN
    # The shared rows never hide: no visible_when to render (or to lose).
    assert not _GREENWAVE_ALWAYS_VISIBLE & set(settings_registry.SETTING_VISIBLE_WHEN)


def test_results_exporters_tab_holds_three_ordered_collapsible_sections():
    """One "Results exporters" tab, three exporter sections (#183).

    The tab sits right after "GitHub issues" (the other push target) and its
    sections are alphabetical so the page order is predictable: Datadog,
    Greenwave, Report Portal. Every exporter row is collapsible section
    content, never an SSO provider section.
    """
    expected_sections = [
        ("datadog", "Datadog", 10),
        ("greenwave", "Greenwave", 25),
        ("reportportal", "Report Portal", 9),
    ]
    category_order = list(settings_registry.CATEGORY_ORDER)
    assert category_order.index("Results exporters") == (
        category_order.index("GitHub issues") + 1
    )
    assert category_order.index("Auth & Security") == (
        category_order.index("Results exporters") + 1
    )

    exporter_specs = [
        spec
        for spec in settings_registry.SETTINGS_SPECS
        if spec.category == "Results exporters"
    ]
    assert len(exporter_specs) == 44
    # Declaration order is render order: alphabetical by section label.
    ordered: list[tuple[str, str]] = []
    for spec in exporter_specs:
        assert spec.section_collapsible is True, spec.key
        assert spec.section_label, spec.key
        pair = (spec.section, spec.section_label)
        if not ordered or ordered[-1] != pair:
            ordered.append(pair)
    assert ordered == [(s, label) for s, label, _ in expected_sections]
    assert [label for _, label in ordered] == sorted(label for _, label in ordered)
    for section, _label, expected_count in expected_sections:
        keys = {spec.key for spec in exporter_specs if spec.section == section}
        assert len(keys) == expected_count, section
        assert keys == {
            spec.key
            for spec in settings_registry.SETTINGS_SPECS
            if spec.section == section
        }, section

    # Live metadata follows SETTINGS_SPECS declaration order (with any
    # unregistered Settings fields appended), so a reorder here silently
    # reorders the sections rendered on the page (#183).
    live_labels = list(
        dict.fromkeys(
            entry["section_label"]
            for entry in settings_registry.get_settings_metadata()
            if entry.get("category") == "Results exporters" and "section_label" in entry
        )
    )
    assert live_labels == ["Datadog", "Greenwave", "Report Portal"]

    # A collapsible exporter section is still not an SSO provider: the SSO
    # credential map must stay exporter-free (#183).
    exporter_keys = {spec.key for spec in exporter_specs}
    assert exporter_keys
    assert not exporter_keys & set(settings_registry.FIELD_TO_SSO_PROVIDER)


def test_jira_visible_when_is_emitted_only_where_declared(client):
    response = client.get("/api/admin/settings", headers=_admin_headers())
    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()}
    for key, modes in _JIRA_VISIBLE_WHEN.items():
        assert by_key[key]["visible_when"] == {
            "key": "jira_auth_mode",
            "in": modes,
        }, key
    for key, modes in _GREENWAVE_VISIBLE_WHEN.items():
        assert by_key[key]["visible_when"] == {
            "key": "greenwave_auth_mode",
            "in": modes,
        }, key
    assert _GREENWAVE_ALWAYS_VISIBLE <= set(by_key)
    # Most settings carry no such key at all — never a null to render.
    declared = set(_JIRA_VISIBLE_WHEN) | set(_GREENWAVE_VISIBLE_WHEN)
    for key, item in by_key.items():
        if key not in declared:
            assert "visible_when" not in item, key


def test_every_conditional_jira_field_declares_a_mode():
    """A hidden-forever field is unusable."""
    for key, rule in settings_registry.SETTING_VISIBLE_WHEN.items():
        assert rule["in"], key


def test_every_jira_mode_surfaces_at_least_one_field():
    """Every selectable mode shows something (#585)."""
    jira_fields = set(settings_registry.SETTINGS_CATEGORIES["Jira"])
    surfaced = {
        mode
        for key, rule in settings_registry.SETTING_VISIBLE_WHEN.items()
        if key in jira_fields
        for mode in rule["in"]
    }
    assert surfaced == set(JIRA_AUTH_MODES)


def test_every_required_greenwave_mode_setting_is_reachable_in_the_ui():
    """A required mode field can never be hidden by its own mode rule (#183).

    ``greenwave_method_missing_fields`` names what a mode needs, while the UI
    renders a row only when its ``visible_when`` matches the selected mode. A
    required field conditional on a DIFFERENT mode would be unreachable: the
    mode would report it missing forever with no way to fix it from Server
    Settings. Cross-checking the two tables is what keeps "incomplete"
    diagnosable.
    """
    with patch.dict(os.environ, {}, clear=True):
        for mode in GREENWAVE_AUTH_MODES:
            required = greenwave_method_missing_fields(
                Settings(_env_file=None, greenwave_auth_mode=mode)
            )
            # Every mode needs at least the ResultsDB URL; an empty set would
            # make this test pass while checking nothing.
            assert required, mode
            for field in required:
                rule = settings_registry.SETTING_VISIBLE_WHEN.get(field)
                if rule is None:
                    continue  # always visible — nothing can hide it
                assert rule["key"] == "greenwave_auth_mode", field
                assert mode in rule["in"], (
                    f"{field} is required by mode {mode!r} but visible only in "
                    f"{rule['in']!r} — the UI could never reveal it"
                )


def test_setting_choices_include_greenwave_waivable_classifications(client):
    """The pickers' source of truth is pinned, including the multi-select.

    ``greenwave_waivable_classifications`` is a comma-separated list of the
    known rootcoz classifications — listed as one picker with custom values
    allowed, because a deployment may classify failures its own way.
    """
    assert set(settings_registry.SETTING_CHOICES) == {
        "default_user_role",
        "jira_auth_mode",
        "greenwave_auth_mode",
        "log_level",
        "datadog_site",
        "auto_push_exporters",
        "ambient_auth_providers",
        "allowed_users",
        "greenwave_waivable_classifications",
    }
    expected = {
        "options": sorted(GREENWAVE_KNOWN_CLASSIFICATIONS),
        "multiple": True,
        "allow_custom": True,
    }
    assert (
        settings_registry.SETTING_CHOICES["greenwave_waivable_classifications"]
        == expected
    )
    by_key = {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }
    entry = by_key["greenwave_waivable_classifications"]
    assert entry["options"] == expected["options"]
    assert entry["multiple"] is True
    assert entry["allow_custom"] is True


def test_switching_jira_auth_mode_keeps_the_other_modes_secret(client):
    """Hiding a field never clears it (#585 decision 6)."""
    secret = "basic-mode-api-token"  # pragma: allowlist secret
    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"jira_email": "ops@example.com", "jira_api_token": secret}},
    )
    assert saved.status_code == 200, saved.text
    switched = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"jira_auth_mode": "pat"}},
    )
    assert switched.status_code == 200, switched.text
    revealed = client.get(
        "/api/admin/settings",
        headers=_admin_headers(),
        params={"reveal_key": "__all__"},
    ).json()
    by_key = {item["key"]: item for item in revealed}
    # The basic-mode fields are now hidden by visible_when, and both values
    # are still stored exactly as saved.
    assert by_key["jira_api_token"]["visible_when"] == {
        "key": "jira_auth_mode",
        "in": ["basic"],
    }
    assert by_key["jira_api_token"]["value"] == secret
    assert by_key["jira_email"]["value"] == "ops@example.com"
