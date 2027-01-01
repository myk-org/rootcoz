"""Comprehensive backend, security, and lifecycle tests for Support Chat (#752)."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from rootcoz import ai_catalog, ai_client, settings_registry, storage
from rootcoz.config import (
    clear_db_settings_cache,
    clear_settings_cache,
    get_settings,
)
from rootcoz.engine import chat as chat_engine
from rootcoz.engine import support_chat
from rootcoz.main import app

ADMIN_KEY = "$$BEARER_support_chat_admin_key_123456$$"


def _admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN_KEY}"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "support_chat.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setenv("SECURE_COOKIES", "false")
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.delenv("ENABLE_SUPPORT_CHAT", raising=False)
    monkeypatch.delenv("SUPPORT_CHAT_PROVIDER", raising=False)
    monkeypatch.delenv("SUPPORT_CHAT_MODEL", raising=False)
    monkeypatch.delenv("SUPPORT_CHAT_ALLOW_WRITES", raising=False)
    clear_settings_cache()
    clear_db_settings_cache()
    with TestClient(app) as test_client:
        yield test_client
    support_chat.clear_all_support_tool_tokens()
    clear_settings_cache()
    clear_db_settings_cache()


def _enable_support_chat(
    test_client: TestClient,
    *,
    provider: str = "anthropic",
    model: str = "claude-sonnet-4",
    allow_writes: bool = False,
) -> None:
    payload: dict[str, object] = {
        "enable_support_chat": "true",
        "support_chat_allow_writes": "true" if allow_writes else "false",
    }
    if provider:
        payload["support_chat_provider"] = provider
    if model:
        payload["support_chat_model"] = model
    resp = test_client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": payload},
    )
    assert resp.status_code == 200, resp.text


def _mock_server_catalog(
    monkeypatch: pytest.MonkeyPatch,
    provider: str = "anthropic",
    model: str = "claude-sonnet-4",
) -> None:
    resolved = ai_catalog.ResolvedAiSelection(
        provider=provider,
        model=model,
        credential_source="server",
    )
    monkeypatch.setattr(
        ai_catalog, "resolve_ai_selection", AsyncMock(return_value=resolved)
    )
    monkeypatch.setattr(
        ai_catalog, "check_server_provider_grant", AsyncMock(return_value=None)
    )


# ---------------------------------------------------------------------------
# 1. Settings registration, defaults, normalization, and deny-list
# ---------------------------------------------------------------------------


def test_support_chat_settings_defaults_hidden_and_normalized(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Support Chat settings are hidden from /api/default-server-settings
    defaults = client.get("/api/default-server-settings", headers=_admin_headers())
    assert defaults.status_code == 200
    body = defaults.json()
    for key in (
        "enable_support_chat",
        "support_chat_provider",
        "support_chat_model",
        "support_chat_thinking_level",
        "support_chat_allow_writes",
    ):
        assert key not in body

    # Provider normalization (strip + lowercase) with no fallback to AI_PROVIDER
    monkeypatch.setenv("AI_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_MODEL", "claude-sonnet-4")
    monkeypatch.setenv("SUPPORT_CHAT_PROVIDER", "  Anthropic  ")
    clear_settings_cache()
    s = get_settings()
    assert s.support_chat_provider == "anthropic"
    assert s.support_chat_model == ""  # never falls back to ai_model


def test_support_chat_blocked_settings_completeness() -> None:
    blocked = settings_registry.SUPPORT_CHAT_BLOCKED_SETTINGS
    # Every sensitive, server-only, derived, Auth & Security, Greenwave auth/TLS/path,
    # governance, and analysis_repos/fix_target_repos key
    assert settings_registry.SENSITIVE_SETTINGS <= blocked
    assert settings_registry.SERVER_ONLY_SETTINGS <= blocked
    assert settings_registry.DERIVED_SETTINGS <= blocked
    assert set(settings_registry.SETTINGS_CATEGORIES["Auth & Security"]) <= blocked
    assert settings_registry.GREENWAVE_SUPPORT_CHAT_BLOCKED_SETTINGS <= blocked
    assert {
        "enable_support_chat",
        "support_chat_allow_writes",
        "support_chat_provider",
        "support_chat_model",
        "support_chat_thinking_level",
        "analysis_repos",
        "fix_target_repos",
    } <= blocked
    for key in (
        "admin_key",
        "github_token",
        "session_ttl_hours",
        "analysis_repos",
        "fix_target_repos",
        "enable_support_chat",
    ):
        assert settings_registry.is_support_chat_setting_blocked(key) is True
    assert settings_registry.is_support_chat_setting_blocked("jenkins_timeout") is False


@pytest.mark.parametrize(
    "key", sorted(settings_registry.GREENWAVE_SUPPORT_CHAT_BLOCKED_SETTINGS)
)
def test_support_chat_blocks_greenwave_auth_tls_and_path_settings(key: str) -> None:
    assert key in settings_registry.SUPPORT_CHAT_BLOCKED_SETTINGS
    assert settings_registry.is_support_chat_setting_blocked(key) is True


@pytest.mark.parametrize(
    "key", sorted(settings_registry.GREENWAVE_CREDENTIAL_PATH_SETTINGS)
)
def test_support_chat_redacts_greenwave_credential_paths(key: str) -> None:
    raw_path = f"/etc/rootcoz/secrets/{key}.pem"
    sanitized = support_chat.sanitize_settings_for_support_chat(
        [
            {
                "key": key,
                "label": key,
                "category": "Results exporters",
                "value": raw_path,
                "default": "/etc/pki/default.pem",
                "is_set": True,
                "source": "db",
                "sensitive": False,
                "restart_required": False,
            }
        ]
    )
    assert len(sanitized) == 1
    entry = sanitized[0]
    assert entry["key"] == key
    assert entry["is_set"] is True
    assert "value" not in entry
    assert "default" not in entry
    assert raw_path not in json.dumps(entry)
    assert "/etc/pki/default.pem" not in json.dumps(entry)


# ---------------------------------------------------------------------------
# 2. Access control, disabled state, and explicit provider/model enforcement
# ---------------------------------------------------------------------------


def test_non_admin_forbidden_on_all_support_chat_routes(client: TestClient) -> None:
    _, raw_key = asyncio.run(storage.create_user("reviewer1", role="reviewer"))
    user_headers = {"Authorization": f"Bearer {raw_key}"}

    for method, path in (
        ("GET", "/api/admin/support-chat/config"),
        ("GET", "/api/admin/support-chat"),
        ("POST", "/api/admin/support-chat/init"),
        ("POST", "/api/admin/support-chat"),
        ("POST", "/api/admin/support-chat/abort"),
        ("DELETE", "/api/admin/support-chat"),
        ("GET", "/api/admin/support-chat/proposals"),
        ("POST", f"/api/admin/support-chat/proposals/{uuid.uuid4()}/apply"),
        ("POST", f"/api/admin/support-chat/proposals/{uuid.uuid4()}/cancel"),
    ):
        kwargs = (
            {"json": {"message": "hi"}}
            if path == "/api/admin/support-chat" and method == "POST"
            else {}
        )
        resp = client.request(method, path, headers=user_headers, **kwargs)
        assert resp.status_code == 403, (method, path, resp.status_code)


def test_disabled_and_unconfigured_support_chat_refusals(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Default: disabled
    cfg = client.get("/api/admin/support-chat/config", headers=_admin_headers())
    assert cfg.status_code == 200
    assert cfg.json() == {
        "enabled": False,
        "configured": False,
        "provider": "",
        "model": "",
        "thinking_level": "off",
        "allow_writes": False,
    }

    init_disabled = client.post(
        "/api/admin/support-chat/init", headers=_admin_headers()
    )
    assert init_disabled.status_code == 403
    send_disabled = client.post(
        "/api/admin/support-chat",
        headers=_admin_headers(),
        json={"message": "hello"},
    )
    assert send_disabled.status_code == 403

    # Enable WITHOUT provider/model via PUT is rejected at the settings boundary (400).
    monkeypatch.setenv("AI_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_MODEL", "claude-sonnet-4")
    clear_settings_cache()
    bad_put = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"enable_support_chat": "true"}},
    )
    assert bad_put.status_code == 400

    # Even when ENABLE_SUPPORT_CHAT=true arrives via env without provider/model,
    # runtime init/send still refuse with 400 (no fallback to AI_PROVIDER/AI_MODEL).
    monkeypatch.setenv("ENABLE_SUPPORT_CHAT", "true")
    clear_settings_cache()

    init_unset = client.post("/api/admin/support-chat/init", headers=_admin_headers())
    assert init_unset.status_code == 400
    assert "Server Settings" in init_unset.json()["detail"]

    send_unset = client.post(
        "/api/admin/support-chat",
        headers=_admin_headers(),
        json={"message": "hello"},
    )
    assert send_unset.status_code == 400
    assert "Server Settings" in send_unset.json()["detail"]


# ---------------------------------------------------------------------------
# 3. Explicit tools=[] + isolated cwd on init, turn, and lost-session rebuild
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_support_chat_passes_explicit_empty_tools_and_isolated_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "data" / "rootcoz.db")
    (tmp_path / "data").mkdir(parents=True)
    await storage.init_db()
    _mock_server_catalog(monkeypatch)

    cwd = support_chat.ensure_support_chat_cwd()
    assert cwd == (tmp_path / "data" / "support-chat-cwd").resolve()
    assert cwd.is_dir()
    assert not (cwd / ".pi").exists()

    # 1. init_support_chat_session -> create_session_safely gets tools=[] and isolated cwd
    captured_create: list[dict] = []

    async def fake_create_session(sidecar_client, **kwargs):
        captured_create.append(kwargs)
        return "sid-init-1"

    monkeypatch.setattr(chat_engine, "create_session_safely", fake_create_session)
    monkeypatch.setattr(chat_engine, "get_sidecar_client", MagicMock())
    monkeypatch.setattr(
        ai_client,
        "server_provider_key_with_generation",
        AsyncMock(return_value=(None, None)),
    )

    sid = await support_chat.init_support_chat_session(
        ai_provider="anthropic",
        ai_model="claude-sonnet-4",
        cwd=cwd,
        allow_writes=False,
        custom_tools=[],
    )
    assert sid == "sid-init-1"
    assert len(captured_create) == 1
    assert captured_create[0]["tools"] == []
    assert captured_create[0]["cwd"] == str(cwd)

    # 2. support_chat_with_ai -> initial call AND lost-session rebuild BOTH pass tools=[]
    captured_calls: list[dict] = []

    async def fake_call_ai(prompt, **kwargs):
        captured_calls.append(kwargs)
        if len(captured_calls) == 1:
            # Simulate lost session -> triggers rebuild branch
            res = ai_client.AIResult(
                success=False,
                text="Session not found",
            )
            res.credential_source = "server"  # type: ignore[attr-defined]
            res.record_usage = AsyncMock()  # type: ignore[method-assign]
            return res
        res = ai_client.AIResult(
            success=True,
            text="Recovered answer",
            session_id="sid-rebuilt",
        )
        res.credential_source = "server"  # type: ignore[attr-defined]
        res.record_usage = AsyncMock()  # type: ignore[method-assign]
        return res

    monkeypatch.setattr(chat_engine, "call_ai", fake_call_ai)
    ok, text, new_sid = await support_chat.support_chat_with_ai(
        message="check settings",
        history=[],
        ai_provider="anthropic",
        ai_model="claude-sonnet-4",
        cwd=cwd,
        allow_writes=False,
        session_id="sid-lost",
        custom_tools=[],
    )
    assert (ok, text, new_sid) == (True, "Recovered answer", "sid-rebuilt")
    assert len(captured_calls) == 2
    # Rebuild call MUST explicitly pass tools=[] (not omitted, not CHAT_BUILTIN_TOOLS)
    assert captured_calls[1]["tools"] == []
    assert captured_calls[1]["cwd"] == str(cwd)
    assert captured_calls[1]["pinned_credential_source"] == "server"
    assert captured_calls[1]["force_credential_source"] is True

    # 3. Fresh call with session_id=None ALSO passes tools=[]
    captured_calls.clear()

    async def fake_call_ai_fresh(prompt, **kwargs):
        captured_calls.append(kwargs)
        res = ai_client.AIResult(
            success=True, text="Fresh answer", session_id="sid-fresh"
        )
        res.record_usage = AsyncMock()  # type: ignore[method-assign]
        return res

    monkeypatch.setattr(chat_engine, "call_ai", fake_call_ai_fresh)
    ok2, text2, sid2 = await support_chat.support_chat_with_ai(
        message="hello",
        history=[],
        ai_provider="anthropic",
        ai_model="claude-sonnet-4",
        cwd=cwd,
        allow_writes=False,
        session_id=None,
        custom_tools=[],
    )
    assert (ok2, text2, sid2) == (True, "Fresh answer", "sid-fresh")
    assert captured_calls[0]["tools"] == []


# ---------------------------------------------------------------------------
# 4. Dedicated per-turn token isolation (never is_ai_session=True)
# ---------------------------------------------------------------------------


def test_dedicated_support_token_auth_isolation(client: TestClient) -> None:
    _enable_support_chat(client, allow_writes=False)

    # 1. Anonymous, regular admin Bearer, and is_ai_session=True token are ALL rejected on /api/internal/support-chat/*
    anon = client.get("/api/internal/support-chat/settings")
    assert anon.status_code == 403

    admin_bearer = client.get(
        "/api/internal/support-chat/settings", headers=_admin_headers()
    )
    assert admin_bearer.status_code == 403

    ai_session_token = asyncio.run(
        storage.create_session("admin", is_admin=True, role="admin", is_ai_session=True)
    )
    ai_resp = client.get(
        "/api/internal/support-chat/settings",
        headers={"Authorization": f"Bearer {ai_session_token}"},
    )
    assert ai_resp.status_code == 403

    # 2. Valid X-Rootcoz-Support-Token succeeds on internal route
    support_tok = support_chat.mint_support_tool_token(
        username="admin",
        session_version="v1",
        assistant_msg_id=1,
        allow_writes=False,
    )
    ok = client.get(
        "/api/internal/support-chat/settings",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: support_tok},
    )
    assert ok.status_code == 200

    # 3. Support token is REJECTED on regular admin/user routes (never grants session access)
    rejected_admin = client.get(
        "/api/admin/settings",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: support_tok},
    )
    assert rejected_admin.status_code == 403
    rejected_user = client.get(
        "/api/results",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: support_tok},
    )
    assert rejected_user.status_code == 401

    # 4. Revoked token immediately rejected with 403
    assert support_chat.revoke_support_tool_token(support_tok) is True
    after_revoke = client.get(
        "/api/internal/support-chat/settings",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: support_tok},
    )
    assert after_revoke.status_code == 403


def test_support_token_revoked_on_admin_demotion_and_user_deletion(
    client: TestClient,
) -> None:
    _enable_support_chat(client, allow_writes=True)
    asyncio.run(storage.create_admin_user("admin2"))

    tok = support_chat.mint_support_tool_token(
        username="admin2",
        session_version="v1",
        assistant_msg_id=1,
        allow_writes=True,
    )
    # Demote admin2 -> reviewer: token must be revoked immediately
    demote = client.put(
        "/api/admin/users/admin2/role",
        headers=_admin_headers(),
        json={"role": "reviewer"},
    )
    assert demote.status_code == 200
    assert support_chat.resolve_support_tool_token(tok) is None

    # Re-promote, create a proposal and mint a token, then delete admin2
    promote = client.put(
        "/api/admin/users/admin2/role",
        headers=_admin_headers(),
        json={"role": "admin"},
    )
    assert promote.status_code == 200
    tok2 = support_chat.mint_support_tool_token(
        username="admin2",
        session_version="v1",
        assistant_msg_id=2,
        allow_writes=True,
    )
    asyncio.run(
        storage.create_support_chat_proposal(
            username="admin2",
            session_version="v1",
            assistant_message_id=2,
            setting_key="jenkins_timeout",
            action="set",
            current_value="30",
            current_source="default",
            proposed_value="45",
        )
    )
    deleted = client.delete("/api/admin/users/admin2", headers=_admin_headers())
    assert deleted.status_code == 200
    assert support_chat.resolve_support_tool_token(tok2) is None
    assert asyncio.run(storage.list_support_chat_proposals("admin2")) == []


# ---------------------------------------------------------------------------
# 5. Path-jail security (traversal, symlinks, dotfiles, ReDoS, pagination)
# ---------------------------------------------------------------------------


def test_repo_path_jail_blocks_traversal_dotfiles_symlinks_and_disallowed_types(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "src" / "rootcoz").mkdir(parents=True)
    (repo / "frontend" / "src").mkdir(parents=True)
    (repo / "secret_dir").mkdir(parents=True)

    (repo / "docs" / "guide.md").write_text(
        "# RootCoz Guide\nhello (a+)+ world\n", encoding="utf-8"
    )
    (repo / "docs" / "nav.json").write_text('{"items": []}\n', encoding="utf-8")
    (repo / "docs" / ".env").write_text("SECRET=should_never_leak\n", encoding="utf-8")
    (repo / "docs" / "script.sh").write_text("echo nope\n", encoding="utf-8")
    (repo / "src" / "rootcoz" / "mod.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / "frontend" / "src" / "App.tsx").write_text(
        "export const x = 1;\n", encoding="utf-8"
    )
    (repo / "secret_dir" / "passwords.md").write_text(
        "TOP_SECRET=123\n", encoding="utf-8"
    )

    # Symlinks inside allowed roots pointing outside
    os.symlink(repo / "secret_dir" / "passwords.md", repo / "docs" / "escape.md")
    os.symlink(repo / "secret_dir", repo / "docs" / "linked_dir")

    # list_repo_files returns ONLY allowlisted files (zero dotfiles, zero symlinks, zero .sh)
    listed = support_chat.list_repo_files("", repo_root=repo)
    assert listed["files"] == [
        "docs/guide.md",
        "docs/nav.json",
        "frontend/src/App.tsx",
        "src/rootcoz/mod.py",
    ]

    # Traversal, NUL, absolute, dotfile, symlink, disallowed ext all rejected
    for bad in (
        "../secret_dir/passwords.md",
        "docs/../secret_dir/passwords.md",
        "/etc/passwd",
        "docs/guide.md\x00.txt",
        "docs/.env",
        "docs/.git/config",
        "docs/escape.md",
        "docs/linked_dir/passwords.md",
        "docs/script.sh",
        "secret_dir/passwords.md",
    ):
        with pytest.raises(ValueError):
            support_chat.read_repo_file(bad, repo_root=repo)

    # Literal substring search (immune to regex ReDoS patterns)
    start = time.monotonic()
    res = support_chat.search_repo("(a+)+", repo_root=repo)
    assert time.monotonic() - start < 1.0
    assert len(res["matches"]) == 1
    assert res["matches"][0]["path"] == "docs/guide.md"
    assert res["matches"][0]["line"] == 2

    # Query length cap (>200 chars rejected)
    with pytest.raises(ValueError):
        support_chat.search_repo("a" * 201, repo_root=repo)

    # Pagination & 400-line / 64 KB cap
    big_lines = "\n".join(f"line-{i:04d}" for i in range(1, 501))
    (repo / "docs" / "big.md").write_text(big_lines, encoding="utf-8")
    page1 = support_chat.read_repo_file(
        "docs/big.md", offset=1, limit=500, repo_root=repo
    )
    assert page1["limit"] == 400
    assert page1["truncated"] is True
    assert page1["next_offset"] == 401
    assert len(page1["content"].splitlines()) == 400


# ---------------------------------------------------------------------------
# 6. Sanitized list_server_settings (zero plaintext/dots + URL token scrubbing)
# ---------------------------------------------------------------------------


def test_list_server_settings_scrubs_secrets_and_url_userinfo(
    client: TestClient,
) -> None:
    _enable_support_chat(client, allow_writes=False)
    secret_tok = "ghp_super_secret_token_999"  # pragma: allowlist secret
    repo_tok = "glpat_embedded_repo_tok_888"  # pragma: allowlist secret
    saved = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "github_token": secret_tok,
                "tests_repo_url": "https://user:pass123@github.com/org/tests.git",  # pragma: allowlist secret
                "analysis_repos": f"extra:https://u:p@github.com/org/extra.git:main@{repo_tok}",  # pragma: allowlist secret
            }
        },
    )
    assert saved.status_code == 200, saved.text

    tok = support_chat.mint_support_tool_token(
        username="admin",
        session_version="v1",
        assistant_msg_id=1,
        allow_writes=False,
    )
    resp = client.get(
        "/api/internal/support-chat/settings",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok},
    )
    assert resp.status_code == 200
    raw_text = resp.text
    assert secret_tok not in raw_text
    assert repo_tok not in raw_text
    assert "pass123" not in raw_text
    assert "••••" not in raw_text

    by_key = {row["key"]: row for row in resp.json()["settings"]}
    # Sensitive setting: ONLY the 7 permitted keys (no value, no section_label, no description)
    assert set(by_key["github_token"].keys()) == {
        "key",
        "label",
        "category",
        "sensitive",
        "is_set",
        "source",
        "restart_required",
    }
    assert by_key["github_token"]["sensitive"] is True
    assert by_key["github_token"]["is_set"] is True
    assert "value" not in by_key["github_token"]
    # Non-sensitive URL & analysis_repos scrubbed
    assert "pass123" not in by_key["tests_repo_url"]["value"]
    assert repo_tok not in by_key["analysis_repos"]["value"]
    assert by_key["analysis_repos"]["blocked_from_proposals"] is True

    # Free-text search filter on /api/internal/support-chat/settings (#1)
    search_resp = client.get(
        "/api/internal/support-chat/settings",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok},
        params={"search": "jenkins timeout"},
    )
    assert search_resp.status_code == 200
    found_keys = {row["key"] for row in search_resp.json()["settings"]}
    assert "jenkins_timeout" in found_keys
    assert "github_token" not in found_keys


# ---------------------------------------------------------------------------
# 7. Proposals: R/W gate, blocked settings, apply/cancel, drift 409, cross-admin 404, CSRF
# ---------------------------------------------------------------------------


def test_proposals_write_gate_and_blocked_settings(client: TestClient) -> None:
    _enable_support_chat(client, allow_writes=False)

    # Read-only mode: custom tools omit propose_* AND endpoint returns 403
    ro_tools = support_chat.build_support_custom_tools(
        server_url="http://127.0.0.1:8000", support_token="tok", allow_writes=False
    )
    ro_names = {t["name"] for t in ro_tools}
    assert "propose_setting_change" not in ro_names
    assert "propose_setting_reset" not in ro_names

    rw_tools = support_chat.build_support_custom_tools(
        server_url="http://127.0.0.1:8000", support_token="tok", allow_writes=True
    )
    rw_names = {t["name"] for t in rw_tools}
    assert {"propose_setting_change", "propose_setting_reset"} <= rw_names

    tok_ro = support_chat.mint_support_tool_token(
        username="admin", session_version="v1", assistant_msg_id=1, allow_writes=False
    )
    refused = client.post(
        "/api/internal/support-chat/proposals/set",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok_ro},
        json={"key": "jenkins_timeout", "value": "60", "reason": "test"},
    )
    assert refused.status_code == 403

    # Turn R/W on -> blocked settings STILL refused with 403
    _enable_support_chat(client, allow_writes=True)
    tok_rw = support_chat.mint_support_tool_token(
        username="admin", session_version="v1", assistant_msg_id=2, allow_writes=True
    )
    for blocked_key in (
        "github_token",
        "admin_key",
        "sidecar_url",
        "session_ttl_hours",
        "enable_support_chat",
        "support_chat_allow_writes",
        "analysis_repos",
        "fix_target_repos",
    ):
        resp = client.post(
            "/api/internal/support-chat/proposals/set",
            headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok_rw},
            json={"key": blocked_key, "value": "123", "reason": "nope"},
        )
        assert resp.status_code == 403, (blocked_key, resp.status_code)


def test_proposal_apply_reset_drift_cancel_cross_admin_and_csrf(
    client: TestClient,
) -> None:
    _enable_support_chat(client, allow_writes=True)
    # Match the admin's current Support Chat session version (no active session yet)
    current_ver = client.get(
        "/api/admin/support-chat", headers=_admin_headers()
    ).json()["active_session_version"]
    tok = support_chat.mint_support_tool_token(
        username="admin",
        session_version=current_ver,
        assistant_msg_id=10,
        allow_writes=True,
    )

    # 1. Create a valid set proposal
    created = client.post(
        "/api/internal/support-chat/proposals/set",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok},
        json={"key": "jenkins_timeout", "value": "90", "reason": "Slow Jenkins"},
    )
    assert created.status_code == 200, created.text
    prop = created.json()["proposal"]
    pid = prop["id"]
    assert prop["status"] == "pending"
    assert prop["setting_key"] == "jenkins_timeout"
    assert prop["setting_label"] == "Jenkins timeout"
    assert prop["proposed_value"] == "90"
    assert "current_value_hash" not in prop

    # 1b. Default proposal TTL is 15 minutes (<= 960s, not 1800s) (#2)
    from datetime import datetime

    created_dt = datetime.strptime(prop["created_at"], "%Y-%m-%d %H:%M:%S")
    expires_dt = datetime.strptime(prop["expires_at"], "%Y-%m-%d %H:%M:%S")
    ttl_delta = (expires_dt - created_dt).total_seconds()
    assert 840 <= ttl_delta <= 960, f"expected ~900s TTL, got {ttl_delta}s"

    # 1c. Ended/mismatched session_version proposal cannot be applied -> 409 (#7)
    stale_sess = asyncio.run(
        storage.create_support_chat_proposal(
            username="admin",
            session_version="ended-session-version",
            assistant_message_id=10,
            setting_key="jenkins_timeout",
            action="set",
            current_value="30",
            current_value_hash=support_chat.snapshot_value_hash("30"),
            current_source="default",
            proposed_value="55",
        )
    )
    stale_apply = client.post(
        f"/api/admin/support-chat/proposals/{stale_sess['id']}/apply",
        headers=_admin_headers(),
    )
    assert stale_apply.status_code == 409
    assert "ended or replaced" in stale_apply.json()["detail"].lower()

    # 2. Cross-admin apply/cancel -> 404 (IDOR protection)
    _, other_key = asyncio.run(storage.create_admin_user("admin_other"))
    other_headers = {"Authorization": f"Bearer {other_key}"}
    assert (
        client.post(
            f"/api/admin/support-chat/proposals/{pid}/apply", headers=other_headers
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/admin/support-chat/proposals/{pid}/cancel", headers=other_headers
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/admin/support-chat/proposals/{uuid.uuid4()}/apply",
            headers=_admin_headers(),
        ).status_code
        == 404
    )

    # 3. Same-origin CSRF check on cookie-authenticated apply
    cookie_token = asyncio.run(
        storage.create_session("admin", is_admin=True, role="admin")
    )
    csrf_fail = client.post(
        f"/api/admin/support-chat/proposals/{pid}/apply",
        cookies={"rootcoz_session": cookie_token},
    )
    assert csrf_fail.status_code == 403

    # 4. Same-origin cookie apply succeeds, updates setting, writes audit row
    applied = client.post(
        f"/api/admin/support-chat/proposals/{pid}/apply",
        cookies={"rootcoz_session": cookie_token},
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied"] is True
    assert applied.json()["proposal"]["status"] == "applied"
    clear_settings_cache()
    assert get_settings().jenkins_timeout == 90

    # Double-apply -> 409
    double_apply = client.post(
        f"/api/admin/support-chat/proposals/{pid}/apply",
        headers=_admin_headers(),
    )
    assert double_apply.status_code == 409

    # 5. Optimistic drift detection -> 409 and reverts status to 'pending'
    p2_resp = client.post(
        "/api/internal/support-chat/proposals/set",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok},
        json={"key": "jenkins_timeout", "value": "120", "reason": "Higher timeout"},
    )
    p2_id = p2_resp.json()["proposal"]["id"]
    # Admin modifies jenkins_timeout out-of-band before clicking Apply
    client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": {"jenkins_timeout": "75"}},
    )
    drift = client.post(
        f"/api/admin/support-chat/proposals/{p2_id}/apply",
        headers=_admin_headers(),
    )
    assert drift.status_code == 409
    reverted = asyncio.run(storage.get_support_chat_proposal(p2_id, "admin"))
    assert reverted is not None and reverted["status"] == "pending"

    # 6. Cancel p2 -> 'cancelled'
    cancelled = client.post(
        f"/api/admin/support-chat/proposals/{p2_id}/cancel",
        headers=_admin_headers(),
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["proposal"]["status"] == "cancelled"

    # 7. Reset proposal -> removes DB override
    reset_prop = client.post(
        "/api/internal/support-chat/proposals/reset",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok},
        json={"key": "jenkins_timeout", "reason": "Back to default"},
    )
    assert reset_prop.status_code == 200, reset_prop.text
    r_id = reset_prop.json()["proposal"]["id"]
    reset_applied = client.post(
        f"/api/admin/support-chat/proposals/{r_id}/apply",
        headers=_admin_headers(),
    )
    assert reset_applied.status_code == 200
    assert reset_applied.json()["proposal"]["status"] == "applied"
    clear_settings_cache()
    assert get_settings().jenkins_timeout == 30

    # 8. Blocked setting re-checked at apply time (defense-in-depth)
    injected = asyncio.run(
        storage.create_support_chat_proposal(
            username="admin",
            session_version=current_ver,
            assistant_message_id=10,
            setting_key="session_ttl_hours",
            action="set",
            current_value="24",
            current_value_hash=support_chat.snapshot_value_hash("24"),
            current_source="default",
            proposed_value="999",
        )
    )
    blocked_apply = client.post(
        f"/api/admin/support-chat/proposals/{injected['id']}/apply",
        headers=_admin_headers(),
    )
    assert blocked_apply.status_code == 403

    # 9. URLs carrying userinfo, query strings, or fragments are refused on set AND reset (#5, #7)
    for secret_url in (
        "https://user:pass@jenkins.example.com",  # pragma: allowlist secret
        "https://jenkins.example.com/view?token=secret123",  # pragma: allowlist secret
        "https://jenkins.example.com/view#access_token=abc",  # pragma: allowlist secret
    ):
        cred_prop = client.post(
            "/api/internal/support-chat/proposals/set",
            headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok},
            json={"key": "jenkins_url", "value": secret_url, "reason": "test"},
        )
        assert cred_prop.status_code == 400

    # Clean URL proposals succeed and apply verbatim
    url_prop = client.post(
        "/api/internal/support-chat/proposals/set",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok},
        json={
            "key": "jenkins_url",
            "value": "https://jenkins.example.com/ci",
            "reason": "Clean Jenkins URL",
        },
    )
    assert url_prop.status_code == 200, url_prop.text
    assert (
        url_prop.json()["proposal"]["proposed_value"]
        == "https://jenkins.example.com/ci"
    )
    url_applied = client.post(
        f"/api/admin/support-chat/proposals/{url_prop.json()['proposal']['id']}/apply",
        headers=_admin_headers(),
    )
    assert url_applied.status_code == 200
    clear_settings_cache()
    assert get_settings().jenkins_url == "https://jenkins.example.com/ci"

    # Reset proposal is ALSO refused (403) when live DB override contains URL credentials (#7)
    client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={
            "settings": {
                "jenkins_url": "https://u:p@jenkins.example.com/ci"  # pragma: allowlist secret
            }
        },
    )
    cred_reset = client.post(
        "/api/internal/support-chat/proposals/reset",
        headers={support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok},
        json={"key": "jenkins_url", "reason": "reset credentialed url"},
    )
    assert cred_reset.status_code == 403

    # Verify audit trail recorded proposal create/apply/cancel actions
    audit_page = asyncio.run(storage.list_audit_events(limit=50))
    actions = {row["action"] for row in audit_page["events"]}
    assert "support_chat.proposal_create" in actions
    assert "support_chat.proposal_apply" in actions
    assert "support_chat.proposal_cancel" in actions


# ---------------------------------------------------------------------------
# 8. End-to-end turn flow: init, send, auto-reinit, history, clear, abort
# ---------------------------------------------------------------------------


def test_support_chat_init_send_history_abort_and_clear(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_support_chat(
        client, provider="anthropic", model="claude-sonnet-4", allow_writes=False
    )
    _mock_server_catalog(monkeypatch, provider="anthropic", model="claude-sonnet-4")

    init_tools_seen: list[list[dict]] = []

    async def fake_init_session(**kwargs):
        init_tools_seen.append(kwargs.get("custom_tools") or [])
        await storage.save_ai_session_source(
            "sup-sid-1", "admin", kwargs["ai_provider"], "server"
        )
        return "sup-sid-1"

    monkeypatch.setattr(support_chat, "init_support_chat_session", fake_init_session)

    seen_tokens: list[str] = []
    seen_session_ids: list[str | None] = []

    async def fake_support_chat_with_ai(**kwargs):
        tools = kwargs.get("custom_tools") or []
        assert tools, "expected custom tools on Support Chat turn"
        tok = tools[0]["http"]["headers"][support_chat.SUPPORT_TOOL_TOKEN_HEADER]
        seen_tokens.append(tok)
        seen_session_ids.append(kwargs.get("session_id"))
        assert support_chat.resolve_support_tool_token(tok) is not None
        # Resumes the existing sidecar session so streaming & abort target it (#4, #21, #24)
        return (
            True,
            "Support reply from docs/guide.md",
            kwargs.get("session_id") or "sup-sid-1",
        )

    monkeypatch.setattr(support_chat, "support_chat_with_ai", fake_support_chat_with_ai)

    init_resp = client.post("/api/admin/support-chat/init", headers=_admin_headers())
    assert init_resp.status_code == 200
    assert init_resp.json()["ready"] is True
    assert init_resp.json()["session_id"] == "sup-sid-1"
    assert init_resp.json()["active_session_version"]
    assert init_tools_seen and init_tools_seen[0], (
        "init must register Support Chat custom tools"
    )
    # Between init and send, the session token MUST be disarmed (cannot call internal tools)
    init_tok = init_tools_seen[0][0]["http"]["headers"][
        support_chat.SUPPORT_TOOL_TOKEN_HEADER
    ]
    assert support_chat.resolve_support_tool_token(init_tok) is None

    send_resp = client.post(
        "/api/admin/support-chat",
        headers=_admin_headers(),
        json={"message": "How do I configure Prow?"},
    )
    assert send_resp.status_code == 202

    # Turn resumed sup-sid-1 (streaming & session_version preserved) and disarmed token after turn
    assert seen_session_ids == ["sup-sid-1"]
    assert len(seen_tokens) == 1
    assert seen_tokens[0] == init_tok
    assert support_chat.resolve_support_tool_token(seen_tokens[0]) is None
    assert support_chat.has_support_session_token("sup-sid-1") is True

    # History returns messages, proposals, active_session_version, processing, config
    hist = client.get("/api/admin/support-chat", headers=_admin_headers())
    assert hist.status_code == 200
    data = hist.json()
    assert len(data["messages"]) == 2
    assert data["messages"][1]["content"] == "Support reply from docs/guide.md"
    assert data["processing"] is False
    assert data["config"]["enabled"] is True
    version = data["active_session_version"]
    assert version

    # Clear with wrong If-Match -> 409; with right If-Match -> 200
    bad_clear = client.delete(
        "/api/admin/support-chat",
        headers={**_admin_headers(), "If-Match": "wrong-version"},
    )
    assert bad_clear.status_code == 409

    good_clear = client.delete(
        "/api/admin/support-chat",
        headers={**_admin_headers(), "If-Match": version},
    )
    assert good_clear.status_code == 200
    assert good_clear.json()["deleted"] >= 2

    # Abort endpoint works cleanly
    abort_resp = client.post("/api/admin/support-chat/abort", headers=_admin_headers())
    assert abort_resp.status_code == 200
    assert "aborted" in abort_resp.json()


def test_support_chat_system_prompt_rules() -> None:
    ro_prompt = support_chat.build_support_system_prompt(
        allow_writes=False, has_docs_site=True
    )
    assert "READ-ONLY" in ro_prompt
    assert "docs-site/llms.txt" in ro_prompt
    assert "docs-site/llms-full.txt" in ro_prompt
    assert "docs-site/search-index.json" in ro_prompt
    assert "/guide/<slug>.html" in ro_prompt
    assert "NEVER to external GitHub Pages" in ro_prompt
    assert "docs/<slug>.md" in ro_prompt
    assert "file:line" in ro_prompt
    assert "NEVER auto-create" in ro_prompt
    assert "NEVER discuss" in ro_prompt
    assert "NEVER ask" in ro_prompt

    fallback_prompt = support_chat.build_support_system_prompt(
        allow_writes=False, has_docs_site=False
    )
    assert "docs/nav.json" in fallback_prompt
    assert "docs/<slug>.md" in fallback_prompt
    assert "instead of inventing `/guide/<slug>.html`" in fallback_prompt

    rw_prompt = support_chat.build_support_system_prompt(
        allow_writes=True, has_docs_site=True
    )
    assert "propose_setting_change" in rw_prompt
    assert "propose_setting_reset" in rw_prompt
    assert "Apply/Cancel" in rw_prompt


def test_qodo_regression_guards_repo_root_query_params_crash_recovery_and_jira_probe(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #11: resolve_repo_root() with default repo_root=None finds the real repo checkout
    detected_root = support_chat.resolve_repo_root()
    assert (detected_root / "docs").is_dir()
    assert (detected_root / "src" / "rootcoz").is_dir()

    # #3 & #1: Every GET custom tool uses an explicit dict for query_params (never bool True)
    tools = support_chat.build_support_custom_tools(
        server_url="http://127.0.0.1:8000", support_token="tok", allow_writes=True
    )
    by_name = {t["name"]: t for t in tools}
    for name in (
        "list_repo_files",
        "search_repo",
        "read_repo_file",
        "list_server_settings",
        "list_ai_models",
    ):
        qp = by_name[name]["http"].get("query_params")
        assert isinstance(qp, dict), (
            f"{name} must declare dict query_params, got {qp!r}"
        )
    assert "search" in by_name["list_server_settings"]["parameters"]["properties"]
    assert (
        by_name["list_server_settings"]["http"]["query_params"]["search"] == "{search}"
    )

    # #3: Empty/unsubstituted template optional params do NOT 422 on internal repo endpoints
    _enable_support_chat(client, allow_writes=True)
    tok = support_chat.mint_support_tool_token(
        username="admin", session_version="v1", assistant_msg_id=1, allow_writes=True
    )
    headers = {support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok}
    r_empty = client.get(
        "/api/internal/support-chat/repo/list",
        headers=headers,
        params={"prefix": "{prefix}", "limit": "{limit}"},
    )
    assert r_empty.status_code == 200
    assert r_empty.json()["files"]

    # #15: Support Chat Jira test probe passes record_verified=False (read-only)
    import rootcoz.main as main_mod

    jira_calls: list[dict] = []

    async def fake_jira_test(settings, *, admin=False, record_verified=True):
        jira_calls.append({"admin": admin, "record_verified": record_verified})
        return {"ok": True, "message": "Jira connection successful"}

    monkeypatch.setattr(main_mod, "_test_jira_connection", fake_jira_test)
    r_jira = client.post("/api/internal/support-chat/test/jira", headers=headers)
    assert r_jira.status_code == 200
    assert jira_calls == [{"admin": True, "record_verified": False}]

    # #22: Crashed 'applying' proposal past stale threshold auto-recovers to 'pending'
    stuck = asyncio.run(
        storage.create_support_chat_proposal(
            username="admin",
            session_version="v1",
            assistant_message_id=1,
            setting_key="jenkins_timeout",
            action="set",
            current_value="30",
            current_value_hash=support_chat.snapshot_value_hash("30"),
            current_source="default",
            proposed_value="45",
        )
    )
    claimed = asyncio.run(
        storage.claim_support_chat_proposal_for_apply(stuck["id"], "admin")
    )
    assert claimed is not None and claimed["status"] == "applying"

    async def _backdate_applying(pid: str) -> None:
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE support_chat_proposals "
                "SET applying_at = datetime('now', '-120 seconds') WHERE id = ?",
                (pid,),
            )
            await db.commit()

    asyncio.run(_backdate_applying(stuck["id"]))

    # #3 (r2): An actively applying proposal is NOT falsely treated as crashed
    storage.mark_proposal_apply_active(stuck["id"])
    try:
        still_applying = asyncio.run(
            storage.get_support_chat_proposal(stuck["id"], "admin")
        )
        assert still_applying is not None and still_applying["status"] == "applying"
    finally:
        storage.unmark_proposal_apply_active(stuck["id"])

    # Once not active in-process, stale 'applying' recovers to 'pending'
    recovered = asyncio.run(storage.get_support_chat_proposal(stuck["id"], "admin"))
    assert recovered is not None and recovered["status"] == "pending"

    # #3 (r2): finalize_support_chat_proposal NEVER overwrites a cancelled row
    cancelled_row = asyncio.run(
        storage.cancel_support_chat_proposal(stuck["id"], "admin")
    )
    assert cancelled_row is not None and cancelled_row["status"] == "cancelled"
    assert (
        asyncio.run(
            storage.finalize_support_chat_proposal(stuck["id"], "admin", "applied")
        )
        is False
    )
    final_row = asyncio.run(storage.get_support_chat_proposal(stuck["id"], "admin"))
    assert final_row is not None and final_row["status"] == "cancelled"


@pytest.mark.asyncio
async def test_support_chat_replays_history_and_streams_on_rebuilt_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "data" / "rootcoz.db")
    (tmp_path / "data").mkdir(parents=True)
    await storage.init_db()
    cwd = support_chat.ensure_support_chat_cwd()

    # 1. replay_history=True includes prior turns while still sending to session_id + on_delta (#1 r2)
    captured: list[tuple[str, dict]] = []

    async def fake_call_ai(prompt, **kwargs):
        captured.append((prompt, kwargs))
        if len(captured) == 1 and kwargs.get("session_id") == "sid-expired":
            res = ai_client.AIResult(success=False, text="Session not found")
            res.credential_source = "server"  # type: ignore[attr-defined]
            res.record_usage = AsyncMock()  # type: ignore[method-assign]
            return res
        res = ai_client.AIResult(
            success=True,
            text="Recovered streamed reply",
            session_id=kwargs.get("session_id") or "sid-rebuilt",
        )
        res.credential_source = "server"  # type: ignore[attr-defined]
        res.record_usage = AsyncMock()  # type: ignore[method-assign]
        return res

    monkeypatch.setattr(chat_engine, "call_ai", fake_call_ai)
    deltas: list[str] = []
    history = [
        {"role": "user", "content": "Earlier admin question"},
        {"role": "assistant", "content": "Earlier assistant answer"},
    ]

    async def rebuild_fn() -> str | None:
        return "sid-rebuilt-live"

    ok, text, sid = await support_chat.support_chat_with_ai(
        message="Follow-up question",
        history=history,
        ai_provider="anthropic",
        ai_model="claude-sonnet-4",
        cwd=cwd,
        allow_writes=False,
        session_id="sid-expired",
        custom_tools=[],
        on_delta=deltas.append,
        replay_history=True,
        rebuild_session_fn=rebuild_fn,
    )
    assert (ok, text, sid) == (True, "Recovered streamed reply", "sid-rebuilt-live")
    assert len(captured) == 2
    # First call replayed history on the existing session_id
    assert "Earlier admin question" in captured[0][0]
    assert captured[0][1]["session_id"] == "sid-expired"
    # Lost-session retry used rebuilt session ID WITH on_delta streaming + history (#8 r2)
    assert "Earlier admin question" in captured[1][0]
    assert captured[1][1]["session_id"] == "sid-rebuilt-live"
    assert captured[1][1]["on_delta"] is not None

    # 2. Abort arriving during lost-session rebuild skips retry and never re-arms tools (#1 r3)
    captured.clear()
    aborted = False

    async def aborting_rebuild_fn() -> str | None:
        nonlocal aborted
        aborted = True
        return None

    ok_ab, text_ab, sid_ab = await support_chat.support_chat_with_ai(
        message="Stop mid-recovery",
        history=history,
        ai_provider="anthropic",
        ai_model="claude-sonnet-4",
        cwd=cwd,
        allow_writes=False,
        session_id="sid-expired",
        custom_tools=[],
        on_delta=deltas.append,
        replay_history=True,
        rebuild_session_fn=aborting_rebuild_fn,
        should_abort=lambda: aborted,
    )
    assert ok_ab is False
    assert "aborted" in text_ab.lower()
    assert sid_ab is None
    assert len(captured) == 1  # retry prompt was NEVER sent after abort

    # 3. Abort arriving during SSE event-stream handshake prevents POST /prompt (#1 r4)
    post_called = False
    handshake_aborted = False

    class _FakeStreamResp:
        def raise_for_status(self) -> None:
            pass

        async def __aenter__(self):
            nonlocal handshake_aborted
            handshake_aborted = True
            return self

        async def __aexit__(self, *_args):
            return False

    class _FakeHttpClient:
        timeout = 10.0

        def stream(self, *_args, **_kwargs):
            return _FakeStreamResp()

        async def post(self, *_args, **_kwargs):
            nonlocal post_called
            post_called = True
            raise AssertionError("POST /prompt must never run after Stop")

    fake_sidecar = MagicMock()
    fake_sidecar._client = _FakeHttpClient()
    stream_res = await ai_client._prompt_safely(
        fake_sidecar,
        "sid-rebuilt-live",
        "hello",
        10.0,
        on_delta=deltas.append,
        should_abort=lambda: handshake_aborted,
    )
    assert stream_res.success is False
    assert "aborted" in stream_res.text.lower()
    assert post_called is False


def test_docs_site_llms_artifacts_env_resolution_fallback_and_path_jail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "configuration-reference.md").write_text(
        "# Configuration Reference\nFallback markdown docs.\n", encoding="utf-8"
    )
    secret_dir = tmp_path / "outside"
    secret_dir.mkdir()
    (secret_dir / "secret.txt").write_text("TOP_SECRET\n", encoding="utf-8")

    # 1. Without docs-site or ROOTCOZ_DOCS_SITE_DIR -> falls back cleanly to docs/*.md
    assert support_chat._DEFAULT_CONTAINER_DOCS_SITE_DIR == Path(
        "/usr/share/rootcoz/docs-site"
    )
    monkeypatch.delenv(support_chat.DOCS_SITE_ENV_VAR, raising=False)
    assert support_chat.has_generated_docs_site(repo_root=repo) is False
    listed_no_site = support_chat.list_repo_files("", repo_root=repo)
    assert listed_no_site["files"] == ["docs/configuration-reference.md"]
    with pytest.raises(FileNotFoundError):
        support_chat.read_repo_file("docs-site/llms.txt", repo_root=repo)

    # 2. With ROOTCOZ_DOCS_SITE_DIR pointing at a generated docs-site directory
    docs_site = tmp_path / "generated-docs-site"
    docs_site.mkdir()
    (docs_site / "assets").mkdir()
    (docs_site / "sub").mkdir()
    (docs_site / "llms.txt").write_text(
        "# RootCoz Docs\n- [Configuration Reference](/guide/configuration-reference.html)\n",
        encoding="utf-8",
    )
    (docs_site / "llms-full.txt").write_text(
        "# Full Compiled Docs\nSupport Chat lives under Server Settings.\n",
        encoding="utf-8",
    )
    (docs_site / "search-index.json").write_text(
        '[{"slug":"configuration-reference","title":"Configuration Reference"}]\n',
        encoding="utf-8",
    )
    # Disallowed files & symlinks inside docs-site
    (docs_site / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (docs_site / "assets" / "app.js").write_text("console.log(1)\n", encoding="utf-8")
    (docs_site / "sub" / "llms.txt").write_text("nested\n", encoding="utf-8")
    (docs_site / ".env").write_text("SECRET=1\n", encoding="utf-8")
    os.symlink(secret_dir / "secret.txt", docs_site / "escape.txt")

    monkeypatch.setenv(support_chat.DOCS_SITE_ENV_VAR, str(docs_site))
    assert support_chat.has_generated_docs_site(repo_root=repo) is True

    listed = support_chat.list_repo_files("", repo_root=repo)
    assert listed["files"] == [
        "docs-site/llms-full.txt",
        "docs-site/llms.txt",
        "docs-site/search-index.json",
        "docs/configuration-reference.md",
    ]
    listed_only_site = support_chat.list_repo_files("docs-site", repo_root=repo)
    assert listed_only_site["files"] == [
        "docs-site/llms-full.txt",
        "docs-site/llms.txt",
        "docs-site/search-index.json",
    ]

    # Reading & searching the 3 allowlisted generated docs-site files works
    llms = support_chat.read_repo_file("docs-site/llms.txt", repo_root=repo)
    assert "/guide/configuration-reference.html" in llms["content"]
    full = support_chat.read_repo_file("docs-site/llms-full.txt", repo_root=repo)
    assert "Full Compiled Docs" in full["content"]
    idx = support_chat.read_repo_file("docs-site/search-index.json", repo_root=repo)
    assert "configuration-reference" in idx["content"]

    found = support_chat.search_repo(
        "Full Compiled Docs", path="docs-site", repo_root=repo
    )
    assert len(found["matches"]) == 1
    assert found["matches"][0]["path"] == "docs-site/llms-full.txt"

    # Path-jail rejects HTML, assets, subdirs, dotfiles, traversal, and symlinks
    for bad in (
        "docs-site/index.html",
        "docs-site/assets/app.js",
        "docs-site/sub/llms.txt",
        "docs-site/.env",
        "docs-site/../outside/secret.txt",
        "docs-site/escape.txt",
    ):
        with pytest.raises(ValueError):
            support_chat.read_repo_file(bad, repo_root=repo)

    # Symlinked llms.txt inside docs-site is rejected
    (docs_site / "llms.txt").unlink()
    os.symlink(secret_dir / "secret.txt", docs_site / "llms.txt")
    assert support_chat.has_generated_docs_site(repo_root=repo) is False
    with pytest.raises(ValueError):
        support_chat.read_repo_file("docs-site/llms.txt", repo_root=repo)
    assert (
        "docs-site/llms.txt"
        not in support_chat.list_repo_files("docs-site", repo_root=repo)["files"]
    )

    # Symlinked docs-site directory itself is rejected
    symlinked_site = tmp_path / "symlinked-docs-site"
    os.symlink(secret_dir, symlinked_site)
    monkeypatch.setenv(support_chat.DOCS_SITE_ENV_VAR, str(symlinked_site))
    assert support_chat.has_generated_docs_site(repo_root=repo) is False
    with pytest.raises(ValueError):
        support_chat.read_repo_file("docs-site/llms.txt", repo_root=repo)
    # Full repo listing silently skips broken/symlinked docs-site and still returns docs/*.md
    assert support_chat.list_repo_files("", repo_root=repo)["files"] == [
        "docs/configuration-reference.md"
    ]


def test_expired_proposal_and_internal_diagnostic_endpoints(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_support_chat(client, allow_writes=True)

    # Expired proposal (negative TTL) auto-marks as 'expired' and refuses apply/cancel with 409
    expired = asyncio.run(
        storage.create_support_chat_proposal(
            username="admin",
            session_version="ver-exp",
            assistant_message_id=99,
            setting_key="jenkins_timeout",
            action="set",
            current_value="30",
            current_source="default",
            proposed_value="45",
            ttl_seconds=-10,
        )
    )
    listed = client.get("/api/admin/support-chat/proposals", headers=_admin_headers())
    assert listed.status_code == 200
    assert listed.json()["proposals"][0]["status"] == "expired"

    assert (
        client.post(
            f"/api/admin/support-chat/proposals/{expired['id']}/apply",
            headers=_admin_headers(),
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/admin/support-chat/proposals/{expired['id']}/cancel",
            headers=_admin_headers(),
        ).status_code
        == 409
    )

    # Internal diagnostic routes via X-Rootcoz-Support-Token
    tok = support_chat.mint_support_tool_token(
        username="admin", session_version="v1", assistant_msg_id=1, allow_writes=True
    )
    headers = {support_chat.SUPPORT_TOOL_TOKEN_HEADER: tok}

    # Repo list / search / read against a temp repo root + generated docs-site
    fake_repo = tmp_path / "mini_repo"
    (fake_repo / "docs").mkdir(parents=True)
    (fake_repo / "docs" / "intro.md").write_text(
        "Welcome to RootCoz\n", encoding="utf-8"
    )
    fake_docs_site = tmp_path / "mini_docs_site"
    fake_docs_site.mkdir()
    (fake_docs_site / "llms.txt").write_text(
        "# Index\n- [Intro](/guide/intro.html)\n", encoding="utf-8"
    )
    (fake_docs_site / "index.html").write_text("<html></html>\n", encoding="utf-8")
    monkeypatch.setattr(
        support_chat, "resolve_repo_root", lambda repo_root=None: fake_repo
    )
    monkeypatch.setenv(support_chat.DOCS_SITE_ENV_VAR, str(fake_docs_site))

    r_list = client.get("/api/internal/support-chat/repo/list", headers=headers)
    assert r_list.status_code == 200
    assert r_list.json()["files"] == ["docs-site/llms.txt", "docs/intro.md"]

    r_llms = client.get(
        "/api/internal/support-chat/repo/read",
        headers=headers,
        params={"path": "docs-site/llms.txt"},
    )
    assert r_llms.status_code == 200
    assert "/guide/intro.html" in r_llms.json()["content"]

    r_html_blocked = client.get(
        "/api/internal/support-chat/repo/read",
        headers=headers,
        params={"path": "docs-site/index.html"},
    )
    assert r_html_blocked.status_code == 400

    r_search = client.get(
        "/api/internal/support-chat/repo/search",
        headers=headers,
        params={"query": "RootCoz"},
    )
    assert r_search.status_code == 200
    assert r_search.json()["matches"][0]["path"] == "docs/intro.md"

    r_read = client.get(
        "/api/internal/support-chat/repo/read",
        headers=headers,
        params={"path": "docs/intro.md"},
    )
    assert r_read.status_code == 200
    assert "Welcome to RootCoz" in r_read.json()["content"]

    r_trav = client.get(
        "/api/internal/support-chat/repo/read",
        headers=headers,
        params={"path": "../etc/passwd"},
    )
    assert r_trav.status_code == 400

    # Status route
    r_status = client.get("/api/internal/support-chat/status", headers=headers)
    assert r_status.status_code == 200

    # Unknown integration test -> 400
    r_test = client.post("/api/internal/support-chat/test/nonexistent", headers=headers)
    assert r_test.status_code == 400


@pytest.mark.asyncio
async def test_resolve_ai_selection_preferred_server_never_falls_back_to_user_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "pref.db")
    await storage.init_db()
    await storage.create_admin_user("alice")

    fake_catalog = ai_catalog.ScopedCatalog(
        providers={
            "anthropic": [
                {
                    "id": "claude-sonnet-4",
                    "verified": True,
                    "credential_sources": ["user", "server"],
                },
                {
                    "id": "user-only-model",
                    "verified": True,
                    "credential_sources": ["user"],
                },
            ]
        },
        provider_status={"anthropic": {"modelListingSupported": True}},
        rejected_user_keys=frozenset(),
    )
    monkeypatch.setattr(
        ai_catalog, "load_scoped_catalog", AsyncMock(return_value=fake_catalog)
    )
    monkeypatch.setattr(
        ai_catalog, "check_server_provider_grant", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(ai_client, "_get_model_catalog", AsyncMock(return_value=[]))

    # Even though 'user' is first in credential_sources, preferred_source="server" chooses 'server'
    sel = await ai_catalog.resolve_ai_selection(
        "anthropic", "claude-sonnet-4", username="alice", preferred_source="server"
    )
    assert sel.credential_source == "server"

    # A user-only model MUST fail under preferred_source="server" (never fall through to user key)
    with pytest.raises(ValueError):
        await ai_catalog.resolve_ai_selection(
            "anthropic", "user-only-model", username="alice", preferred_source="server"
        )


@pytest.mark.parametrize(
    ("catalog_snapshot", "expected_provider"),
    [
        ([{"provider": "EnMaaS", "id": "rits/zai-org/glm-5-3"}], "EnMaaS"),
        (None, "enmaas"),
        (
            [
                {"provider": "EnMaaS", "id": "rits/zai-org/glm-5-3"},
                {"provider": "enmaas", "id": "other-model"},
            ],
            "enmaas",
        ),
    ],
    ids=["warm-unique", "cold-cache", "ambiguous-case-variants"],
)
def test_support_chat_config_resolves_canonical_provider_casing_from_cached_catalog(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    catalog_snapshot: list[dict[str, str]] | None,
    expected_provider: str,
) -> None:
    """GET /api/admin/support-chat/config and history config match catalog casing."""
    _enable_support_chat(
        client,
        provider="EnMaaS",
        model="rits/zai-org/glm-5-3",
        allow_writes=False,
    )
    assert get_settings().support_chat_provider == "enmaas"

    network_discovery = AsyncMock(
        side_effect=AssertionError("support_chat_config_payload must not hit network")
    )
    monkeypatch.setattr(ai_client, "_get_model_catalog", network_discovery)
    monkeypatch.setattr(ai_client, "_model_catalog_cache", catalog_snapshot)

    cfg = client.get("/api/admin/support-chat/config", headers=_admin_headers())
    assert cfg.status_code == 200
    assert cfg.json() == {
        "enabled": True,
        "configured": True,
        "provider": expected_provider,
        "model": "rits/zai-org/glm-5-3",
        "allow_writes": False,
        "thinking_level": "off",
    }

    history = client.get("/api/admin/support-chat", headers=_admin_headers())
    assert history.status_code == 200
    assert history.json()["config"]["provider"] == expected_provider
    assert history.json()["config"]["model"] == "rits/zai-org/glm-5-3"
    network_discovery.assert_not_called()


@pytest.mark.parametrize(
    ("setup_enabled", "put_payload", "expected_status"),
    [
        (False, {"enable_support_chat": "true"}, 400),
        (False, {"support_chat_provider": "anthropic"}, 400),
        (False, {"support_chat_model": "claude-sonnet-4"}, 400),
        (
            False,
            {
                "enable_support_chat": "true",
                "support_chat_provider": "anthropic",
            },
            400,
        ),
        (
            False,
            {
                "enable_support_chat": "true",
                "support_chat_model": "claude-sonnet-4",
            },
            400,
        ),
        (
            False,
            {
                "enable_support_chat": "true",
                "support_chat_provider": "anthropic",
                "support_chat_model": "claude-sonnet-4",
            },
            200,
        ),
        (True, {"enable_support_chat": "false"}, 200),
        (True, {"support_chat_provider": ""}, 400),
        (True, {"support_chat_model": ""}, 400),
        (True, {"support_chat_provider": "", "support_chat_model": ""}, 400),
        (
            True,
            {"support_chat_provider": "openai", "support_chat_model": "gpt-5"},
            200,
        ),
    ],
    ids=[
        "enable-without-pair",
        "provider-without-model",
        "model-without-provider",
        "enable-provider-only",
        "enable-model-only",
        "atomic-enable-with-pair",
        "disable-when-enabled",
        "clear-provider-while-enabled",
        "clear-model-while-enabled",
        "clear-both-while-enabled",
        "switch-complete-pair-while-enabled",
    ],
)
def test_support_chat_settings_pairing_invariant_on_put_delete_and_import(
    client: TestClient,
    setup_enabled: bool,
    put_payload: dict[str, str],
    expected_status: int,
) -> None:
    """PUT, DELETE (reset), and import enforce atomic Support Chat enable + pair invariants."""
    if setup_enabled:
        _enable_support_chat(
            client, provider="anthropic", model="claude-sonnet-4", allow_writes=False
        )

    resp = client.put(
        "/api/admin/settings",
        headers=_admin_headers(),
        json={"settings": put_payload},
    )
    assert resp.status_code == expected_status, resp.text


@pytest.mark.parametrize(
    ("method", "path", "body", "expected_status"),
    [
        ("DELETE", "/api/admin/settings/support_chat_provider", None, 400),
        ("DELETE", "/api/admin/settings/support_chat_model", None, 400),
        ("DELETE", "/api/admin/settings/enable_support_chat", None, 200),
        (
            "POST",
            "/api/admin/settings/import",
            {
                "version": settings_registry.SETTINGS_EXPORT_VERSION,
                "settings": {
                    "enable_support_chat": "true",
                    "support_chat_provider": "",
                    "support_chat_model": "",
                },
            },
            400,
        ),
        (
            "POST",
            "/api/admin/settings/import",
            {
                "version": settings_registry.SETTINGS_EXPORT_VERSION,
                "settings": {"support_chat_provider": ""},
            },
            400,
        ),
    ],
    ids=[
        "reset-provider-while-active-refused",
        "reset-model-while-active-refused",
        "reset-enable-flag-allowed",
        "import-enabled-without-pair-refused-400",
        "import-half-cleared-pair-refused-400",
    ],
)
def test_support_chat_settings_reset_and_import_invariants(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, object] | None,
    expected_status: int,
) -> None:
    _enable_support_chat(
        client, provider="anthropic", model="claude-sonnet-4", allow_writes=False
    )
    kwargs = {"json": body} if body is not None else {}
    resp = client.request(method, path, headers=_admin_headers(), **kwargs)
    assert resp.status_code == expected_status, resp.text

    # When disabled, resetting either provider or model clears both DB overrides atomically
    # AND records settings.reset audit entries for both keys.
    if path == "/api/admin/settings/enable_support_chat":
        reset_pair = client.delete(
            "/api/admin/settings/support_chat_provider", headers=_admin_headers()
        )
        assert reset_pair.status_code == 200, reset_pair.text
        assert reset_pair.json()["reset_keys"] == [
            "support_chat_provider",
            "support_chat_model",
        ]
        db_vals = asyncio.run(storage.get_server_settings())
        assert "support_chat_provider" not in db_vals
        assert "support_chat_model" not in db_vals
        audit_page = asyncio.run(storage.list_audit_events(limit=50))
        reset_events = {
            row["target_id"]: row
            for row in audit_page["events"]
            if row["action"] == "settings.reset"
        }
        assert {"support_chat_provider", "support_chat_model"} <= set(reset_events)
        assert reset_events["support_chat_provider"]["details"]["keys"] == [
            "support_chat_provider",
            "support_chat_model",
        ]

        # Legacy half-configured env setup can always be turned OFF via PUT
        monkeypatch.setenv("ENABLE_SUPPORT_CHAT", "true")
        monkeypatch.setenv("SUPPORT_CHAT_PROVIDER", "anthropic")
        clear_settings_cache()
        turn_off = client.put(
            "/api/admin/settings",
            headers=_admin_headers(),
            json={"settings": {"enable_support_chat": "false"}},
        )
        assert turn_off.status_code == 200, turn_off.text
