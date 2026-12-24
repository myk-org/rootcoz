"""Env ↔ Server Settings parity (#347): sidecar bridge, unblocked settings,
notifications, and session TTL reading Settings instead of raw env."""

import logging
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import main, monitoring, settings_registry, storage, transcripts
from rootcoz.config import (
    GREENWAVE_AUTH_MODES,
    JIRA_AUTH_MODES,
    RESULTS_RETENTION_DAYS_MAX,
    SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS,
    SQLITE_INT_MAX,
    Settings,
    clear_db_settings_cache,
    clear_settings_cache,
    db_setting_is_set,
    get_settings,
    greenwave_method_missing_fields,
    load_db_settings,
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
    path = tmp_path / "env"
    monkeypatch.setattr(transcripts, "ENV_BRIDGE_PATH", path)
    return path


def _admin_headers() -> dict[str, str]:
    return {"Authorization": "Bearer parity-bootstrap-key"}


def _put(client: TestClient, settings: dict):
    return client.put(
        "/api/admin/settings", headers=_admin_headers(), json={"settings": settings}
    )


def _settings_by_key(client: TestClient) -> dict:
    return {
        item["key"]: item
        for item in client.get("/api/admin/settings", headers=_admin_headers()).json()
    }


def _audit_events(client: TestClient, action: str) -> list[dict]:
    resp = client.get(
        "/api/admin/audit", headers=_admin_headers(), params={"action": action}
    )
    assert resp.status_code == 200
    return resp.json()["events"]


# --- Bridge writer & sidecar save/reset lifecycle ---


def test_bridge_writes_only_overrides_and_quotes_values(bridge):
    transcripts.write_sidecar_env_bridge(
        {
            "SIDECAR_HOST": "127.0.0.1",
            "SIDECAR_PORT": None,
            "NODE_BINARY": "/opt/my node/bin/node",
        }
    )
    content = bridge.read_text()
    assert "SIDECAR_HOST=127.0.0.1" in content
    assert "NODE_BINARY='/opt/my node/bin/node'" in content
    assert "SIDECAR_PORT" not in content
    transcripts.write_sidecar_env_bridge({"SIDECAR_HOST": None})
    assert bridge.read_text() == "# no DB overrides for the sidecar\n"
    transcripts.write_transcript_env_bridge(True)
    assert bridge.read_text() == "RECORD_TRANSCRIPTS=true\n"


def test_save_and_reset_sidecar_settings_updates_bridge_and_warnings(client, bridge):
    resp = _put(
        client,
        {
            "sidecar_host": "0.0.0.0",
            "sidecar_port": "9200",
            "pi_sidecar_log_level": "debug",
        },
    )
    assert resp.status_code == 200
    assert any(
        "sidecar_host" in w and "loopback" in w for w in resp.json().get("warnings", [])
    )
    content = bridge.read_text()
    assert "SIDECAR_HOST=0.0.0.0" in content
    assert "SIDECAR_PORT=9200" in content
    assert "PI_SIDECAR_LOG_LEVEL=debug" in content
    assert "RECORD_TRANSCRIPTS" not in content

    quiet = _put(client, {"sidecar_host": "127.0.0.1"})
    assert quiet.status_code == 200 and not quiet.json().get("warnings")

    reset = client.delete("/api/admin/settings/sidecar_port", headers=_admin_headers())
    assert reset.status_code == 200
    assert "SIDECAR_PORT" not in bridge.read_text()


@pytest.mark.asyncio
async def test_stale_removed_db_setting_rows_do_not_crash_startup_or_settings_api(
    tmp_path, monkeypatch
):
    """Upgrade safety (#622): init_db migration deletes stale rows idempotently,
    and load_db_settings + settings API ignore unknown keys without dropping overrides."""
    db_path = tmp_path / "upgrade.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("ADMIN_KEY", "parity-bootstrap-key")
    monkeypatch.setenv("SECURE_COOKIES", "false")
    monkeypatch.setenv("DB_PATH", str(db_path))
    clear_db_settings_cache()
    clear_settings_cache()

    await storage.init_db()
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

    stale_keys = {"acpx_agents", "cli_agents", "cursor_api_key"}
    try:
        await storage.init_db()
        stored = await storage.get_server_settings()
        assert not stale_keys.intersection(stored)
        assert stored["ai_provider"]["value"] == "claude"

        # Migration is idempotent.
        await storage.init_db()
        assert set((await storage.get_server_settings()).keys()) == {"ai_provider"}

        # Unknown future rows in server_settings are ignored cleanly.
        await storage.set_server_settings_batch(
            {"unknown_future_setting": "ignored-value"}, updated_by="pre-622-admin"
        )
        await load_db_settings()
        settings = get_settings()
        assert settings.ai_provider == "claude"
        for key in stale_keys | {"unknown_future_setting"}:
            assert not hasattr(settings, key)

        with TestClient(app) as test_client:
            listed = test_client.get("/api/admin/settings", headers=_admin_headers())
            assert listed.status_code == 200
            keys = {item["key"] for item in listed.json()}
            assert not keys.intersection(stale_keys | {"unknown_future_setting"})
            exported = test_client.get(
                "/api/admin/settings/export", headers=_admin_headers()
            )
            assert exported.status_code == 200
            assert exported.json()["settings"] == {"ai_provider": "claude"}
    finally:
        clear_db_settings_cache()
        clear_settings_cache()


# --- Labels, descriptions, sections & visibility ---


@pytest.mark.parametrize(
    ("key", "label"),
    [
        ("wait_for_completion", "Wait for completion"),
        ("audit_max_rows", "Audit max rows"),
        ("audit_retention_days", "Audit retention (days)"),
        ("poll_interval_minutes", "Poll interval (minutes)"),
        ("jenkins_artifacts_max_size_mb", "Jenkins artifacts max size (MB)"),
        ("enable_github_issues", "Enable GitHub issues"),
        ("enable_gitlab_issues", "Enable GitLab issues"),
        ("enable_llm_assisted_fix", "Enable LLM assisted fix"),
        ("gitlab_url", "GitLab URL"),
        ("ai_model", "AI model"),
        ("mcp_sso_rbac_url_id", "MCP SSO RBAC URL ID"),
    ],
)
def test_humanize_setting_key(key, label):
    assert settings_registry.humanize_setting_key(key) == label


def test_settings_labels_descriptions_and_restart_metadata(client):
    for name, field in Settings.model_fields.items():
        label = settings_registry.setting_label(name)
        assert label and label not in {name, name.upper()} and not label.isupper(), name
        description = (field.description or "").strip()
        assert description and description != label, name

    assert set(settings_registry.SETTING_LABEL_OVERRIDES) <= set(Settings.model_fields)
    assert settings_registry.setting_label("session_ttl_hours") == (
        "Session lifetime (hours)"
    )

    by_key = _settings_by_key(client)
    assert set(by_key) == set(Settings.model_fields)
    assert by_key["jira_auth_mode"]["env_var"] == ""
    assert by_key["admin_key"]["env_var"] == "ADMIN_KEY"
    for secret_key in (
        "smtp_password",
        "slack_webhook_url",
        "jira_atst_token",
        "gitlab_token",
    ):
        assert by_key[secret_key]["sensitive"] is True, secret_key
    for key in (
        *settings_registry.SIDECAR_BRIDGE_SETTINGS,
        "default_user_role",
        "secure_cookies",
        "trust_proxy_headers",
        "log_level",
        "metadata_rules_file",
    ):
        assert by_key[key]["restart_required"] is True, key


def test_sso_sections_and_conditional_visibility(client):
    """Provider registry owns SSO sections; Support Chat & Jira visibility rules hold."""
    from rootcoz.auth import sso as auth_sso

    by_key = _settings_by_key(client)

    for provider in auth_sso.PROVIDER_CLASSES:
        for field in provider.settings_fields:
            assert by_key[field]["section"] == provider.name, field
            assert by_key[field]["section_label"] == provider.display_name, field
            assert by_key[field]["section_collapsible"] is True, field

    for generic in (
        "sso_allowed_domains",
        "sso_state_ttl_seconds",
        "sso_device_code_ttl_seconds",
        "sso_device_poll_interval_seconds",
    ):
        assert by_key[generic]["section"] == "sso", generic
        assert by_key[generic]["section_label"] == "SSO", generic
        assert "section_collapsible" not in by_key[generic], generic

    # Collapsible CI Sources and AI & Workflows sub-sections — never treated as SSO providers.
    for key, sec, label in (
        ("jenkins_url", "jenkins", "Jenkins"),
        ("prow_url", "prow", "Prow"),
        ("ai_model", "analysis", "Analysis"),
        ("ambient_auth_providers", "server_providers", "Server providers"),
        ("active_server_providers", "server_providers", "Server providers"),
        ("enable_llm_assisted_fix", "llm_assisted_fix", "LLM-Assisted Fix"),
    ):
        assert by_key[key]["section"] == sec, key
        assert by_key[key]["section_label"] == label, key
        assert by_key[key]["section_collapsible"] is True, key
        assert key not in settings_registry.FIELD_TO_SSO_PROVIDER, key

    ai_workflow_sections: list[tuple[str | None, str | None]] = []
    for entry in settings_registry.get_settings_metadata():
        if entry.get("category") != "AI & Workflows":
            continue
        assert entry.get("section_collapsible") is True, entry["key"]
        pair = (entry.get("section"), entry.get("section_label"))
        if not ai_workflow_sections or ai_workflow_sections[-1] != pair:
            ai_workflow_sections.append(pair)
    assert ai_workflow_sections == [
        ("analysis", "Analysis"),
        ("server_providers", "Server providers"),
        ("llm_assisted_fix", "LLM-Assisted Fix"),
    ]

    # Non-collapsible Support Chat sub-section (#752) conditional on feature flag.
    support_chat_conditional = {
        "enable_support_chat",
        "support_chat_provider",
        "support_chat_model",
        "support_chat_thinking_level",
        "support_chat_allow_writes",
    }
    for key in support_chat_conditional:
        assert by_key[key]["section"] == "support_chat", key
        assert by_key[key]["section_label"] == "Support Chat", key
        assert "section_collapsible" not in by_key[key], key
        assert key not in settings_registry.FIELD_TO_SSO_PROVIDER, key
    for key in support_chat_conditional - {"enable_support_chat"}:
        assert by_key[key]["visible_when"] == {
            "key": "enable_support_chat",
            "in": ["true"],
        }, key

    for key in ("admin_key", "public_base_url", "metadata_rules_file"):
        assert "section" not in by_key[key] and "visible_when" not in by_key[key], key

    for key, rule in settings_registry.SETTING_VISIBLE_WHEN.items():
        assert rule["in"], key
    surfaced = {
        mode
        for rule in settings_registry.SETTING_VISIBLE_WHEN.values()
        if rule.get("key") == "jira_auth_mode"
        for mode in rule["in"]
    }
    assert surfaced == set(JIRA_AUTH_MODES)


def test_switching_jira_auth_mode_keeps_the_other_modes_secret(client):
    """Hiding a field never clears it (#585 decision 6)."""
    secret = "basic-mode-api-token"  # pragma: allowlist secret
    assert (
        _put(
            client, {"jira_email": "ops@example.com", "jira_api_token": secret}
        ).status_code
        == 200
    )
    assert _put(client, {"jira_auth_mode": "pat"}).status_code == 200
    revealed = client.get(
        "/api/admin/settings",
        headers=_admin_headers(),
        params={"reveal_key": "__all__"},
    ).json()
    by_key = {item["key"]: item for item in revealed}
    assert by_key["jira_api_token"]["visible_when"] == {
        "key": "jira_auth_mode",
        "in": ["basic"],
    }
    assert by_key["jira_api_token"]["value"] == secret
    assert by_key["jira_email"]["value"] == "ops@example.com"


@pytest.mark.parametrize(
    ("key", "bad", "good"),
    [
        ("log_level", "LOUD", "DEBUG"),
        ("default_user_role", "superuser", "operator"),
        ("jira_auth_mode", "kerberos", "atst"),
    ],
)
def test_enumerated_setting_validation_on_save(client, key, bad, good):
    refused = _put(client, {key: bad})
    assert refused.status_code == 400
    assert key in refused.json()["detail"].lower()
    assert _put(client, {key: good}).status_code == 200


# --- Log level plumbing, notifications, session TTL ---


def test_apply_log_level_setting_levels_rootcoz_loggers():
    from rootcoz import get_child_logger

    parent = logging.getLogger("rootcoz")
    previous = parent.level
    update_db_settings_cache({"log_level": "ERROR"})
    try:
        main._apply_log_level_setting()
        assert parent.level == logging.ERROR
        assert logging.getLogger("rootcoz.storage").getEffectiveLevel() == logging.ERROR
        assert (
            get_child_logger("rootcoz.lazily_imported").getEffectiveLevel()
            == logging.ERROR
        )

        parent.setLevel(logging.DEBUG)
        for name in ("rootcoz.storage", "rootcoz.ai_client", "rootcoz.main"):
            assert logging.getLogger(name).level == logging.NOTSET, name
            assert logging.getLogger(name).getEffectiveLevel() == logging.DEBUG, name
    finally:
        clear_db_settings_cache()
        parent.setLevel(previous)


async def test_alerts_read_settings_and_degrade_safely(monkeypatch):
    update_db_settings_cache(
        {
            "smtp_host": "smtp.example.com",
            "smtp_port": "2525",
            "alert_email_to": "oncall@example.com",
            "slack_webhook_url": "https://hooks.example.com/x",
        }
    )
    try:
        captured: dict = {}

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

        sent: dict = {}

        async def fake_post(self, url, json=None):
            sent["url"] = url
            return MagicMock(status_code=200)

        with patch.object(monitoring.httpx.AsyncClient, "post", fake_post):
            assert await monitoring.send_slack_alert("hello")
        assert sent["url"] == "https://hooks.example.com/x"
    finally:
        clear_db_settings_cache()

    monkeypatch.delenv("SMTP_HOST", raising=False)
    assert not monitoring.send_email_alert("subject", "body")

    def boom():
        raise RuntimeError("settings store unavailable")

    monkeypatch.setattr("rootcoz.config.get_settings", boom)
    assert monitoring.send_email_alert("subject", "body") is False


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
        assert (
            timedelta(hours=1.5) < (expires - datetime.now(UTC)) < timedelta(hours=2.5)
        )
    finally:
        clear_db_settings_cache()


@pytest.mark.parametrize(
    ("env_var", "value", "attr", "expected"),
    [
        ("SESSION_TTL_HOURS", "not-a-number", "session_ttl_hours", 720),
        ("SESSION_TTL_HOURS", "999999999", "session_ttl_hours", 87600),
        ("SMTP_PORT", "not-a-port", "smtp_port", 587),
        ("SMTP_PORT", "0", "smtp_port", 587),
        (
            "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS",
            "0.5",
            "pi_sidecar_transcripts_max_age_days",
            0,
        ),
        (
            "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS",
            str(10**9),
            "pi_sidecar_transcripts_max_age_days",
            0,
        ),
        (
            "PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB",
            "1500.5",
            "pi_sidecar_transcripts_max_size_mb",
            0,
        ),
    ],
)
def test_invalid_env_values_never_break_settings(
    monkeypatch, env_var, value, attr, expected
):
    monkeypatch.setenv(env_var, value)
    clear_settings_cache()
    try:
        assert getattr(get_settings(), attr) == expected
    finally:
        monkeypatch.delenv(env_var)
        clear_settings_cache()


# --- Save-to-DB persist & server-only / derived refusals ---


async def test_persist_promotes_env_encrypts_secrets_and_rejects_db_only(
    client, monkeypatch
):
    from rootcoz.encryption import decrypt_value

    monkeypatch.setenv("SMTP_HOST", "smtp.parity.example.com")
    clear_settings_cache()
    assert _settings_by_key(client)["smtp_host"]["source"] == "env"

    resp = client.post(
        "/api/admin/settings/smtp_host/persist", headers=_admin_headers()
    )
    assert resp.status_code == 200
    assert resp.json() == {"key": "smtp_host", "source": "db"}

    after = _settings_by_key(client)["smtp_host"]
    assert (after["source"], after["value"]) == ("db", "smtp.parity.example.com")

    # Dropping env keeps the DB override; re-persisting without env fails cleanly.
    monkeypatch.delenv("SMTP_HOST")
    clear_settings_cache()
    assert get_settings().smtp_host == "smtp.parity.example.com"
    again = client.post(
        "/api/admin/settings/smtp_host/persist", headers=_admin_headers()
    )
    assert again.status_code == 400 and "no env value" in again.json()["detail"]

    # Sensitive values are encrypted at rest when promoted.
    secret = "https://hooks.example.com/secret-path"  # pragma: allowlist secret
    monkeypatch.setenv("SLACK_WEBHOOK_URL", secret)
    assert (
        client.post(
            "/api/admin/settings/slack_webhook_url/persist", headers=_admin_headers()
        ).status_code
        == 200
    )
    row = (await storage.get_server_settings())["slack_webhook_url"]
    assert row["value"] != secret and decrypt_value(row["value"]) == secret


@pytest.mark.parametrize(
    ("key", "env_setup", "detail_fragment"),
    [
        ("smtp_host", {}, "no env value"),
        ("not_a_setting", {}, "Unknown setting"),
        ("db_path", {}, "Unknown setting"),
        ("admin_key", {}, "Server-only setting"),
        (
            "sidecar_url",
            {"SIDECAR_URL": "http://127.0.0.1:9200"},
            "derived from sidecar_port",
        ),
        ("log_level", {"LOG_LEVEL": "LOUD"}, "log_level"),
    ],
)
def test_persist_rejections(client, monkeypatch, key, env_setup, detail_fragment):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    for name, value in env_setup.items():
        monkeypatch.setenv(name, value)
    resp = client.post(f"/api/admin/settings/{key}/persist", headers=_admin_headers())
    assert resp.status_code == 400, (key, resp.text)
    assert detail_fragment in resp.json()["detail"], key


def test_persist_applies_ambient_provider_validation(client, monkeypatch):
    """Env AMBIENT_AUTH_PROVIDERS gets the PUT/import validation rules (#378)."""

    async def _known():
        return {"google-vertex-claude": "google-vertex-claude"}

    monkeypatch.setattr(main, "_live_provider_spellings", _known)
    monkeypatch.setattr(
        main,
        "_deployment_authenticated_provider_ids",
        AsyncMock(return_value=frozenset({"google-vertex-claude"})),
    )
    monkeypatch.setenv("AMBIENT_AUTH_PROVIDERS", "google-vertex-claud")
    resp = client.post(
        "/api/admin/settings/ambient_auth_providers/persist", headers=_admin_headers()
    )
    assert resp.status_code == 400
    assert "Unknown provider id(s) in AMBIENT_AUTH_PROVIDERS" in resp.json()["detail"]
    assert _settings_by_key(client)["ambient_auth_providers"]["source"] == "env"

    monkeypatch.setenv("AMBIENT_AUTH_PROVIDERS", "Google-Vertex-Claude")
    ok = client.post(
        "/api/admin/settings/ambient_auth_providers/persist", headers=_admin_headers()
    )
    assert ok.status_code == 200, ok.json()
    assert get_settings().ambient_auth_providers == "google-vertex-claude"
    item = _settings_by_key(client)["ambient_auth_providers"]
    assert (item["value"], item["source"]) == ("google-vertex-claude", "db")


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
                    "enable_greenwave": "true",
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


def test_persist_reads_dotenv_value_and_labels_it_env(client, monkeypatch, tmp_path):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    (tmp_path / ".env").write_text("SMTP_HOST=smtp.dotenv.example.com\n")
    monkeypatch.chdir(tmp_path)
    clear_settings_cache()
    try:
        item = _settings_by_key(client)["smtp_host"]
        assert (item["source"], item["value"]) == ("env", "smtp.dotenv.example.com")
        assert (
            client.post(
                "/api/admin/settings/smtp_host/persist", headers=_admin_headers()
            ).status_code
            == 200
        )
    finally:
        clear_settings_cache()


def test_admin_key_and_derived_metadata_and_write_refusals(client):
    """ADMIN_KEY (server-only) and sidecar_url (derived) flag persistability and block writes."""
    by_key = _settings_by_key(client)
    assert (
        by_key["admin_key"]["server_only"],
        by_key["admin_key"]["persistable"],
        by_key["admin_key"]["derived"],
    ) == (True, False, False)
    assert (
        by_key["sidecar_url"]["server_only"],
        by_key["sidecar_url"]["persistable"],
        by_key["sidecar_url"]["derived"],
    ) == (False, False, True)
    assert (
        by_key["smtp_host"]["server_only"],
        by_key["smtp_host"]["persistable"],
        by_key["smtp_host"]["derived"],
    ) == (False, True, False)

    put = _put(client, {"admin_key": "runtime-set-key"})  # pragma: allowlist secret
    assert put.status_code == 400 and "Server-only setting" in put.json()["detail"]
    persist = client.post(
        "/api/admin/settings/admin_key/persist", headers=_admin_headers()
    )
    assert (
        persist.status_code == 400 and "Server-only setting" in persist.json()["detail"]
    )
    reset = client.delete("/api/admin/settings/admin_key", headers=_admin_headers())
    assert reset.status_code == 400 and "Server-only setting" in reset.json()["detail"]
    assert (
        client.get("/api/admin/settings", headers=_admin_headers()).status_code == 200
    )


# --- Sidecar host/port validation & URL derivation ---


def test_sidecar_port_and_host_validation_on_save(client):
    for bad_port in ("not-a-port", "0", "-1", "65536", "99999"):
        resp = _put(client, {"sidecar_port": bad_port})
        assert resp.status_code == 400 and "sidecar_port" in resp.json()["detail"]

    empty = _put(client, {"sidecar_host": ""})
    assert empty.status_code == 400 and "cannot be empty" in empty.json()["detail"]

    for bad_host in (
        "10.0.0.5",
        "sidecar.example.com",
        "::1",
        "::",
        "127.0.0.2",
        "127.1.2.3",
        "localhost",
    ):
        resp = _put(client, {"sidecar_host": bad_host})
        assert resp.status_code == 400 and "127.0.0.1" in resp.json()["detail"]

    for host in ("127.0.0.1", "0.0.0.0"):
        assert _put(client, {"sidecar_host": host}).status_code == 200
    assert _put(client, {"sidecar_port": "9200"}).status_code == 200


def test_derive_sidecar_url_from_port(monkeypatch):
    monkeypatch.delenv("SIDECAR_URL", raising=False)
    monkeypatch.delenv("SIDECAR_PORT", raising=False)
    main._derive_sidecar_url_from_port()
    assert "SIDECAR_URL" not in os.environ

    monkeypatch.setenv("SIDECAR_PORT", "9200")
    main._derive_sidecar_url_from_port()
    assert os.environ["SIDECAR_URL"] == "http://127.0.0.1:9200"

    monkeypatch.setenv("SIDECAR_URL", "http://sidecar.example.com:9300")
    main._derive_sidecar_url_from_port()
    assert os.environ["SIDECAR_URL"] == "http://sidecar.example.com:9300"


# --- Per-setting registration, bounds, PUT and reset round-trip ---


@pytest.mark.parametrize(
    ("key", "env_value", "bad_values", "good_value", "hidden", "restart"),
    [
        ("analysis_clone_depth", 4, [0, True], 2, False, False),
        ("max_concurrent_analyses", 12, [0], 3, False, False),
        (
            "results_retention_days",
            15,
            [-1, RESULTS_RETENTION_DAYS_MAX + 1],
            30,
            False,
            False,
        ),
        ("results_max_rows", 500, [SQLITE_INT_MAX + 1], 1000, False, False),
        (
            "pi_sidecar_transcripts_max_age_days",
            7,
            [-1, SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS + 1, True, "1.5", 1.5, "abc", ""],
            14,
            True,
            True,
        ),
        ("health_monitor_interval_seconds", 45, ["2"], 30, True, False),
        ("session_ttl_hours", 48, ["0", "-1", "87601", "999999999"], 24, True, False),
    ],
)
def test_setting_registration_env_override_bounds_put_and_reset(
    client, monkeypatch, key, env_value, bad_values, good_value, hidden, restart
):
    env_var = key.upper()
    default = str(Settings.model_fields[key].default)
    category = settings_registry.FIELD_TO_CATEGORY[key]
    row = _settings_by_key(client)[key]
    assert (row["category"], row["default"], row["env_var"]) == (
        category,
        default,
        env_var,
    )
    assert (row["restart_required"], row["sensitive"]) == (restart, False)
    assert row["label"] == settings_registry.setting_label(key), key
    assert (key in settings_registry.DEFAULTS_HIDDEN_SETTINGS) == hidden
    payload = client.get(
        "/api/default-server-settings", headers=_admin_headers()
    ).json()
    assert (key in payload) == (not hidden), key

    monkeypatch.setenv(env_var, str(env_value))
    clear_settings_cache()
    assert getattr(get_settings(), key) == env_value, key

    audits_before = len(_audit_events(client, "settings.update"))
    for bad in bad_values:
        refused = _put(client, {key: bad})
        assert refused.status_code == 400 and key in refused.json()["detail"], (
            key,
            bad,
        )
        assert not db_setting_is_set(key), (key, bad)
    assert len(_audit_events(client, "settings.update")) == audits_before

    assert _put(client, {key: good_value}).status_code == 200, key
    clear_settings_cache()
    assert getattr(get_settings(), key) == good_value, key
    assert _settings_by_key(client)[key]["source"] == "db", key
    events = _audit_events(client, "settings.update")
    assert len(events) == audits_before + 1
    assert events[0]["details"]["changed_keys"] == [key]

    assert (
        client.delete(
            f"/api/admin/settings/{key}", headers=_admin_headers()
        ).status_code
        == 200
    )
    clear_settings_cache()
    assert getattr(get_settings(), key) == env_value, key
    monkeypatch.delenv(env_var)
    clear_settings_cache()
    assert getattr(get_settings(), key) == int(default), key


def test_sidecar_transcript_retention_bridge_whole_float_zero_and_blank_env(
    client, bridge, monkeypatch
):
    assert (
        _put(
            client,
            {
                "pi_sidecar_transcripts_max_age_days": 14,
                "pi_sidecar_transcripts_max_size_mb": " 256 ",
            },
        ).status_code
        == 200
    )
    content = bridge.read_text()
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS=14" in content
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB=256" in content

    # Whole JSON float normalizes to integer string; 0 is a real override.
    assert (
        _put(
            client,
            {
                "pi_sidecar_transcripts_max_size_mb": 30.0,
                "pi_sidecar_transcripts_max_age_days": 0,
            },
        ).status_code
        == 200
    )
    content = bridge.read_text()
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB=30" in content
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS=0" in content

    assert (
        client.delete(
            "/api/admin/settings/pi_sidecar_transcripts_max_age_days",
            headers=_admin_headers(),
        ).status_code
        == 200
    )
    assert "PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS" not in bridge.read_text()

    monkeypatch.setenv("PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS", "")
    clear_settings_cache()
    assert Settings().pi_sidecar_transcripts_max_age_days == 0
    assert (
        _settings_by_key(client)["pi_sidecar_transcripts_max_age_days"]["source"]
        == "default"
    )


def test_boolean_is_refused_for_any_integer_setting(client):
    """Shared integer validator rejects booleans without dropping other DB overrides."""
    clear_settings_cache()
    baseline = get_settings()
    for key in (
        "chat_clone_depth",
        "max_concurrent_repo_clones",
        "results_retention_days",
        "max_concurrent_ai_calls",
        "session_ttl_hours",
    ):
        assert _put(client, {key: True}).status_code == 400, key
        assert not db_setting_is_set(key), key
        clear_settings_cache()
        assert getattr(get_settings(), key) == getattr(baseline, key), key

    for key, value in (("chat_clone_depth", 2), ("results_retention_days", 45)):
        assert _put(client, {key: value}).status_code == 200, key
    clear_settings_cache()
    merged = get_settings()
    assert (merged.chat_clone_depth, merged.results_retention_days) == (2, 45)


def test_queue_is_an_advertised_sparse_field(client):
    from rootcoz.result_fields import RESULT_FIELD_PATHS

    resp = client.get("/api/results/fields", headers=_admin_headers())
    assert resp.status_code == 200
    assert "queue" in resp.json()["fields"] and "queue" in RESULT_FIELD_PATHS


def test_feedback_repo_url_blank_coercion_and_userinfo_strip(client, monkeypatch):
    row = _settings_by_key(client)["feedback_repo_url"]
    assert (row["category"], row["default"], row["env_var"]) == (
        "Git providers",
        "https://github.com/myk-org/rootcoz",
        "FEEDBACK_REPO_URL",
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

    for blank in ("", "   "):
        assert _put(client, {"feedback_repo_url": blank}).status_code == 200
        clear_settings_cache()
        assert get_settings().feedback_repo_url == "https://github.com/myk-org/rootcoz"
        round_trip = _settings_by_key(client)["feedback_repo_url"]
        assert (round_trip["source"], round_trip["value"]) == (
            "db",
            "https://github.com/myk-org/rootcoz",
        )


# --- Server Settings reorganisation (#585) ---------------------------------


def test_results_exporters_tab_holds_three_ordered_collapsible_sections():
    """One "Results exporters" tab, three exporter sections (#183).

    The tab sits right after "Git providers" (the other push target) and its
    sections are alphabetical so the page order is predictable: Datadog,
    Greenwave, Report Portal. Every exporter row is collapsible section
    content, never an SSO provider section.
    """
    expected_sections = [
        ("datadog", "Datadog", 10),
        ("greenwave", "Greenwave", 19),
        ("reportportal", "Report Portal", 9),
    ]
    category_order = list(settings_registry.CATEGORY_ORDER)
    assert category_order.index("Results exporters") == (
        category_order.index("Git providers") + 1
    )
    assert category_order.index("Auth & Security") == (
        category_order.index("Results exporters") + 1
    )

    exporter_specs = [
        spec
        for spec in settings_registry.SETTINGS_SPECS
        if spec.category == "Results exporters"
    ]
    assert len(exporter_specs) == 38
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
    # A custom CA bundle applies to every TLS-using auth mode, so it must stay always visible.
    assert "greenwave_ca_bundle" not in settings_registry.SETTING_VISIBLE_WHEN
