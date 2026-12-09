"""Comprehensive tests for configurable thinking_level end-to-end (Issue #757)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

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
    peer_analysis,
    settings_registry,
    storage,
    token_tracking,
)
from rootcoz.cli.client import RootCozClient
from rootcoz.cli.config import get_server_config
from rootcoz.cli.main import app as cli_app
from rootcoz.config import (
    Settings,
    clear_db_settings_cache,
    clear_settings_cache,
    parse_peer_configs,
)
from rootcoz.models import (
    AiConfigEntry,
    AnalysisDetail,
    BaseAnalysisRequest,
    ChatInitRequest,
    FailedTest,
    FeedbackRequest,
)
from rootcoz.rootcoz_repo_settings import (
    ROOTCOZ_SETTINGS_SCHEMA_PATH,
    RootcozRepoSettings,
    apply_rootcoz_repo_settings,
    effective_repo_settings_request_params_patch,
    rootcoz_settings_json_schema,
)

# ---------------------------------------------------------------------------
# 1. Canonical enum, normalization, clamping, and peer string syntax
# ---------------------------------------------------------------------------


def test_thinking_levels_imported_from_sidecar_client() -> None:
    assert ai_client.THINKING_LEVELS == pi_sidecar_client.THINKING_LEVELS
    assert ai_client.THINKING_LEVELS == (
        "off",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )
    assert ai_client.DEFAULT_THINKING_LEVEL == "off"


def test_normalize_and_validate_thinking_level() -> None:
    assert ai_client.normalize_thinking_level(None) == "off"
    assert ai_client.normalize_thinking_level("") == "off"
    assert ai_client.normalize_thinking_level("  HIGH ") == "high"
    assert ai_client.validate_optional_thinking_level(None) is None
    assert ai_client.validate_optional_thinking_level("   ") is None
    assert ai_client.validate_optional_thinking_level("XHigh") == "xhigh"

    with pytest.raises(ValueError, match="Invalid thinking_level"):
        ai_client.normalize_thinking_level("turbo")
    with pytest.raises(ValueError, match="Invalid thinking_level"):
        ai_client.validate_optional_thinking_level(42)
    # Non-string values convert to Pydantic ValidationError (HTTP 422), never 500
    with pytest.raises(ValidationError):
        BaseAnalysisRequest.model_validate({"ai_thinking_level": 123})
    with pytest.raises(ValidationError):
        ChatInitRequest.model_validate(
            {"ai_provider": "openai", "ai_model": "gpt-5", "thinking_level": True}
        )
    with pytest.raises(ValidationError):
        RootcozRepoSettings.model_validate({"ai_thinking_level": ["high"]})


def test_clamp_thinking_level() -> None:
    assert ai_client.clamp_thinking_level("max", "off") == "off"
    assert ai_client.clamp_thinking_level("high", "medium") == "medium"
    assert ai_client.clamp_thinking_level("low", "high") == "low"
    assert ai_client.clamp_thinking_level("medium", "medium") == "medium"


def test_parse_peer_configs_handles_colons_brackets_and_thinking_suffix() -> None:
    raw = (
        "openrouter:deepseek/deepseek-r1:free,"
        "openrouter:deepseek/deepseek-r1:free:thinking=high,"
        "openai:gpt-5.4[context=272k,reasoning=medium]:thinking=low,"
        "google-vertex-claude:claude-sonnet@20250514:thinking=off"
    )
    parsed = parse_peer_configs(raw)
    assert parsed == [
        {"ai_provider": "openrouter", "ai_model": "deepseek/deepseek-r1:free"},
        {
            "ai_provider": "openrouter",
            "ai_model": "deepseek/deepseek-r1:free",
            "thinking_level": "high",
        },
        {
            "ai_provider": "openai",
            "ai_model": "gpt-5.4[context=272k,reasoning=medium]",
            "thinking_level": "low",
        },
        {
            "ai_provider": "google-vertex-claude",
            "ai_model": "claude-sonnet@20250514",
            "thinking_level": "off",
        },
    ]

    with pytest.raises(ValueError, match="Invalid thinking_level"):
        parse_peer_configs("openai:gpt-5:thinking=ultra")
    with pytest.raises(ValueError, match="Empty thinking_level"):
        parse_peer_configs("openai:gpt-5:thinking=")
    with pytest.raises(ValueError, match="Empty model"):
        parse_peer_configs("openai::thinking=high")


# ---------------------------------------------------------------------------
# 2. reasoning: boolean catalog propagation
# ---------------------------------------------------------------------------


def test_build_friendly_catalog_propagates_reasoning() -> None:
    catalog = ai_client.build_friendly_catalog(
        [
            {"provider": "openai", "id": "gpt-5", "name": "GPT-5", "reasoning": True},
            {
                "provider": "openai",
                "id": "gpt-4o",
                "name": "GPT-4o",
                "reasoning": False,
            },
            {"provider": "openai", "id": "legacy", "name": "Legacy"},
        ]
    )
    by_id = {m["id"]: m for m in catalog["openai"]}
    assert by_id["gpt-5"]["reasoning"] is True
    assert by_id["gpt-4o"]["reasoning"] is False
    assert "reasoning" not in by_id["legacy"]


@pytest.mark.asyncio
async def test_models_for_api_key_and_key_scoped_storage_preserve_reasoning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "reasoning.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    await storage.init_db()

    fake_client = MagicMock()
    fake_client.get_models_for_api_key = AsyncMock(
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
    with patch.object(ai_client, "get_sidecar_client", return_value=fake_client):
        discovered = await ai_client.models_for_api_key(
            "openai", "dummy-provider-token"
        )

    by_id = {m["id"]: m for m in discovered["models"]}
    assert by_id["o3"]["reasoning"] is True
    assert by_id["gpt-4o-mini"]["reasoning"] is False

    ok = await storage.set_server_provider_key_models("openai", discovered["models"])
    assert ok is True
    stored = await storage.list_server_provider_key_models()
    stored_by_id = {row["model"]: row for row in stored}
    assert stored_by_id["o3"]["reasoning"] is True
    assert stored_by_id["gpt-4o-mini"]["reasoning"] is False


# ---------------------------------------------------------------------------
# 3. Always passing thinking_level explicitly & free_models cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_sidecar_session_raw_always_passes_thinking_level() -> None:
    client = MagicMock()
    client.create_session = AsyncMock(return_value="sess-1")

    sid = await ai_client._create_sidecar_session_raw(
        client,
        provider="openai",
        model="gpt-5",
        system_prompt="hi",
        tools=[],
        thinking_level=None,
    )
    assert sid == "sess-1"
    client.create_session.assert_awaited_once()
    assert client.create_session.call_args.kwargs["thinking_level"] == "off"

    # Keyed path posts directly to /sessions with explicit thinking_level
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value={"session_id": "sess-2"})
    client._client = MagicMock()
    client._client.post = AsyncMock(return_value=resp)

    dummy_credential = "dummy-credential-value"
    sid2 = await ai_client._create_sidecar_session_raw(
        client,
        provider="openai",
        model="gpt-5",
        system_prompt="hi",
        tools=[],
        api_key=dummy_credential,
        thinking_level="high",
    )
    assert sid2 == "sess-2"
    sent_json = client._client.post.call_args.kwargs["json"]
    assert sent_json["thinking_level"] == "high"


@pytest.mark.asyncio
async def test_free_models_max_thinking_level_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "free_cap.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    clear_settings_cache()
    clear_db_settings_cache()
    await storage.init_db()
    await storage.create_user("alice", role="reviewer")

    # Free-grant user (no can_use_server_providers) on server credentials -> clamped to default "off"
    assert (
        await ai_client.effective_thinking_level_for_call(
            "alice", "openai", "gpt-5", "server", "high"
        )
        == "off"
    )
    # Same user on their own API key -> NOT clamped
    assert (
        await ai_client.effective_thinking_level_for_call(
            "alice", "openai", "gpt-5", "user", "high"
        )
        == "high"
    )
    # Raise admin cap to "low" -> clamped to "low"
    monkeypatch.setenv("FREE_MODELS_MAX_THINKING_LEVEL", "low")
    clear_settings_cache()
    assert (
        await ai_client.effective_thinking_level_for_call(
            "alice", "openai", "gpt-5", "server", "high"
        )
        == "low"
    )
    assert (
        await ai_client.effective_thinking_level_for_call(
            "alice", "openai", "gpt-5", "server", "minimal"
        )
        == "minimal"
    )
    # Full server-providers grant -> NOT clamped
    await storage.set_user_can_use_server_providers("alice", True)
    assert (
        await ai_client.effective_thinking_level_for_call(
            "alice", "openai", "gpt-5", "server", "xhigh"
        )
        == "xhigh"
    )
    clear_settings_cache()


# ---------------------------------------------------------------------------
# 4. 4-tier precedence, .rootcoz/settings.json schema, and Re-analyze replay
# ---------------------------------------------------------------------------


def test_four_tier_precedence_and_repo_settings_schema() -> None:
    # Packaged JSON schema matches generated schema
    on_disk = json.loads(ROOTCOZ_SETTINGS_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert on_disk == rootcoz_settings_json_schema()
    assert "ai_thinking_level" in on_disk["properties"]
    assert "thinking_level" in on_disk["$defs"]["RootcozPeerConfig"]["properties"]

    server_default = Settings(ai_thinking_level="low")
    repo = RootcozRepoSettings.model_validate(
        {
            "ai_thinking_level": "medium",
            "peer_ai_configs": [
                {"ai_provider": "openai", "ai_model": "o3", "thinking_level": "high"},
                {"ai_provider": "google", "ai_model": "gemini-2.5-pro"},
            ],
        }
    )

    # Tier 1 (request) beats Tier 2 (.rootcoz/settings.json)
    eff_req = apply_rootcoz_repo_settings(
        BaseAnalysisRequest(ai_thinking_level="max"), server_default, repo
    )
    assert eff_req.ai_thinking_level == "max"
    assert eff_req.settings.ai_thinking_level == "max"

    # Tier 2 (.rootcoz/settings.json) beats Tier 3 (server)
    eff_repo = apply_rootcoz_repo_settings(BaseAnalysisRequest(), server_default, repo)
    assert eff_repo.ai_thinking_level == "medium"
    assert eff_repo.peer_ai_configs is not None
    assert eff_repo.peer_ai_configs[0].thinking_level == "high"
    assert eff_repo.peer_ai_configs[1].thinking_level is None

    # Tier 3 (server) beats Tier 4 ("off")
    eff_srv = apply_rootcoz_repo_settings(BaseAnalysisRequest(), server_default, None)
    assert eff_srv.ai_thinking_level == "low"

    # Tier 4 default is "off"
    eff_default = apply_rootcoz_repo_settings(BaseAnalysisRequest(), Settings(), None)
    assert eff_default.ai_thinking_level == "off"

    # Request params patch preserves primary + per-peer thinking_level cleanly
    patch_dict = effective_repo_settings_request_params_patch(eff_repo)
    assert patch_dict["ai_thinking_level"] == "medium"
    assert patch_dict["peer_ai_configs"] == [
        {"ai_provider": "openai", "ai_model": "o3", "thinking_level": "high"},
        {"ai_provider": "google", "ai_model": "gemini-2.5-pro"},
    ]


def test_reanalyze_request_params_replay_preserves_thinking_level() -> None:
    body = BaseAnalysisRequest(
        ai_provider="openai",
        ai_model="gpt-5",
        ai_thinking_level="high",
        peer_ai_configs=[
            AiConfigEntry(
                ai_provider="google", ai_model="gemini-2.5-pro", thinking_level="low"
            ),
            AiConfigEntry(ai_provider="anthropic", ai_model="claude-sonnet-4"),
        ],
    )
    merged = main._merge_settings(body, Settings())
    assert merged.ai_thinking_level == "high"

    params = main._build_base_request_params("openai", "gpt-5", body.peer_ai_configs)
    main._apply_base_analysis_overrides(params, body, merged)
    assert params["ai_thinking_level"] == "high"
    assert params["peer_ai_configs"] == [
        {
            "ai_provider": "google",
            "ai_model": "gemini-2.5-pro",
            "thinking_level": "low",
        },
        {"ai_provider": "anthropic", "ai_model": "claude-sonnet-4"},
    ]

    unified_fields: dict = {}
    main._copy_analysis_settings(params, unified_fields)
    assert unified_fields["ai_thinking_level"] == "high"
    assert unified_fields["peer_ai_configs"] == params["peer_ai_configs"]


# ---------------------------------------------------------------------------
# 5. Peer debate per-peer thinking_level & formatting calls explicit "off"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_peer_analysis_passes_per_peer_and_primary_thinking_level(
    tmp_path: Path,
) -> None:
    failure = FailedTest(test_name="test_a", error_message="boom", stack_trace="trace")
    primary_detail = AnalysisDetail(
        classification="PRODUCT BUG", details="primary details"
    )
    peer_calls: list[dict] = []

    async def fake_call_ai(prompt: str, **kwargs):
        peer_calls.append(kwargs)
        return ai_client.AIResult(
            success=True,
            text=json.dumps(
                {
                    "classification": "PRODUCT BUG",
                    "agrees": True,
                    "reasoning": "agree",
                }
            ),
            session_id="peer-sess-1",
        )

    with (
        patch.object(
            peer_analysis,
            "run_single_ai_analysis",
            new=AsyncMock(return_value=(primary_detail, "sig-1")),
        ) as mock_primary,
        patch.object(peer_analysis, "call_ai", side_effect=fake_call_ai),
        patch.object(peer_analysis, "safe_update_progress", new=AsyncMock()),
        patch.object(
            peer_analysis,
            "get_sidecar_client",
            return_value=MagicMock(delete_session=AsyncMock()),
        ),
    ):
        await peer_analysis.analyze_failure_group_with_peers(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            main_ai_provider="openai",
            main_ai_model="gpt-5",
            peer_ai_configs=[
                AiConfigEntry(
                    ai_provider="google",
                    ai_model="gemini-2.5-pro",
                    thinking_level="low",
                ),
                AiConfigEntry(ai_provider="anthropic", ai_model="claude-sonnet-4"),
                AiConfigEntry(
                    ai_provider="openai", ai_model="gpt-5-mini", thinking_level="off"
                ),
            ],
            max_rounds=1,
            ai_thinking_level="high",
        )

    assert mock_primary.call_args.kwargs["ai_thinking_level"] == "high"
    by_model = {c["ai_model"]: c["thinking_level"] for c in peer_calls}
    assert by_model == {
        "gemini-2.5-pro": "low",  # explicit override
        "claude-sonnet-4": "high",  # inherited primary
        "gpt-5-mini": "off",  # explicit override to off
    }


@pytest.mark.asyncio
async def test_formatting_calls_explicitly_pass_off() -> None:
    fake_res = ai_client.AIResult(
        success=True,
        text='{"title": "Bug", "body": "Desc", "labels": ["bug"]}',
    )
    with patch.object(
        feedback, "call_ai_once", new=AsyncMock(return_value=fake_res)
    ) as m_fb:
        req = FeedbackRequest(
            feedback_type="bug",
            title="t",
            description="d",
            page_url="https://example.com",
        )
        await feedback.format_feedback_with_ai(
            req, Settings(), ai_provider="openai", ai_model="gpt-5"
        )
        assert m_fb.call_args.kwargs["thinking_level"] == "off"

    fake_eval = ai_client.AIResult(
        success=True, text='[{"key": "PROJ-1", "relevant": true, "score": 0.9}]'
    )
    with patch.object(
        issue_matching, "call_ai_once", new=AsyncMock(return_value=fake_eval)
    ) as m_im:
        await issue_matching.filter_issue_matches_with_ai(
            "bug",
            "desc",
            [{"key": "PROJ-1", "summary": "bug"}],
            ai_provider="openai",
            ai_model="gpt-5",
        )
        assert m_im.call_args.kwargs["thinking_level"] == "off"

    with patch.object(
        bug_creation, "call_ai_once", new=AsyncMock(return_value=fake_res)
    ) as m_bc:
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
        assert m_bc.call_args.kwargs["thinking_level"] == "off"


# ---------------------------------------------------------------------------
# 6. Chat persistence, Token Usage observability, Settings Registry, and CLI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_session_and_token_usage_persist_thinking_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "chat_usage.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    await storage.init_db()

    # ChatInitRequest validates thinking_level
    req = ChatInitRequest(
        ai_provider="openai", ai_model="gpt-5", thinking_level="MEDIUM"
    )
    assert req.thinking_level == "medium"
    with pytest.raises(ValidationError):
        ChatInitRequest(
            ai_provider="openai", ai_model="gpt-5", thinking_level="invalid"
        )

    # Chat session persists thinking_level across init and turn completion
    await storage.add_chat_message(
        job_id="job-1",
        role="assistant",
        content="",
        username="admin",
        ai_provider="openai",
        ai_model="gpt-5",
        session_id="chat-sess-1",
        status="completed",
        thinking_level="high",
    )
    latest = await storage.get_latest_chat_session("job-1", "admin")
    assert latest is not None
    assert latest["thinking_level"] == "high"

    _, assistant_id = await storage.add_chat_message_pair(
        job_id="job-1",
        user_content="why?",
        username="admin",
        ai_provider="openai",
        ai_model="gpt-5",
    )
    completed = await storage.complete_chat_message_if_generation(
        assistant_id,
        content="because",
        ai_provider="openai",
        ai_model="gpt-5",
        session_id="chat-sess-1",
        credential_generation=None,
        server_source=True,
        thinking_level="high",
    )
    assert completed is True
    latest_after = await storage.get_latest_chat_session("job-1", "admin")
    assert latest_after is not None
    assert latest_after["thinking_level"] == "high"

    # Token usage records & surfaces thinking_level
    ai_res = ai_client.AIResult(
        success=True,
        text="answer",
        usage=ai_client.AITokenUsage(
            input_tokens=100,
            output_tokens=50,
            provider="openai",
            model="gpt-5",
        ),
    )
    ai_res.credential_source = "server"
    ai_res.thinking_level = "high"
    await token_tracking.record_ai_usage(
        job_id="job-1",
        result=ai_res,
        call_type="primary",
        prompt_chars=20,
        ai_provider="openai",
        ai_model="gpt-5",
    )
    summary = await token_tracking.build_token_usage_summary("job-1", detailed=True)
    assert summary is not None
    assert len(summary.calls) == 1
    assert summary.calls[0].thinking_level == "high"


@pytest.mark.asyncio
async def test_settings_registry_validates_thinking_level_and_peer_configs() -> None:
    meta = {m["key"]: m for m in settings_registry.get_settings_metadata()}
    assert meta["ai_thinking_level"]["options"] == list(ai_client.THINKING_LEVELS)
    assert meta["free_models_max_thinking_level"]["options"] == list(
        ai_client.THINKING_LEVELS
    )

    bad_updates = {"ai_thinking_level": "extreme"}
    errs = await settings_registry.validate_settings_updates(bad_updates)
    assert errs

    bad_peers = {"peer_ai_configs": "openai:gpt-5:thinking=nope"}
    peer_errs = await settings_registry.validate_settings_updates(bad_peers)
    assert peer_errs

    good_peers = {
        "peer_ai_configs": "openrouter:deepseek/deepseek-r1:free:thinking=medium"
    }
    assert await settings_registry.validate_settings_updates(good_peers) == []


def test_cli_config_client_and_flags_for_thinking_level() -> None:
    # config.toml ServerConfig supports ai_thinking_level
    cfg = get_server_config(
        "prod",
        config={
            "servers": {
                "prod": {
                    "url": "https://rootcoz.example.com",
                    "ai_thinking_level": "medium",
                }
            }
        },
    )
    assert cfg is not None
    assert cfg.ai_thinking_level == "medium"

    # RootCozClient forwards thinking_level on chat init
    client = RootCozClient(server_url="https://rootcoz.example.com")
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

    # CLI rejects invalid --ai-thinking-level before hitting server
    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        [
            "--server",
            "https://rootcoz.example.com",
            "analyze",
            "--source",
            "raw",
            "--failures",
            '[{"test_name": "t", "error_message": "e"}]',
            "--ai-thinking-level",
            "bogus",
        ],
    )
    assert res.exit_code == 1
    assert "Invalid thinking_level" in res.output


# ---------------------------------------------------------------------------
# 7. Qodo round-1 regression guards & support_chat_thinking_level
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upward_sidecar_clamp_exceeding_free_cap_is_refused_and_deleted() -> None:
    """An always-on reasoning model clamping off->low must not bypass free cap."""
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(
        return_value={"session_id": "sess-overcap", "thinking_level": "low"}
    )
    client = MagicMock()
    client._client = MagicMock()
    client._client.post = AsyncMock(return_value=resp)
    client.delete_session = AsyncMock()

    with pytest.raises(
        ai_client.SessionCreationRefused, match="exceeds free_models_max_thinking_level"
    ):
        await ai_client._create_sidecar_session_raw(
            client,
            provider="openai",
            model="o3",
            system_prompt="hi",
            tools=[],
            api_key="dummy-credential-value",  # pragma: allowlist secret
            thinking_level="off",
            max_thinking_level="off",
        )
    client.delete_session.assert_awaited_once_with("sess-overcap")


@pytest.mark.asyncio
async def test_free_model_cap_fails_closed_without_username(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "anon_cap.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    clear_settings_cache()
    clear_db_settings_cache()
    await storage.init_db()
    assert (
        await ai_client.effective_thinking_level_for_call(
            "", "openai", "o3", "server", "high"
        )
        == "off"
    )
    clear_settings_cache()


@pytest.mark.asyncio
async def test_key_scoped_catalog_falls_back_to_live_reasoning_when_stored_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "upgrade_reasoning.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    clear_settings_cache()
    await storage.init_db()
    # Simulate pre-upgrade row with reasoning=NULL
    await storage.set_server_provider_key_models(
        "openai", [{"id": "gpt-4o", "name": "GPT-4o"}]
    )
    live = [
        {"provider": "openai", "id": "gpt-4o", "name": "GPT-4o", "reasoning": False}
    ]
    with patch.object(
        ai_client, "_get_model_catalog", new=AsyncMock(return_value=live)
    ):
        scoped = await ai_catalog.load_scoped_catalog("")
    assert scoped.providers["openai"][0]["reasoning"] is False


@pytest.mark.asyncio
async def test_lowered_free_cap_retires_open_chat_session_and_reinit_without_flag_reuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "chat_cap.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_FREE_MODELS", "true")
    monkeypatch.setenv("FREE_MODELS_MAX_THINKING_LEVEL", "high")
    clear_settings_cache()
    clear_db_settings_cache()
    await storage.init_db()
    await storage.create_user("freeuser", role="reviewer")
    await storage.set_free_ai_models([("openai", "o3")], "admin")
    await storage.add_chat_message(
        job_id="job-cap",
        role="assistant",
        content="",
        username="freeuser",
        ai_provider="openai",
        ai_model="o3",
        session_id="sess-high",
        status="completed",
        thinking_level="high",
    )
    await storage.save_ai_session_source(
        "sess-high",
        "freeuser",
        "openai",
        "server",
        thinking_level="high",
        backup_models_locked=True,
    )

    runtime = main._chat_runtime
    # Re-init omitting thinking_level (None) reuses existing high session (no 409)
    await runtime._check_chat_thinking_level(
        "job-cap", "freeuser", "openai", "o3", "server", None
    )
    # Explicit mismatching thinking_level raises 409
    with pytest.raises(main.HTTPException) as exc_info:
        await runtime._check_chat_thinking_level(
            "job-cap", "freeuser", "openai", "o3", "server", "low"
        )
    assert exc_info.value.status_code == 409

    # Session is available while cap == high
    active = await runtime.available_chat_session("job-cap", "freeuser")
    assert active is not None
    assert active["thinking_level"] == "high"

    # Admin lowers cap to "off" -> open high session is retired
    monkeypatch.setenv("FREE_MODELS_MAX_THINKING_LEVEL", "off")
    clear_settings_cache()
    assert await runtime.available_chat_session("job-cap", "freeuser") is None

    # Pre-upgrade legacy session (backup_models_locked=False) is ALSO retired
    # by available_chat_session so Start creates a replacement without deleting history
    await storage.add_chat_message(
        job_id="job-legacy",
        role="assistant",
        content="",
        username="freeuser",
        ai_provider="openai",
        ai_model="o3",
        session_id="sess-legacy",
        status="completed",
        thinking_level="off",
    )
    await storage.save_ai_session_source("sess-legacy", "freeuser", "openai", "server")
    assert await runtime.available_chat_session("job-legacy", "freeuser") is None
    clear_settings_cache()


def test_support_chat_thinking_level_setting_and_config_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = {m["key"]: m for m in settings_registry.get_settings_metadata()}
    spec = meta["support_chat_thinking_level"]
    assert spec["category"] == "Server"
    assert spec["options"] == list(ai_client.THINKING_LEVELS)
    assert spec["visible_when"] == {"key": "enable_support_chat", "in": ["true"]}
    assert settings_registry.is_support_chat_setting_blocked(
        "support_chat_thinking_level"
    )

    monkeypatch.setenv("SUPPORT_CHAT_THINKING_LEVEL", "medium")
    clear_settings_cache()
    payload = main._chat_runtime.support_chat_config_payload()
    assert payload["thinking_level"] == "medium"
    clear_settings_cache()


@pytest.mark.asyncio
async def test_round2_guards_cap_message_backup_models_clamped_retry_and_resumed_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover Qodo round-2 fixes: actionable cap error, backup_models=[], clamped retry,
    switched non-reasoning backup attribution, and post-restart DB session level."""
    # 1. Actionable cap error survives format_chat_ai_user_error verbatim
    assert (
        ai_client.format_chat_ai_user_error(ai_client._CHAT_THINKING_CAP_EXCEEDED_ERROR)
        == ai_client._CHAT_THINKING_CAP_EXCEEDED_ERROR
    )

    # 2. Free-capped session creation sends backup_models=[] to block unchecked failover
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(
        return_value={"session_id": "sess-free-nobackup", "thinking_level": "low"}
    )
    client = MagicMock()
    client._client = MagicMock()
    client._client.post = AsyncMock(return_value=resp)
    sid = await ai_client._create_sidecar_session_raw(
        client,
        provider="openai",
        model="o3",
        system_prompt="hi",
        tools=[],
        api_key="dummy-credential-value",  # pragma: allowlist secret
        thinking_level="low",
        max_thinking_level="low",
    )
    assert sid == "sess-free-nobackup"
    sent_body = client._client.post.await_args.kwargs["json"]
    assert sent_body["backup_models"] == []

    # 3. Retrying unchanged requested level when sidecar clamped xhigh->high does not 409
    #    (persisted in chat_messages.requested_thinking_level so restarts & busy servers keep it)
    db_path = tmp_path / "round2.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    clear_settings_cache()
    clear_db_settings_cache()
    await storage.init_db()
    await storage.create_user("alice", role="reviewer")
    await storage.add_chat_message(
        job_id="job-r2",
        role="assistant",
        content="",
        username="alice",
        ai_provider="openai",
        ai_model="o3",
        session_id="sess-clamped",
        status="completed",
        thinking_level="high",
        requested_thinking_level="xhigh",
    )
    runtime = main._chat_runtime
    # Even after a subsequent completed assistant reply (which has empty
    # requested_thinking_level), retrying unchanged "xhigh" still succeeds.
    await storage.add_chat_message(
        job_id="job-r2",
        role="assistant",
        content="first reply",
        username="alice",
        ai_provider="openai",
        ai_model="o3",
        session_id="sess-clamped",
        status="completed",
        thinking_level="high",
    )
    await runtime._check_chat_thinking_level(
        "job-r2", "alice", "openai", "o3", "user", "xhigh"
    )
    with pytest.raises(main.HTTPException) as exc_info:
        await runtime._check_chat_thinking_level(
            "job-r2", "alice", "openai", "o3", "user", "low"
        )
    assert exc_info.value.status_code == 409

    # 3b. Persisted backup_models_locked + thinking_level survive cache eviction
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
    persisted_level, persisted_locked = await ai_client._resolve_session_cap_meta(
        "sess-free-persisted"
    )
    assert (persisted_level, persisted_locked) == ("low", True)

    # 3c. replace_ai_result preserves creation-time thinking_level & backup lock across redaction
    raw_res = ai_client.AIResult(
        success=True, text="secret", session_id="sess-redacted"
    )
    raw_res._created_thinking_level = "high"
    raw_res._created_backup_locked = True
    raw_res.thinking_level = "high"
    redacted_res = ai_client.replace_ai_result(raw_res, text="[REDACTED]")
    assert redacted_res._created_thinking_level == "high"
    assert redacted_res._created_backup_locked is True
    assert redacted_res.thinking_level == "high"

    # 3d. Transient DB error in is_session_allowed_under_free_cap raises when raise_on_error=True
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

    # 4. Post-restart resumed session reads persisted DB thinking_level (not fallback "off")
    ai_client._session_thinking_levels.pop("sess-clamped", None)
    resumed_res = ai_client.AIResult(success=True, text="ok", session_id="sess-clamped")
    resolved = await ai_client._resolve_result_thinking_level(
        resumed_res,
        provider="openai",
        model="o3",
        fallback_thinking="off",
        session_id="sess-clamped",
    )
    assert resolved == "high"

    # 5. Backup failover: non-reasoning backup -> "off", reasoning backup -> "" (unknown, never primary's level)
    monkeypatch.setattr(
        ai_client,
        "_catalog_model_reasoning",
        lambda p, m: m != "gpt-4o",
    )
    backup_non_reasoning = ai_client.AIResult(
        success=True,
        text="ok",
        session_id="sess-clamped",
        usage=pi_sidecar_client.AITokenUsage(provider="openai", model="gpt-4o"),
    )
    assert (
        await ai_client._resolve_result_thinking_level(
            backup_non_reasoning,
            provider="openai",
            model="o3",
            fallback_thinking="high",
            session_id="sess-clamped",
        )
        == "off"
    )
    backup_reasoning = ai_client.AIResult(
        success=True,
        text="ok",
        session_id="sess-clamped",
        usage=pi_sidecar_client.AITokenUsage(provider="openai", model="o4-mini"),
    )
    assert (
        await ai_client._resolve_result_thinking_level(
            backup_reasoning,
            provider="openai",
            model="gpt-4o",
            fallback_thinking="off",
            session_id="sess-clamped",
        )
        == ""
    )
    # 6. _prompt_safely preserves top-level switched provider/model into usage
    prompt_resp = MagicMock()
    prompt_resp.status_code = 200
    prompt_resp.json = MagicMock(
        return_value={
            "text": "answer",
            "provider": "openai",
            "model": "o4-mini",
            "usage": {"input_tokens": 5, "output_tokens": 3},
        }
    )
    prompt_client = MagicMock()
    prompt_client._client = MagicMock()
    prompt_client._client.timeout = 30.0
    prompt_client._client.post = AsyncMock(return_value=prompt_resp)
    prompt_res = await ai_client._prompt_safely(
        prompt_client, "sess-clamped", "hello", 30.0
    )
    assert prompt_res.usage is not None
    assert prompt_res.usage.provider == "openai"
    assert prompt_res.usage.model == "o4-mini"
    clear_settings_cache()
