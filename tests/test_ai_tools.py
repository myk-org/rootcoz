"""Tests for AI session tool restrictions (issue #74).

Verifies that AI sessions receive explicit tool lists (chat keeps subagent;
analysis is filesystem-browse only; no bash) and that the chat session
rebuild path also enforces tool restrictions.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pi_sidecar_client import AIResult

from rootcoz import storage
from rootcoz.ai_client import ANALYSIS_BUILTIN_TOOLS, CHAT_BUILTIN_TOOLS


class TestToolConstants:
    """Verify tool list constants have correct values."""

    def test_builtin_tool_sets_and_browse_hint(self):
        from rootcoz.ai_client import _FS_BROWSE_TOOLS, RESOURCE_REPO_BROWSE_HINT

        assert "subagent" in CHAT_BUILTIN_TOOLS
        assert "subagent" not in ANALYSIS_BUILTIN_TOOLS
        assert "bash" not in CHAT_BUILTIN_TOOLS
        assert "bash" not in ANALYSIS_BUILTIN_TOOLS
        assert CHAT_BUILTIN_TOOLS[:4] == _FS_BROWSE_TOOLS
        assert ANALYSIS_BUILTIN_TOOLS == _FS_BROWSE_TOOLS
        for tool in ("read", "ls", "find", "grep"):
            assert tool in CHAT_BUILTIN_TOOLS
            assert tool in ANALYSIS_BUILTIN_TOOLS
            assert tool in RESOURCE_REPO_BROWSE_HINT
        assert "no shell" in RESOURCE_REPO_BROWSE_HINT
        lower = RESOURCE_REPO_BROWSE_HINT.lower()
        assert "git" not in lower
        assert "bash" in lower  # explicitly forbidden in the hint text


class TestChatSessionTools:
    """Verify _create_chat_session passes tools correctly."""

    @pytest.mark.asyncio
    async def test_create_chat_session_passes_tools(
        self, _mock_sidecar_calls, initialized_db, tmp_path
    ):
        from rootcoz import ai_client
        from rootcoz.engine.chat import _create_chat_session

        ai_client.ai_username.set("admin")

        mock_client = _mock_sidecar_calls
        mock_client.create_session = AsyncMock(return_value="sess-123")
        with patch(
            "rootcoz.ai_client._list_models_raw",
            new_callable=AsyncMock,
            return_value=[{"provider": "gemini", "id": "pro"}],
        ):
            session_id = await _create_chat_session(
                system_prompt="test",
                ai_provider="gemini",
                ai_model="pro",
                repo_path=tmp_path,
                restrict_tools=True,
            )

        assert session_id == "sess-123"
        assert (
            await storage.get_ai_session_source("sess-123", "admin", "gemini")
            == "server"
        )
        passed_kwargs = mock_client.create_session.call_args.kwargs
        assert passed_kwargs.get("tools") == list(CHAT_BUILTIN_TOOLS)

    @pytest.mark.asyncio
    async def test_create_chat_session_no_restrict(
        self, _mock_sidecar_calls, initialized_db, tmp_path
    ):
        from rootcoz import ai_client
        from rootcoz.engine.chat import _create_chat_session

        ai_client.ai_username.set("admin")

        mock_client = _mock_sidecar_calls
        mock_client.create_session = AsyncMock(return_value="sess-456")
        with patch(
            "rootcoz.ai_client._list_models_raw",
            new_callable=AsyncMock,
            return_value=[{"provider": "gemini", "id": "pro"}],
        ):
            await _create_chat_session(
                system_prompt="test",
                ai_provider="gemini",
                ai_model="pro",
                repo_path=tmp_path,
                restrict_tools=False,
            )

        assert (
            await storage.get_ai_session_source("sess-456", "admin", "gemini")
            == "server"
        )
        passed_kwargs = mock_client.create_session.call_args.kwargs
        assert "tools" not in passed_kwargs

    @pytest.mark.asyncio
    async def test_create_chat_session_rejects_unresolved_catalog_pair(
        self, _mock_sidecar_calls
    ):
        from rootcoz.engine.chat import _create_chat_session

        session_id = await _create_chat_session(
            system_prompt="test",
            ai_provider="cursor",
            ai_model="cursor:default[]",
            restrict_tools=True,
        )

        assert session_id is None
        _mock_sidecar_calls.create_session.assert_not_awaited()


class TestChatImplTools:
    """Verify _chat_with_ai_impl passes tools on new session and retry."""

    @pytest.mark.asyncio
    async def test_new_session_passes_tools(self):
        from rootcoz.engine.chat import _chat_with_ai_impl

        mock_call_ai = AsyncMock(
            return_value=AIResult(success=True, text="response", session_id="new-sess")
        )

        with patch("rootcoz.engine.chat.call_ai", mock_call_ai):
            success, _text, _sid = await _chat_with_ai_impl(
                message="hello",
                history=[],
                ai_provider="gemini",
                ai_model="pro",
                build_prompt_fn=lambda: "system prompt",
                session_id=None,
                restrict_tools=True,
            )

        assert success
        assert mock_call_ai.call_args[1].get("tools") == list(CHAT_BUILTIN_TOOLS)

    @pytest.mark.asyncio
    async def test_existing_session_no_tools(self):
        from rootcoz.engine.chat import _chat_with_ai_impl

        mock_call_ai = AsyncMock(
            return_value=AIResult(success=True, text="response", session_id="existing")
        )

        with patch("rootcoz.engine.chat.call_ai", mock_call_ai):
            await _chat_with_ai_impl(
                message="hello",
                history=[],
                ai_provider="gemini",
                ai_model="pro",
                build_prompt_fn=lambda: "system prompt",
                session_id="existing-sess",
                restrict_tools=True,
            )

        assert "tools" not in mock_call_ai.call_args[1]

    @pytest.mark.asyncio
    async def test_session_lost_retry_passes_tools(self):
        from rootcoz.engine.chat import _chat_with_ai_impl

        mock_call_ai = AsyncMock(
            side_effect=[
                AIResult(success=False, text="Session not found"),
                AIResult(success=True, text="retry response", session_id="new-sess"),
            ]
        )

        with patch("rootcoz.engine.chat.call_ai", mock_call_ai):
            success, _text, _sid = await _chat_with_ai_impl(
                message="hello",
                history=[],
                ai_provider="gemini",
                ai_model="pro",
                build_prompt_fn=lambda: "system prompt",
                session_id="old-sess",
                restrict_tools=True,
            )

        assert success
        retry_kwargs = mock_call_ai.call_args_list[1][1]
        assert retry_kwargs.get("tools") == list(CHAT_BUILTIN_TOOLS)
        assert retry_kwargs.get("session_id") is None


class TestAnalysisTools:
    """Verify call_ai_once in core.py passes ANALYSIS_BUILTIN_TOOLS."""

    @pytest.mark.asyncio
    async def test_analyze_passes_tools(self, monkeypatch, tmp_path):
        from rootcoz.engine.core import run_single_ai_analysis

        captured_kwargs = {}

        async def mock_ai_once(prompt, **kwargs):
            captured_kwargs.update(kwargs)
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "CODE ISSUE",
                        "details": "test",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_ai_once)
        monkeypatch.setattr("rootcoz.engine.core.update_progress_phase", AsyncMock())

        from rootcoz.models import FailedTest

        failures = [
            FailedTest(
                test_name="test_example",
                error_message="AssertionError",
                stack_trace="trace",
            )
        ]

        await run_single_ai_analysis(
            failures=failures,
            console_context="some console output",
            repo_path=tmp_path,
            ai_provider="gemini",
            ai_model="pro",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="test-job",
        )

        assert captured_kwargs.get("tools") == list(ANALYSIS_BUILTIN_TOOLS)
        assert "custom_tools" not in captured_kwargs

    @pytest.mark.asyncio
    async def test_analyze_passes_history_custom_tools(self, monkeypatch, tmp_path):
        from rootcoz.engine.core import run_single_ai_analysis
        from rootcoz.models import FailedTest

        captured_kwargs = {}
        captured_prompt = {}

        async def mock_ai_once(prompt, **kwargs):
            captured_prompt["text"] = prompt
            captured_kwargs.update(kwargs)
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "CODE ISSUE",
                        "details": "test",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_ai_once)
        monkeypatch.setattr("rootcoz.engine.core.update_progress_phase", AsyncMock())

        # Ensure history prompt file is discoverable
        failures = [
            FailedTest(
                test_name="test_example",
                error_message="AssertionError",
                stack_trace="trace",
            )
        ]
        await run_single_ai_analysis(
            failures=failures,
            console_context="",
            repo_path=tmp_path,
            ai_provider="gemini",
            ai_model="pro",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="http://localhost:8700",
            job_id="job-xyz",
            auth_header="Bearer super-secret-token",
        )

        tools = captured_kwargs.get("custom_tools") or []
        names = [t["name"] for t in tools]
        assert "get_failure_history" in names
        assert "classify_test_pattern" in names
        # Token must never appear in the prompt
        assert "super-secret-token" not in captured_prompt["text"]
        assert "Authorization" not in captured_prompt["text"]
        # Token only in tool headers
        for t in tools:
            assert t["http"]["headers"]["Authorization"] == "Bearer super-secret-token"
        assert not (tmp_path / ".mcp.json").exists()
        assert not (
            tmp_path.parent / f".{tmp_path.name}.rootcoz-http-tools.json"
        ).exists()


class TestResourcesAgentDiscovery:
    """Verify build_resources_section advertises .rootcoz/agents/ safely."""

    @pytest.mark.parametrize(
        ("files", "expected_in", "expected_absent"),
        [
            pytest.param(
                {
                    "analyzer.md": "---\nname: my-analyzer\ndescription: Analyzes things\n---\nInstructions",
                    "helper.md": "---\nname: my-helper\ndescription: Helps out\n---\nInstructions",
                },
                ["my-analyzer", "my-helper", ".pi/agents/"],
                ["subagent"],
                id="frontmatter-names",
            ),
            pytest.param(
                {"my-analyzer.md": "# Agent without frontmatter"},
                ["my-analyzer"],
                ["subagent"],
                id="filename-fallback",
            ),
            pytest.param(
                None,
                [],
                ["Project agents"],
                id="no-agents-dir",
            ),
            pytest.param(
                {},
                [],
                ["Project agents"],
                id="empty-agents-dir",
            ),
        ],
    )
    def test_resources_section_agent_discovery(
        self, tmp_path, files, expected_in, expected_absent
    ):
        from rootcoz.engine.core import build_resources_section

        repo = tmp_path / "my-repo"
        repo.mkdir(parents=True)
        if files is None:
            (repo / ".git").mkdir()
        else:
            agents_dir = repo / ".rootcoz" / "agents"
            agents_dir.mkdir(parents=True)
            for fname, content in files.items():
                (agents_dir / fname).write_text(content)

        result = build_resources_section(tmp_path, additional_repos={"my-repo": repo})
        for needle in expected_in:
            assert needle in result
        for needle in expected_absent:
            assert needle not in result


class TestAgentGateSection:
    """Front-loaded STEP 0 gate for project agents and prompt files."""

    def test_gate_lists_agents_for_read_and_skips_unsafe_stems(self, tmp_path):
        from rootcoz.engine.core import (
            build_agent_gate_section,
            build_prompt_sections,
            discover_project_agent_names,
        )

        assert build_agent_gate_section([]) == ""

        repo = tmp_path / "my-repo"
        agents_dir = repo / ".rootcoz" / "agents"
        agents_dir.mkdir(parents=True)
        (agents_dir / "analyzer.md").write_text(
            "---\nname: rootcoz-test-agent\ndescription: Test\n---\nDo stuff"
        )
        (agents_dir / "bad name with spaces.md").write_text("no frontmatter")
        (agents_dir / "inject;rm.md").write_text("no frontmatter")

        names = discover_project_agent_names({"my-repo": repo})
        assert names == ["rootcoz-test-agent"]

        gate = build_agent_gate_section(names)
        assert "STEP 0" in gate
        assert "PROJECT AGENT CONTEXT" in gate
        assert "rootcoz-test-agent" in gate
        assert ".pi/agents/" in gate
        assert "subagent" not in gate
        assert "agentScope" not in gate

        agent_gate, *_rest = build_prompt_sections(
            "",
            "",
            tmp_path,
            "http://localhost:8000",
            "job-1",
            additional_repos={"my-repo": repo},
            auth_header="Bearer test-token",
        )
        assert "STEP 0" in agent_gate
        assert "rootcoz-test-agent" in agent_gate
        assert "subagent" not in agent_gate

    def test_rootcoz_prompt_gate_and_fingerprint_without_embedding(
        self, tmp_path, monkeypatch
    ):
        """Advertise ROOTCOZ_PROMPT.md with sha256 (or skipped when oversized) without embedding body."""
        import hashlib

        from rootcoz.engine import core as core_mod

        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        rootcoz = repo / ".rootcoz"
        rootcoz.mkdir()
        body = "secret project analysis instructions that must not be embedded"
        prompt = rootcoz / "ROOTCOZ_PROMPT.md"
        prompt.write_text(body)

        agent_gate, *_rest = core_mod.build_prompt_sections(
            "", "", tmp_path, "", "", additional_repos={"repo": repo}
        )
        assert "STEP 0b" in agent_gate
        assert "ROOTCOZ_PROMPT.md" in agent_gate
        assert "sha256=" in agent_gate
        assert "read tool" in agent_gate.lower()
        assert body not in agent_gate

        section = core_mod.build_resources_section(
            tmp_path, additional_repos={"repo": repo}, history_enabled=False
        )
        digest = hashlib.sha256(body.encode()).hexdigest()
        assert f"sha256={digest}" in section
        assert f"bytes={len(body.encode())}" in section
        assert body not in section
        assert "MANDATORY: open with the read tool" in section

        prompt.write_bytes(b"x" * 1024)
        monkeypatch.setattr(core_mod, "_MAX_ROOTCOZ_PROMPT_FINGERPRINT_BYTES", 512)
        oversized = core_mod.build_resources_section(
            tmp_path, additional_repos={"repo": repo}, history_enabled=False
        )
        assert "sha256=skipped" in oversized
        assert "bytes=1024" in oversized

    def test_resources_section_uses_browse_hint_without_git(self, tmp_path):
        from rootcoz.ai_client import RESOURCE_REPO_BROWSE_HINT
        from rootcoz.engine.core import build_resources_section

        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        section = build_resources_section(
            tmp_path, additional_repos={"repo": repo}, history_enabled=False
        )
        assert "run git" not in section.lower()
        assert "git commands" not in section.lower()
        assert RESOURCE_REPO_BROWSE_HINT in section

    def test_history_section_auth_and_readonly_classify_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from rootcoz.engine import core as core_mod

        history_md = tmp_path / "FAILURE_HISTORY_ANALYSIS.md"
        history_md.write_text("history steps")
        monkeypatch.setattr(core_mod, "QUERY_MD_PATH", history_md)

        *_, query_no_auth = core_mod.build_prompt_sections(
            "", "", tmp_path, "http://localhost:8000", "job-1", auth_header=""
        )
        assert query_no_auth == ""

        *_, peer_query = core_mod.build_prompt_sections(
            "",
            "",
            tmp_path,
            "http://localhost:8000",
            "job-1",
            auth_header="Bearer tok",
            include_classify=False,
        )
        assert "MANDATORY" in peer_query
        assert "FAILURE_HISTORY_ANALYSIS.md" in peer_query
        assert "get_failure_history" in peer_query
        assert "and classify_test_pattern" not in peer_query
        assert "read-only history" in peer_query

        *_, primary_query = core_mod.build_prompt_sections(
            "",
            "",
            tmp_path,
            "http://localhost:8000",
            "job-1",
            auth_header="Bearer tok",
            include_classify=True,
        )
        assert "and classify_test_pattern" in primary_query
        assert "This session has read-only history access" not in primary_query
