"""Tests for analyzer module."""

import asyncio
import hashlib
import inspect
import json
import logging
import threading
from pathlib import Path
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import jenkins
import pytest
import requests
import yaml
from pi_sidecar_client import AIResult

from rootcoz.config import (
    Settings,
    clear_settings_cache,
    remove_from_db_settings_cache,
    update_db_settings_cache,
)
from rootcoz.engine.core import (
    JSON_RESPONSE_SCHEMA,
    ORCHESTRATOR_AGENTS_DIR,
    AnalysisIncompleteError,
    _build_cross_failure_prompt,
    _parse_cross_failure_response,
    analyze_failure_group,
    build_json_response_schema,
    build_resources_section,
    build_rubric_fallback_section,
    clone_additional_repos,
    copy_builtin_agents_to_workspace,
    get_legacy_signature,
    parse_json_response,
    prepare_orchestrator_workspace,
    recover_from_details,
    resolve_additional_repos,
    resolve_agent_prompt,
    run_orchestrated_analysis,
    run_single_ai_analysis,
    write_failure_details_file,
    write_other_groups_file,
)
from rootcoz.models import (
    AdditionalRepo,
    AiConfigEntry,
    AnalysisDetail,
    AnalyzeRequest,
    CrossFailurePattern,
    FailedTest,
    FailureAnalysis,
)
from rootcoz.peer_analysis import analyze_failure_group_with_peers
from rootcoz.repository import RepositoryManager
from rootcoz.rootcoz_repo_settings import (
    apply_rootcoz_repo_settings,
    load_rootcoz_repo_settings,
)
from rootcoz.sources.jenkins_source import (
    JenkinsError,
    analyze_child_job,
    extract_failures_from_test_report,
    handle_jenkins_exception,
)
from tests.conftest import capture_main_logs

_FAKE_JENKINS_PASSWORD = "test-pass"  # pragma: allowlist secret


def _make_jenkins_settings(**overrides: object) -> Settings:
    """Build a ``Settings`` instance pre-filled with dummy Jenkins credentials.

    Any extra *overrides* (e.g. ``get_job_artifacts=True``) are merged into the
    settings dict before validation.
    """
    data = Settings().model_dump(mode="python")
    data["jenkins_url"] = "https://jenkins.example.com"
    data["jenkins_user"] = "user"
    data["jenkins_password"] = _FAKE_JENKINS_PASSWORD
    data.update(overrides)
    return Settings.model_validate(data)


def _patch_sidecar_analysis_success(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ai_text: str = '{"classification": "CODE ISSUE", "details": "d"}',
) -> None:
    """Patch AI calls for successful analysis tests."""
    monkeypatch.setattr(
        "rootcoz.engine.core.call_ai_once",
        AsyncMock(return_value=AIResult(success=True, text=ai_text)),
    )
    monkeypatch.setattr("rootcoz.engine.core.update_progress_phase", AsyncMock())


def _patch_jenkins_client(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: MagicMock,
) -> None:
    """Monkeypatch ``JenkinsClient`` construction and ``asyncio.to_thread``.

    After calling this helper, the jenkins source module will:
    * return *mock_client* from ``JenkinsClient(**…)``
    * execute ``asyncio.to_thread`` calls synchronously
    """

    async def fake_to_thread(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(
        "rootcoz.sources.jenkins_source.asyncio.to_thread",
        fake_to_thread,
    )
    monkeypatch.setattr(
        "rootcoz.sources.jenkins_source.JenkinsClient",
        lambda **_kwargs: mock_client,
    )


class TestHandleJenkinsException:
    """Tests for the handle_jenkins_exception function."""

    def test_handle_not_found_exception(self) -> None:
        """Test that NotFoundException returns 404."""
        exc = jenkins.NotFoundException("Job not found")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 123)
        assert exc_info.value.status_code == 404
        assert "my-job" in str(exc_info.value)
        assert "123" in str(exc_info.value)

    def test_handle_jenkins_exception_with_not_found_message(self) -> None:
        """Test that JenkinsException with 'not found' message returns 404."""
        exc = jenkins.JenkinsException("Job does not exist")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 456)
        assert exc_info.value.status_code == 404

    def test_handle_jenkins_exception_with_404_message(self) -> None:
        """Test that JenkinsException with '404' in message returns 404."""
        exc = jenkins.JenkinsException("Error 404: Resource not available")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 789)
        assert exc_info.value.status_code == 404

    def test_handle_jenkins_exception_unauthorized(self) -> None:
        """Test that unauthorized error returns 502 with auth message."""
        exc = jenkins.JenkinsException("401 Unauthorized")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 123)
        assert exc_info.value.status_code == 502
        assert "authentication failed" in str(exc_info.value).lower()

    def test_handle_jenkins_exception_forbidden(self) -> None:
        """Test that forbidden error returns 502 with permission message."""
        exc = jenkins.JenkinsException("403 Forbidden")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 123)
        assert exc_info.value.status_code == 502
        assert "access denied" in str(exc_info.value).lower()
        assert "my-job" in str(exc_info.value)

    def test_handle_jenkins_exception_generic(self) -> None:
        """Test that generic JenkinsException returns 502 with error details."""
        exc = jenkins.JenkinsException("Connection timeout")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 123)
        assert exc_info.value.status_code == 502
        assert "Jenkins error" in str(exc_info.value)

    def test_handle_non_jenkins_exception(self) -> None:
        """Test that non-Jenkins exceptions return 502 with connection error."""
        exc = ValueError("Some other error")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 123)
        assert exc_info.value.status_code == 502
        assert "Failed to connect to Jenkins" in str(exc_info.value)

    def test_handle_timeout_exception(self) -> None:
        """Test that timeout returns 504 with generic message."""

        exc = requests.exceptions.Timeout("Connection timed out")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 123)
        assert exc_info.value.status_code == 504
        assert (
            str(exc_info.value)
            == "Jenkins is unreachable or timed out. Check server connectivity."
        )
        # Raw exception message must not leak into the HTTP response
        assert "Connection timed out" not in str(exc_info.value)

    def test_handle_connection_error_exception(self) -> None:
        """Test that connection error returns 504 with generic message."""

        exc = requests.exceptions.ConnectionError("Connection refused")
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 123)
        assert exc_info.value.status_code == 504
        assert (
            str(exc_info.value)
            == "Jenkins is unreachable or timed out. Check server connectivity."
        )
        # Raw exception message must not leak into the HTTP response
        assert "Connection refused" not in str(exc_info.value)


class TestRunSingleAiAnalysis:
    """Tests for the run_single_ai_analysis shared helper."""

    @pytest.mark.asyncio
    async def test_returns_parsed_analysis_and_signature(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Successful AI call returns parsed AnalysisDetail and error signature."""

        ai_response = json.dumps(
            {
                "classification": "CODE ISSUE",
                "affected_tests": ["test_foo"],
                "details": "broken assertion",
            }
        )
        mock_cli = AsyncMock(return_value=AIResult(success=True, text=ai_response))
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="AssertionError", stack_trace="line 42"
        )
        parsed, sig = await run_single_ai_analysis(
            failures=[failure],
            console_context="console lines",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="",
        )
        assert parsed.classification == "CODE ISSUE"
        assert parsed.details == "broken assertion"
        assert isinstance(sig, str) and len(sig) == 64  # SHA-256 hex
        # The surviving console writer puts its file in the workspace (#443)
        assert (tmp_path / f"console-output-{sig}.txt").read_text() == "console lines"

    @pytest.mark.asyncio
    async def test_failed_ai_call_returns_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Failed AI call returns AnalysisDetail with raw output in details."""

        mock_cli = AsyncMock(return_value=AIResult(success=False, text="CLI timeout"))
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_bar", error_message="err", stack_trace="st"
        )
        with pytest.raises(RuntimeError, match="AI call failed"):
            await run_single_ai_analysis(
                failures=[failure],
                console_context="",
                repo_path=tmp_path,
                ai_provider="claude",
                ai_model="opus",
                ai_call_timeout=None,
                custom_prompt="",
                artifacts_context="",
                server_url="",
                job_id="",
            )
        # A timeout is a recoverable failure, so the call is retried once before
        # the group fails. Only auth/session faults skip the retry.
        assert mock_cli.await_count == 2

    @pytest.mark.asyncio
    async def test_empty_response_retries_once_then_succeeds(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Empty success text triggers one retry; second non-empty response is used."""
        good = json.dumps(
            {
                "classification": "INFRASTRUCTURE",
                "affected_tests": ["test_foo"],
                "details": "recovered after retry",
            }
        )
        mock_cli = AsyncMock(
            side_effect=[
                AIResult(success=True, text=""),
                AIResult(success=True, text=good),
            ]
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="timeout", stack_trace="st"
        )
        parsed, _sig = await run_single_ai_analysis(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            ai_provider="cursor",
            ai_model="cursor:grok",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="job-1",
        )
        assert mock_cli.await_count == 2
        assert parsed.classification == "INFRASTRUCTURE"
        assert parsed.details == "recovered after retry"

    @pytest.mark.asyncio
    async def test_empty_response_twice_fails_with_clear_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Two empty success responses fail the group with an explicit error message."""
        mock_cli = AsyncMock(return_value=AIResult(success=True, text=""))
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="timeout", stack_trace="st"
        )
        with pytest.raises(RuntimeError, match="AI returned empty response"):
            await run_single_ai_analysis(
                failures=[failure],
                console_context="",
                repo_path=tmp_path,
                ai_provider="cursor",
                ai_model="cursor:grok",
                ai_call_timeout=None,
                custom_prompt="",
                artifacts_context="",
                server_url="",
                job_id="job-1",
            )
        assert mock_cli.await_count == 2

    @pytest.mark.asyncio
    async def test_non_empty_first_response_does_not_retry(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A usable first response must not trigger a retry."""
        ai_response = json.dumps(
            {
                "classification": "CODE ISSUE",
                "affected_tests": ["test_foo"],
                "details": "first try",
            }
        )
        mock_cli = AsyncMock(return_value=AIResult(success=True, text=ai_response))
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        parsed, _sig = await run_single_ai_analysis(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="",
        )
        mock_cli.assert_awaited_once()
        assert parsed.details == "first try"

    @pytest.mark.asyncio
    async def test_narration_only_answer_retries_then_raises_incomplete(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An answer that is only narration is retried and then fails the group."""
        narration = (
            "Now let me read the test source code. Now let me examine the "
            "must-gather artifacts. Let me examine the CDI controller logs."
        )
        mock_cli = AsyncMock(return_value=AIResult(success=True, text=narration))
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="timeout", stack_trace="st"
        )
        with pytest.raises(AnalysisIncompleteError, match="no usable classification"):
            await run_single_ai_analysis(
                failures=[failure],
                console_context="",
                repo_path=tmp_path,
                ai_provider="cursor",
                ai_model="cursor:grok",
                ai_call_timeout=None,
                custom_prompt="",
                artifacts_context="",
                server_url="",
                job_id="job-1",
            )
        assert mock_cli.await_count == 2

    async def _narration_debug_excerpts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        narration: str,
        tmp_path: Path,
    ) -> list[str]:
        """Log a narration-only answer and return its DEBUG excerpt messages."""
        from rootcoz.engine.core import logger as core_logger

        mock_cli = AsyncMock(
            side_effect=lambda *a, **kw: AIResult(success=True, text=narration)
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        with (
            capture_main_logs(caplog, logging.DEBUG, logger=core_logger),
            pytest.raises(AnalysisIncompleteError),
        ):
            await run_single_ai_analysis(
                failures=[
                    FailedTest(
                        test_name="test_foo",
                        error_message="timeout",
                        stack_trace="st",
                    )
                ],
                console_context="",
                repo_path=tmp_path,
                ai_provider="cursor",
                ai_model="cursor:grok",
                ai_call_timeout=None,
                custom_prompt="",
                artifacts_context="",
                server_url="",
                job_id="job-1",
            )

        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.DEBUG
            and "no usable classification (scrubbed)" in r.getMessage()
        ]

    @pytest.mark.asyncio
    async def test_narration_logged_as_fingerprint_not_raw_text(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
    ) -> None:
        """WARNING carries length + sha256 only; DEBUG keeps the WHOLE scrubbed answer.

        Model narration can quote CI logs, artifacts or tokens, so it must never
        land in a WARNING line — but the scrubbed answer at DEBUG is the only
        record of what the model actually said, so it may not be cut either.
        """
        from rootcoz.engine.core import AI_LOG_DIGEST_CHARS

        long_tail = 2500

        narration = "QUOTED-CI-LOG " + "x" * long_tail
        excerpts = await self._narration_debug_excerpts(
            monkeypatch, caplog, narration, tmp_path
        )

        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING
            and "no usable classification" in r.getMessage()
        ]
        assert warnings, "the narration-only answer must be reported"
        digest = hashlib.sha256(narration.encode()).hexdigest()
        for record in warnings:
            message = record.getMessage()
            assert "QUOTED-CI-LOG" not in message
            # The fingerprint width is part of the log format, not a bare literal.
            logged_digest = message.rsplit("text_sha256=", 1)[1]
            assert logged_digest == digest[:AI_LOG_DIGEST_CHARS]
            assert len(logged_digest) == AI_LOG_DIGEST_CHARS
            assert str(len(narration)) in message

        assert excerpts, "DEBUG keeps the answer for diagnosis"
        for excerpt in excerpts:
            # The whole answer, never a truncated slice of it.
            assert excerpt.count("x") == long_tail
            assert excerpt.endswith(narration)

    @pytest.mark.parametrize(
        ("narration", "secret"),
        [
            # A password assignment, which the assignment pattern covers.
            ("Now let me read the deploy log: password=hunter2 it failed", "hunter2"),
            # An env-style credential the assignment pattern misses.
            (
                (
                    "Now let me read the deploy log: "
                    "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIunlikelyEXAMPLE it failed"
                ),
                "wJalrXUtnFEMI",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_narration_excerpt_is_scrubbed_before_logging(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        narration: str,
        secret: str,
        tmp_path: Path,
    ) -> None:
        """The DEBUG excerpt must not copy a credential the model quoted."""
        excerpt_messages = await self._narration_debug_excerpts(
            monkeypatch, caplog, narration, tmp_path
        )
        assert excerpt_messages, "the excerpt still reaches DEBUG"
        for message in excerpt_messages:
            assert secret[:5] not in message
            assert "[REDACTED]" in message
        # The rest of the excerpt stays readable for diagnosis.
        assert "deploy log" in excerpt_messages[0]

    @pytest.mark.asyncio
    async def test_credential_deep_in_the_answer_is_still_scrubbed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
    ) -> None:
        """A credential far down the answer must not survive the DEBUG line.

        The whole answer is scrubbed before it is logged, so a secret late in a
        long narration is redacted rather than shipped raw with the tail.
        """
        secret = (
            "deadbeef" * 5
        )  # 40 hex chars: the generic token pattern  # pragma: allowlist secret
        narration = "y" * 5000 + " " + secret
        excerpt_messages = await self._narration_debug_excerpts(
            monkeypatch, caplog, narration, tmp_path
        )
        assert excerpt_messages, "the answer still reaches DEBUG"
        for message in excerpt_messages:
            assert secret[:5] not in message
            assert "[REDACTED" in message
            # The text before the credential is kept: scrubbing, not truncating.
            assert "y" * 5000 in message

    @pytest.mark.asyncio
    async def test_excerpt_is_scrubbed_only_when_debug_is_enabled(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Scrubbing the whole answer is DEBUG-only work, never paid at INFO.

        The answer argument of the DEBUG line is evaluated eagerly, so an
        unguarded call pushes the entire answer (78K tokens on the job that
        opened this) through every redaction regex on the event loop for a line
        nobody emits (#399).
        """
        from rootcoz.engine.core import logger as core_logger

        narration = "Now let me read the log: " + "x" * 4000
        scrubbed: list[str] = []

        def counting_scrub(text: str) -> str:
            scrubbed.append(text)
            return text

        monkeypatch.setattr("rootcoz.engine.core.scrub_sensitive_data", counting_scrub)
        monkeypatch.setattr(
            "rootcoz.engine.core.call_ai_once",
            AsyncMock(
                side_effect=lambda *a, **kw: AIResult(success=True, text=narration)
            ),
        )

        async def drive() -> None:
            with pytest.raises(AnalysisIncompleteError):
                await run_single_ai_analysis(
                    failures=[
                        FailedTest(
                            test_name="test_foo",
                            error_message="timeout",
                            stack_trace="st",
                        )
                    ],
                    console_context="",
                    repo_path=tmp_path,
                    ai_provider="cursor",
                    ai_model="cursor:grok",
                    ai_call_timeout=None,
                    custom_prompt="",
                    artifacts_context="",
                    server_url="",
                    job_id="job-1",
                )

        original_level = core_logger.level
        try:
            core_logger.setLevel(logging.INFO)
            await drive()
            assert scrubbed == [], "the excerpt must not be scrubbed at INFO"

            core_logger.setLevel(logging.DEBUG)
            await drive()
        finally:
            core_logger.setLevel(original_level)

        assert scrubbed, "DEBUG still scrubs the answer"
        # The whole answer, not a truncated slice: scrub first, log after.
        assert set(scrubbed) == {narration}

    @pytest.mark.asyncio
    async def test_narration_then_valid_answer_uses_second_response(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A narration-only first answer is retried and the second one is used."""
        good = json.dumps(
            {
                "classification": "INFRASTRUCTURE",
                "affected_tests": ["test_foo"],
                "details": "node went NotReady",
            }
        )
        mock_cli = AsyncMock(
            side_effect=[
                AIResult(
                    success=True,
                    text="Now let me read the test source code.",
                ),
                AIResult(success=True, text=good),
            ]
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="timeout", stack_trace="st"
        )
        parsed, _sig = await run_single_ai_analysis(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            ai_provider="cursor",
            ai_model="cursor:grok",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="job-1",
        )
        assert mock_cli.await_count == 2
        assert parsed.classification == "INFRASTRUCTURE"
        assert parsed.details == "node went NotReady"

    @pytest.mark.asyncio
    async def test_peer_analysis_uses_shared_helper(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Peer analysis module calls run_single_ai_analysis for the orchestrator's initial analysis."""

        # Mock run_single_ai_analysis to track that it was called
        mock_run = AsyncMock(
            return_value=(
                AnalysisDetail(classification="CODE ISSUE", details="test"),
                "abc123sig",
            )
        )
        monkeypatch.setattr("rootcoz.peer_analysis.run_single_ai_analysis", mock_run)

        # Mock peer calls to agree immediately

        peer_response = json.dumps(
            {
                "agrees": True,
                "classification": "CODE ISSUE",
                "reasoning": "agree",
                "suggested_changes": "",
            }
        )
        mock_cli = AsyncMock(return_value=AIResult(success=True, text=peer_response))
        monkeypatch.setattr("rootcoz.peer_analysis.call_ai", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        peers = [AiConfigEntry(ai_provider="gemini", ai_model="pro")]

        await analyze_failure_group_with_peers(
            failures=[failure],
            console_context="console",
            repo_path=tmp_path,
            main_ai_provider="claude",
            main_ai_model="opus",
            peer_ai_configs=peers,
            max_rounds=1,
            auth_header="Bearer test-token",
        )

        # run_single_ai_analysis must have been called for the orchestrator
        assert mock_run.called
        call_kwargs = mock_run.call_args.kwargs
        assert call_kwargs["ai_provider"] == "claude"
        assert call_kwargs["ai_model"] == "opus"
        assert call_kwargs["auth_header"] == "Bearer test-token"


class TestWriteFailureDetailsFile:
    """Tests for write_failure_details_file (no-embed failure data)."""

    def test_writes_error_stack_and_tests(self, tmp_path: Path) -> None:
        f1 = FailedTest(
            test_name="test_a",
            error_message="boom",
            stack_trace="line1\nline2",
        )
        f2 = FailedTest(test_name="test_b", error_message="boom", stack_trace="line1")
        filepath = write_failure_details_file([f1, f2], "abcdef12deadbeef", tmp_path)
        assert filepath.exists()
        content = filepath.read_text()
        assert "abcdef12deadbeef" in content
        assert "test_a" in content
        assert "test_b" in content
        assert "boom" in content
        assert "line1" in content
        assert "line2" in content

    def test_filename_uses_signature_prefix(self, tmp_path: Path) -> None:
        f = FailedTest(test_name="t", error_message="e", stack_trace="s")
        filepath = write_failure_details_file([f], "sigprefixXX", tmp_path)
        assert filepath.name == "failure-details-sigprefixXX.txt"


class TestWriteOtherGroupsFile:
    """Tests for write_other_groups_file cross-reference file writer."""

    def test_single_group_returns_none(self, tmp_path: Path) -> None:
        """When only one group exists, no file is needed."""
        failure = FailedTest(test_name="test_a", error_message="err")
        groups = {"sig1": [failure]}
        assert write_other_groups_file(groups, "sig1", tmp_path) is None

    def test_multiple_groups_writes_file(self, tmp_path: Path) -> None:
        """Multiple groups produce a file with other groups' info."""
        f1 = FailedTest(test_name="test_a", error_message="timeout waiting")
        f2 = FailedTest(test_name="test_b", error_message="connection refused")
        groups = {"sig1": [f1], "sig2": [f2]}

        filepath = write_other_groups_file(groups, "sig1", tmp_path)
        assert filepath is not None
        assert filepath.exists()
        content = filepath.read_text()
        assert "OTHER FAILURE GROUPS" in content
        assert "test_b" in content
        assert "connection refused" in content
        # Current group's tests should NOT appear in the file
        assert "test_a" not in content

    def test_shows_current_group_position(self, tmp_path: Path) -> None:
        """File includes 'You are analyzing group M of N'."""
        f1 = FailedTest(test_name="test_a", error_message="err1")
        f2 = FailedTest(test_name="test_b", error_message="err2")
        f3 = FailedTest(test_name="test_c", error_message="err3")
        groups = {"sig1": [f1], "sig2": [f2], "sig3": [f3]}

        filepath = write_other_groups_file(groups, "sig2", tmp_path)
        assert filepath is not None
        content = filepath.read_text()
        assert "You are analyzing group 2 of 3." in content

    def test_preserves_full_error_messages(self, tmp_path: Path) -> None:
        """Error previews include the full message without truncation."""
        f1 = FailedTest(test_name="test_a", error_message="short")
        long_msg = "x" * 200
        f2 = FailedTest(test_name="test_b", error_message=long_msg)
        groups = {"sig1": [f1], "sig2": [f2]}

        filepath = write_other_groups_file(groups, "sig1", tmp_path)
        assert filepath is not None
        assert long_msg in filepath.read_text()

    def test_multiple_tests_in_group(self, tmp_path: Path) -> None:
        """Groups with multiple tests show all test names."""
        f1 = FailedTest(test_name="test_a", error_message="err")
        f2a = FailedTest(test_name="test_b", error_message="same err")
        f2b = FailedTest(test_name="test_c", error_message="same err")
        groups = {"sig1": [f1], "sig2": [f2a, f2b]}

        filepath = write_other_groups_file(groups, "sig1", tmp_path)
        assert filepath is not None
        content = filepath.read_text()
        assert "test_b" in content
        assert "test_c" in content

    def test_shows_all_groups(self, tmp_path: Path) -> None:
        """All other groups are listed in the file without capping."""
        groups: dict[str, list[FailedTest]] = {
            "current": [FailedTest(test_name="test_current", error_message="err")],
        }
        num_other = 15
        for i in range(num_other):
            groups[f"sig_{i}"] = [
                FailedTest(test_name=f"test_{i}", error_message=f"err_{i}")
            ]

        filepath = write_other_groups_file(groups, "current", tmp_path)
        assert filepath is not None
        content = filepath.read_text()
        # All 15 other groups shown (global positions 2-16)
        for i in range(num_other):
            assert f"test_{i}" in content
        assert "Group 16/" in content

    def test_shows_all_test_names_in_group(self, tmp_path: Path) -> None:
        """All test names are included without truncation."""
        current = [FailedTest(test_name="test_current", error_message="err")]
        many_tests = [
            FailedTest(test_name=f"test_{i}", error_message="same") for i in range(8)
        ]
        groups = {"sig1": current, "sig2": many_tests}

        filepath = write_other_groups_file(groups, "sig1", tmp_path)
        assert filepath is not None
        content = filepath.read_text()
        for i in range(8):
            assert f"test_{i}" in content

    def test_includes_isolation_instructions(self, tmp_path: Path) -> None:
        """File includes instructions to avoid cross-contamination."""
        f1 = FailedTest(test_name="test_a", error_message="err1")
        f2 = FailedTest(test_name="test_b", error_message="err2")
        groups = {"sig1": [f1], "sig2": [f2]}

        filepath = write_other_groups_file(groups, "sig1", tmp_path)
        assert filepath is not None
        content = filepath.read_text()
        assert "Do NOT reference" in content
        assert "Focus ONLY" in content

    def test_writes_to_expected_filename(self, tmp_path: Path) -> None:
        """File uses signature prefix for uniqueness."""
        f1 = FailedTest(test_name="test_a", error_message="err1")
        f2 = FailedTest(test_name="test_b", error_message="err2")
        groups = {"sig1": [f1], "sig2": [f2]}

        filepath = write_other_groups_file(groups, "sig1", tmp_path)
        assert filepath is not None
        assert filepath.name == f"other-failure-groups-{('sig1')[:8]}.txt"

    def test_returns_none_on_write_error(self, tmp_path: Path) -> None:
        """Returns None when file write fails (e.g., read-only dir)."""
        f1 = FailedTest(test_name="test_a", error_message="err1")
        f2 = FailedTest(test_name="test_b", error_message="err2")
        groups = {"sig1": [f1], "sig2": [f2]}

        # Point to a non-existent directory
        bad_dir = tmp_path / "nonexistent" / "deep"
        result = write_other_groups_file(groups, "sig1", bad_dir)
        assert result is None


class TestRunSingleAiAnalysisGroupContext:
    """Tests for cross-reference and timeline context in AI prompt."""

    @pytest.mark.asyncio
    async def test_other_groups_file_referenced_in_prompt(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """When all_groups has multiple groups, prompt references the file."""
        captured_prompt = {}

        async def mock_ai(prompt, **kwargs):
            captured_prompt["text"] = prompt
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "CODE ISSUE",
                        "affected_tests": ["test_a"],
                        "details": "broken",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_ai)

        f1 = FailedTest(test_name="test_a", error_message="err", stack_trace="trace")
        f2 = FailedTest(
            test_name="test_b", error_message="other err", stack_trace="trace2"
        )
        groups = {"sig1": [f1], "sig2": [f2]}
        await run_single_ai_analysis(
            failures=[f1],
            console_context="",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="",
            all_groups=groups,
        )
        assert "MANDATORY" in captured_prompt["text"]
        assert "other-failure-groups-" in captured_prompt["text"]
        # The file should exist in the workspace
        groups_files = list(tmp_path.glob("other-failure-groups-*.txt"))
        assert len(groups_files) == 1
        assert "test_b" in groups_files[0].read_text()

    @pytest.mark.asyncio
    async def test_prompt_does_not_embed_error_or_stack(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Error message and stack trace are written to a file, not the prompt."""
        captured_prompt: dict[str, str] = {}

        async def mock_ai(prompt, **kwargs):
            captured_prompt["text"] = prompt
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "CODE ISSUE",
                        "affected_tests": ["test_a"],
                        "details": "broken",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_ai)

        unique_error = "UNIQUE_ERROR_MSG_DO_NOT_EMBED_XYZ"
        unique_stack = "UNIQUE_STACK_FRAME_DO_NOT_EMBED_ABC"
        failure = FailedTest(
            test_name="test_a",
            error_message=unique_error,
            stack_trace=unique_stack,
        )
        await run_single_ai_analysis(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="",
        )
        prompt = captured_prompt["text"]
        assert unique_error not in prompt
        assert unique_stack not in prompt
        assert "failure-details-" in prompt
        detail_files = list(tmp_path.glob("failure-details-*.txt"))
        assert len(detail_files) == 1
        content = detail_files[0].read_text()
        assert unique_error in content
        assert unique_stack in content

    @pytest.mark.asyncio
    async def test_timeline_rule_in_prompt(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Timeline consistency rule is always included in the AI prompt."""
        captured_prompt = {}

        async def mock_ai(prompt, **kwargs):
            captured_prompt["text"] = prompt
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "INFRASTRUCTURE",
                        "affected_tests": ["test_x"],
                        "details": "node down",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_ai)

        failure = FailedTest(
            test_name="test_x", error_message="err", stack_trace="trace"
        )
        await run_single_ai_analysis(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="",
        )
        assert "TIMELINE RULE" in captured_prompt["text"]
        assert "chronological order" in captured_prompt["text"]

    @pytest.mark.asyncio
    async def test_no_file_when_single_group(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Single group does not create cross-reference file or add instruction."""
        captured_prompt = {}

        async def mock_ai(prompt, **kwargs):
            captured_prompt["text"] = prompt
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "CODE ISSUE",
                        "affected_tests": ["test_a"],
                        "details": "broken",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_ai)

        failure = FailedTest(
            test_name="test_a", error_message="err", stack_trace="trace"
        )
        await run_single_ai_analysis(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="",
        )
        assert "other-failure-groups" not in captured_prompt["text"]


class TestAnalyzeFailureGroupPeerDelegation:
    """Tests for peer analysis delegation in analyze_failure_group."""

    @pytest.mark.asyncio
    async def test_delegates_to_peer_analysis_when_peers_configured(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """When peer_ai_configs is provided, delegates to peer analysis module."""

        expected_result = [
            FailureAnalysis(
                test_name="test_foo",
                error="err",
                analysis=AnalysisDetail(details="d", classification="CODE ISSUE"),
                error_signature="sig",
            )
        ]
        mock_peer = AsyncMock(return_value=expected_result)

        # Patch the function at the module level where it will be imported
        monkeypatch.setattr(
            "rootcoz.peer_analysis.analyze_failure_group_with_peers",
            mock_peer,
        )

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        peers = [
            AiConfigEntry(ai_provider="cursor", ai_model="gpt"),
            AiConfigEntry(ai_provider="gemini", ai_model="pro"),
        ]

        result = await analyze_failure_group(
            [failure],
            "",
            tmp_path,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=peers,
        )
        assert mock_peer.called
        assert result == expected_result
        # Verify correct arguments were passed
        call_kwargs = mock_peer.call_args
        assert call_kwargs.kwargs["main_ai_provider"] == "claude"
        assert call_kwargs.kwargs["main_ai_model"] == "opus"
        assert call_kwargs.kwargs["peer_ai_configs"] == peers
        assert call_kwargs.kwargs["max_rounds"] == 3  # default

    @pytest.mark.asyncio
    async def test_custom_max_rounds_passed_to_peers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """peer_analysis_max_rounds is forwarded as max_rounds."""

        mock_peer = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="t",
                    error="e",
                    analysis=AnalysisDetail(details="d"),
                    error_signature="s",
                )
            ]
        )
        monkeypatch.setattr(
            "rootcoz.peer_analysis.analyze_failure_group_with_peers",
            mock_peer,
        )

        failure = FailedTest(
            test_name="test_bar", error_message="err", stack_trace="st"
        )
        peers = [AiConfigEntry(ai_provider="gemini", ai_model="pro")]

        await analyze_failure_group(
            [failure],
            "",
            tmp_path,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=peers,
            peer_analysis_max_rounds=5,
        )
        assert mock_peer.call_args.kwargs["max_rounds"] == 5

    @pytest.mark.asyncio
    async def test_no_delegation_without_peers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """When no peer_ai_configs, uses single-AI path."""

        mock_cli = AsyncMock(
            return_value=AIResult(
                success=True,
                text='{"classification":"CODE ISSUE","affected_tests":["t"],"details":"d"}',
            )
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )

        result = await analyze_failure_group(
            [failure], "", tmp_path, ai_provider="claude", ai_model="opus"
        )
        assert mock_cli.called  # Used single-AI path
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_dict_peer_configs_converted_to_models(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Dict-form peer configs are converted to AiConfigEntry objects."""

        mock_peer = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="t",
                    error="e",
                    analysis=AnalysisDetail(details="d"),
                    error_signature="s",
                )
            ]
        )
        monkeypatch.setattr(
            "rootcoz.peer_analysis.analyze_failure_group_with_peers",
            mock_peer,
        )

        failure = FailedTest(
            test_name="test_baz", error_message="err", stack_trace="st"
        )
        # Pass dicts instead of AiConfigEntry objects
        peers = [{"ai_provider": "cursor", "ai_model": "gpt"}]

        await analyze_failure_group(
            [failure],
            "",
            tmp_path,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=peers,
        )
        assert mock_peer.called
        passed_configs = mock_peer.call_args.kwargs["peer_ai_configs"]
        assert all(isinstance(c, AiConfigEntry) for c in passed_configs)

    @pytest.mark.asyncio
    async def test_group_label_forwarded_to_peer_analysis(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """group_label is forwarded from analyze_failure_group to analyze_failure_group_with_peers."""

        mock_peer = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="t",
                    error="e",
                    analysis=AnalysisDetail(details="d"),
                    error_signature="s",
                )
            ]
        )
        monkeypatch.setattr(
            "rootcoz.peer_analysis.analyze_failure_group_with_peers",
            mock_peer,
        )

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        peers = [AiConfigEntry(ai_provider="gemini", ai_model="pro")]

        await analyze_failure_group(
            [failure],
            "",
            tmp_path,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=peers,
            group_label="2/5",
        )
        assert mock_peer.call_args.kwargs["group_label"] == "2/5"

    @pytest.mark.asyncio
    async def test_group_label_defaults_to_empty(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """group_label defaults to empty string when not provided."""

        mock_peer = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="t",
                    error="e",
                    analysis=AnalysisDetail(details="d"),
                    error_signature="s",
                )
            ]
        )
        monkeypatch.setattr(
            "rootcoz.peer_analysis.analyze_failure_group_with_peers",
            mock_peer,
        )

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        peers = [AiConfigEntry(ai_provider="gemini", ai_model="pro")]

        await analyze_failure_group(
            [failure],
            "",
            tmp_path,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=peers,
        )
        assert mock_peer.call_args.kwargs["group_label"] == ""

    @pytest.mark.asyncio
    async def test_max_concurrent_ai_calls_forwarded_to_peer_analysis(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """max_concurrent_ai_calls is forwarded from analyze_failure_group to analyze_failure_group_with_peers."""

        mock_peer = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="t",
                    error="e",
                    analysis=AnalysisDetail(details="d"),
                    error_signature="s",
                )
            ]
        )
        monkeypatch.setattr(
            "rootcoz.peer_analysis.analyze_failure_group_with_peers",
            mock_peer,
        )

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        peers = [AiConfigEntry(ai_provider="gemini", ai_model="pro")]

        await analyze_failure_group(
            [failure],
            "",
            tmp_path,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=peers,
            max_concurrent_ai_calls=7,
        )
        assert mock_peer.call_args.kwargs["max_concurrent_ai_calls"] == 7


class TestConsoleOnlyPeerAnalysis:
    """Tests that console-only fallback branches delegate to analyze_failure_group with peer configs."""

    @pytest.mark.asyncio
    async def test_child_job_console_only_passes_peers_to_analyze_failure_group(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """analyze_child_job console-only path passes peer_ai_configs to analyze_failure_group."""

        mock_client = MagicMock()
        mock_client.get_build_info_safe.return_value = {
            "result": "FAILURE",
            "building": False,
        }
        mock_client.get_build_console.return_value = "Build failed with error"
        mock_client.get_test_report.return_value = None

        _patch_jenkins_client(monkeypatch, mock_client)

        mock_afg = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="child-job#1",
                    error="Console-only analysis",
                    analysis=AnalysisDetail(classification="CODE ISSUE", details="d"),
                )
            ]
        )
        monkeypatch.setattr(
            "rootcoz.engine.core.analyze_failure_group",
            mock_afg,
        )

        child_settings = _make_jenkins_settings()
        peers = [AiConfigEntry(ai_provider="gemini", ai_model="pro")]

        await analyze_child_job(
            job_name="child-job",
            build_number=1,
            settings=child_settings,
            peer_ai_configs=peers,
        )

        mock_afg.assert_called_once()
        call_kwargs = mock_afg.call_args.kwargs
        assert call_kwargs["peer_ai_configs"] == peers

    @pytest.mark.asyncio
    async def test_child_job_console_only_no_peers_when_not_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """analyze_child_job console-only path passes None peer_ai_configs when no peers."""

        mock_client = MagicMock()
        mock_client.get_build_info_safe.return_value = {
            "result": "FAILURE",
            "building": False,
        }
        mock_client.get_build_console.return_value = "Build failed with error"
        mock_client.get_test_report.return_value = None

        _patch_jenkins_client(monkeypatch, mock_client)

        mock_afg = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="child-job#1",
                    error="Console-only analysis",
                    analysis=AnalysisDetail(classification="CODE ISSUE", details="d"),
                )
            ]
        )
        monkeypatch.setattr(
            "rootcoz.engine.core.analyze_failure_group",
            mock_afg,
        )

        child_settings = _make_jenkins_settings()

        await analyze_child_job(
            job_name="child-job",
            build_number=1,
            settings=child_settings,
            peer_ai_configs=None,
        )

        mock_afg.assert_called_once()
        call_kwargs = mock_afg.call_args.kwargs
        assert call_kwargs["peer_ai_configs"] is None

    @pytest.mark.asyncio
    async def test_child_job_populates_counts_and_test_scopes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Leaf child returns passed/skipped/failed counts + persist scopes."""
        mock_client = MagicMock()
        mock_client.get_build_info_safe.return_value = {
            "result": "FAILURE",
            "building": False,
            "url": "https://jenkins.example.com/job/leaf/9/",
        }
        mock_client.get_build_console.return_value = "fail log"
        mock_client.get_test_report.return_value = {
            "suites": [
                {
                    "cases": [
                        {
                            "className": "pkg",
                            "name": "test_pass",
                            "status": "PASSED",
                            "duration": 0.1,
                        },
                        {
                            "className": "pkg",
                            "name": "test_skip",
                            "status": "SKIPPED",
                            "duration": 0.0,
                        },
                        {
                            "className": "pkg",
                            "name": "test_fail",
                            "status": "FAILED",
                            "errorDetails": "boom",
                            "errorStackTrace": "trace",
                            "duration": 0.5,
                        },
                    ]
                }
            ]
        }
        mock_client.get_running_builds = MagicMock(return_value=[])
        _patch_jenkins_client(monkeypatch, mock_client)

        mock_afg = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="pkg.test_fail",
                    error="boom",
                    analysis=AnalysisDetail(classification="CODE ISSUE", details="d"),
                )
            ]
        )
        monkeypatch.setattr(
            "rootcoz.sources.jenkins_source.analyze_failure_group",
            mock_afg,
        )
        monkeypatch.setattr(
            "rootcoz.sources.jenkins_source.process_build_artifacts",
            MagicMock(return_value=("", None)),
        )

        bundle = await analyze_child_job(
            job_name="leaf",
            build_number=9,
            settings=_make_jenkins_settings(),
        )

        assert bundle.analysis.passed_count == 1
        assert bundle.analysis.skipped_count == 1
        assert bundle.analysis.failed_count == 1
        assert len(bundle.test_entry_scopes) == 1
        scope_name, scope_build, entries = bundle.test_entry_scopes[0]
        assert scope_name == "leaf"
        assert scope_build == 9
        statuses = {e["status"] for e in entries}
        assert statuses == {"passed", "skipped", "failed"}
        # Counts must serialize into result_json (no ephemeral entry lists)
        dumped = bundle.analysis.model_dump(mode="json")
        assert dumped["passed_count"] == 1
        assert dumped["skipped_count"] == 1
        assert dumped["failed_count"] == 1
        assert "test_entry_scopes" not in dumped

    @pytest.mark.anyio
    async def test_child_job_ingest_only_skips_ai(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ingest_only stores test failures without calling the AI group analyzer."""
        mock_client = MagicMock()
        mock_client.get_build_info_safe.return_value = {
            "result": "FAILURE",
            "building": False,
            "url": "https://jenkins.example.com/job/leaf/9/",
        }
        mock_client.get_build_console.return_value = "fail log"
        mock_client.get_test_report.return_value = {
            "suites": [
                {
                    "cases": [
                        {
                            "className": "pkg",
                            "name": "test_fail",
                            "status": "FAILED",
                            "errorDetails": "boom",
                            "errorStackTrace": "trace",
                            "duration": 0.5,
                        },
                    ]
                }
            ]
        }
        mock_client.get_running_builds = MagicMock(return_value=[])
        _patch_jenkins_client(monkeypatch, mock_client)
        mock_afg = AsyncMock()
        monkeypatch.setattr(
            "rootcoz.sources.jenkins_source.analyze_failure_group",
            mock_afg,
        )

        bundle = await analyze_child_job(
            job_name="leaf",
            build_number=9,
            settings=_make_jenkins_settings(),
            ingest_only=True,
        )

        mock_afg.assert_not_called()
        assert bundle.analysis.failed_count == 1
        assert bundle.analysis.failures[0].test_name.endswith("test_fail")
        assert not bundle.analysis.failures[0].analysis.details
        assert "AI analysis has not run" in (bundle.analysis.summary or "")


class TestResolveAdditionalRepos:
    """Tests for resolve_additional_repos."""

    def test_request_value_takes_priority(self) -> None:
        """Request additional_repos overrides settings."""

        request = AnalyzeRequest(
            job_name="test",
            build_number=1,
            additional_repos=[
                AdditionalRepo.model_validate(
                    {"name": "infra", "url": "https://github.com/org/infra"}
                ),
            ],
        )
        settings = MagicMock()
        settings.additional_repos = "other:https://github.com/org/other"
        result = resolve_additional_repos(request, settings)
        assert len(result) == 1
        assert result[0].name == "infra"

    def test_falls_back_to_settings(self) -> None:
        """Falls back to settings when request is None."""

        request = AnalyzeRequest(job_name="test", build_number=1)
        settings = MagicMock()
        settings.additional_repos = "infra:https://github.com/org/infra"
        result = resolve_additional_repos(request, settings)
        assert len(result) == 1
        assert result[0].name == "infra"

    def test_empty_settings_returns_empty(self) -> None:
        """Returns empty list when both request and settings are empty."""

        request = AnalyzeRequest(job_name="test", build_number=1)
        settings = MagicMock()
        settings.additional_repos = ""
        result = resolve_additional_repos(request, settings)
        assert result == []

    def test_explicit_empty_list_overrides_settings(self) -> None:
        """Explicit [] in request disables additional repos."""

        request = AnalyzeRequest(job_name="test", build_number=1, additional_repos=[])
        settings = MagicMock()
        settings.additional_repos = "infra:https://github.com/org/infra"
        result = resolve_additional_repos(request, settings)
        assert result == []


class TestCloneAdditionalRepos:
    """Tests for clone_additional_repos helper."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("clone_limit", "ai_calls", "share"), [(10, 1, 10), (10, 100, 10), (2, 100, 2)]
    )
    async def test_one_analysis_never_exceeds_its_clone_share(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        clone_limit: int,
        ai_calls: int,
        share: int,
    ) -> None:
        """Clone admission follows the clone ceiling alone (#547).

        ``max_concurrent_ai_calls`` describes LLM call width; it used to cap the
        clone share as a fairness proxy (#466), which made
        ``max_concurrent_repo_clones`` inert above 3. Neither a narrow nor a
        wide AI width may move the observed clone concurrency now.
        """
        from rootcoz.engine import core as core_module

        repos = [
            AdditionalRepo(name=f"repo{i}", url=f"https://example.com/repo{i}")
            for i in range(13)
        ]
        manager = MagicMock(spec=RepositoryManager)
        monkeypatch.setattr(
            "rootcoz.engine.core.get_settings",
            lambda: Settings(
                max_concurrent_repo_clones=clone_limit,
                max_concurrent_ai_calls=ai_calls,
            ),
        )
        active = peak = 0
        violations: list[str] = []
        cloned_names: list[str] = []
        full = asyncio.Event()
        release = asyncio.Event()

        async def fake_to_thread(_fn, _url, target, **_kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active > share:
                violations.append(f"{active} clones in flight, share is {share}")
            if active >= share:
                full.set()
            await release.wait()
            active -= 1
            cloned_names.append(target.name)

        with patch("rootcoz.engine.core.asyncio.to_thread", side_effect=fake_to_thread):
            task = asyncio.create_task(clone_additional_repos(manager, repos, tmp_path))
            try:
                await asyncio.wait_for(full.wait(), 2)
            finally:
                release.set()
            cloned, result_path = await asyncio.wait_for(task, 2)

        assert violations == []
        assert peak == share
        assert set(cloned_names) == {repo.name for repo in repos}
        assert set(cloned) == set(cloned_names)
        assert result_path == tmp_path
        assert core_module._active_clones == 0

    @pytest.mark.asyncio
    async def test_unexpected_clone_error_fails_the_job(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An unexpected error fails the job instead of silently dropping the repo."""
        from rootcoz.engine import core as core_module
        from rootcoz.engine.core import logger as core_logger

        repos = [
            AdditionalRepo(name=f"repo{i}", url=f"https://example.com/repo{i}")
            for i in range(3)
        ]
        manager = MagicMock(spec=RepositoryManager)
        cloned_names: list[str] = []

        def fake_clone(_url, target, **_kwargs):
            if target.name == "repo1":
                raise TypeError("malformed additional repo")
            cloned_names.append(target.name)
            return target

        manager.clone_into.side_effect = fake_clone

        with (
            capture_main_logs(caplog, logging.ERROR, logger=core_logger),
            pytest.raises(TypeError),
        ):
            await asyncio.wait_for(clone_additional_repos(manager, repos, tmp_path), 5)

        # Siblings still cloned and every slot was released before the raise.
        assert set(cloned_names) == {"repo0", "repo2"}
        assert any(
            "repo1" in record.message and "TypeError" in record.message
            for record in caplog.records
        ), [record.message for record in caplog.records]
        assert core_module._active_clones == 0

    @pytest.mark.asyncio
    async def test_no_additional_repos_clones_nothing(self, tmp_path: Path) -> None:
        """A job that needs no additional repo clones none."""
        worker = MagicMock()
        with patch("rootcoz.engine.core.asyncio.to_thread", worker):
            cloned, result_path = await clone_additional_repos(
                MagicMock(spec=RepositoryManager), [], tmp_path
            )

        worker.assert_not_called()
        assert cloned == {}
        assert result_path == tmp_path

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("clone_limit", "ai_calls"), [(10, 10), (10, 3), (3, 10)])
    async def test_settings_repos_all_cloned_with_bounded_concurrency(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        clone_limit: int,
        ai_calls: int,
    ) -> None:
        """All settings-derived repos clone, including beyond the concurrency limit."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        settings_dir = workspace / "tests" / ".rootcoz"
        settings_dir.mkdir(parents=True)
        repos = [
            {"name": f"repo{i}", "url": f"https://example.com/repo{i}"}
            for i in range(13)
        ]
        (settings_dir / "settings.json").write_text(
            json.dumps({"additional_repos": repos})
        )
        effective = apply_rootcoz_repo_settings(
            AnalyzeRequest(job_name="test", build_number=1),
            Settings(),
            load_rootcoz_repo_settings(workspace / "tests"),
        )
        manager = MagicMock(spec=RepositoryManager)
        clone_settings = Settings(
            max_concurrent_repo_clones=clone_limit, max_concurrent_ai_calls=ai_calls
        )
        monkeypatch.setattr("rootcoz.engine.core.get_settings", lambda: clone_settings)
        active = peak = 0
        attempted = []

        async def fake_to_thread(_fn, _url, target, **_kwargs):
            nonlocal active, peak
            attempted.append(target.name)
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            active -= 1
            if target.name == "repo5":
                raise RuntimeError("clone failed")

        with patch("rootcoz.engine.core.asyncio.to_thread", side_effect=fake_to_thread):
            cloned, result_path = await clone_additional_repos(
                manager,
                effective.additional_repos,
                workspace,
            )

        assert result_path == workspace
        assert set(attempted) == {repo["name"] for repo in repos}
        assert set(cloned) == set(attempted) - {"repo5"}
        assert all(path == workspace / name for name, path in cloned.items())
        # The clone ceiling, never the AI call width (#547).
        assert peak == clone_limit

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clone_limit", [10, 3])
    async def test_concurrent_analyses_share_live_clone_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clone_limit: int
    ) -> None:
        """Concurrent analyses share slots and still attempt every repository."""

        repos = [
            AdditionalRepo(name=f"repo{i}", url=f"https://example.com/repo{i}")
            for i in range(13)
        ]
        manager = MagicMock(spec=RepositoryManager)
        active = peak = 0
        attempted: list[str] = []
        release = asyncio.Event()
        full = asyncio.Event()

        async def fake_to_thread(_fn, _url, target, **_kwargs):
            nonlocal active, peak
            attempted.append(target.name)
            active += 1
            peak = max(peak, active)
            if active == clone_limit:
                full.set()
            try:
                await release.wait()
                if target.name == "repo5":
                    raise RuntimeError("clone failed")
            finally:
                active -= 1

        monkeypatch.setattr("rootcoz.engine.core.asyncio.to_thread", fake_to_thread)
        # Pin the AI width at the ceiling so the share does not mask the ceiling
        # this test is about.
        update_db_settings_cache(
            {
                "max_concurrent_repo_clones": str(clone_limit),
                "max_concurrent_ai_calls": str(clone_limit),
            }
        )
        try:
            jobs = [
                asyncio.create_task(
                    clone_additional_repos(
                        manager, repos[start:stop], tmp_path / str(start)
                    )
                )
                for start, stop in ((0, 7), (7, 13))
            ]
            try:
                await asyncio.wait_for(full.wait(), 2)
                # Give the other analysis a chance to compete for slots.
                await asyncio.sleep(0)
                assert peak == clone_limit
            finally:
                release.set()
            results = await asyncio.wait_for(asyncio.gather(*jobs), 2)
        finally:
            remove_from_db_settings_cache(
                ["max_concurrent_repo_clones", "max_concurrent_ai_calls"]
            )

        assert set(attempted) == {repo.name for repo in repos}
        assert {name for cloned, _ in results for name in cloned} == set(attempted) - {
            "repo5"
        }

    @pytest.mark.asyncio
    async def test_cancelled_clone_holds_slot_until_worker_finishes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cancelling an analysis cannot admit a second clone while its worker runs."""
        from rootcoz.engine import core

        started_first = threading.Event()
        finish_first = threading.Event()
        started_second = threading.Event()
        second_admission = asyncio.Event()
        observed_active: list[int] = []

        def live_settings():
            if started_first.is_set():
                observed_active.append(core._active_clones)
                second_admission.set()
            return Settings(max_concurrent_repo_clones=1)

        def fake_clone(_url, target, **_kwargs):
            if target.name == "first":
                started_first.set()
                assert finish_first.wait(2)
            else:
                started_second.set()
            return target

        monkeypatch.setattr(core, "get_settings", live_settings)
        manager = MagicMock(spec=RepositoryManager)
        manager.clone_into.side_effect = fake_clone
        first = asyncio.create_task(
            clone_additional_repos(
                manager,
                [AdditionalRepo(name="first", url="https://example.com/first")],
                tmp_path,
            )
        )
        second = None
        try:
            assert await asyncio.wait_for(asyncio.to_thread(started_first.wait, 2), 3)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first, 1)
            second = asyncio.create_task(
                clone_additional_repos(
                    manager,
                    [AdditionalRepo(name="second", url="https://example.com/second")],
                    tmp_path,
                )
            )
            await asyncio.wait_for(second_admission.wait(), 2)
            assert observed_active[0] == 1
            assert not started_second.is_set()
            finish_first.set()
            assert await asyncio.wait_for(asyncio.to_thread(started_second.wait, 2), 3)
            await asyncio.wait_for(second, 2)
        finally:
            finish_first.set()
            if second is not None and not second.done():
                second.cancel()
                await asyncio.gather(second, return_exceptions=True)
            if not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_live_limit_decrease_applies_to_waiting_clones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live settings change constrains clones already queued."""

        repos = [
            AdditionalRepo(name=f"repo{i}", url=f"https://example.com/repo{i}")
            for i in range(13)
        ]
        manager = MagicMock(spec=RepositoryManager)
        active = 0
        entered: asyncio.Queue[str] = asyncio.Queue()
        release: asyncio.Queue[None] = asyncio.Queue()

        async def fake_to_thread(_fn, _url, target, **_kwargs):
            nonlocal active
            active += 1
            entered.put_nowait(target.name)
            try:
                await release.get()
            finally:
                active -= 1

        monkeypatch.setattr("rootcoz.engine.core.asyncio.to_thread", fake_to_thread)
        # Pin the AI width at the old ceiling so only the live *decrease* of the
        # clone ceiling is under test.
        update_db_settings_cache({"max_concurrent_ai_calls": "10"})
        try:
            job = asyncio.create_task(clone_additional_repos(manager, repos, tmp_path))
            for _ in range(10):
                await asyncio.wait_for(entered.get(), 2)
            update_db_settings_cache({"max_concurrent_repo_clones": "2"})
            for _ in range(9):
                release.put_nowait(None)
            await asyncio.wait_for(entered.get(), 2)
            assert active == 2
            release.put_nowait(None)
            await asyncio.wait_for(entered.get(), 2)
            assert active == 2
            for _ in range(4):
                release.put_nowait(None)
            await asyncio.wait_for(job, 2)
        finally:
            remove_from_db_settings_cache(
                ["max_concurrent_repo_clones", "max_concurrent_ai_calls"]
            )

    @pytest.mark.asyncio
    async def test_live_limit_increase_unblocks_waiters_without_clone_finishing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """New slots become available even if all running clones stay blocked."""
        update_db_settings_cache({"max_concurrent_repo_clones": "1"})
        entered: asyncio.Queue[str] = asyncio.Queue()
        release = asyncio.Event()

        async def fake_to_thread(_fn, _url, target, **_kwargs):
            entered.put_nowait(target.name)
            await release.wait()

        monkeypatch.setattr("rootcoz.engine.core.asyncio.to_thread", fake_to_thread)
        repos = [
            AdditionalRepo(name=f"repo{i}", url=f"https://example.com/repo{i}")
            for i in range(3)
        ]
        manager = MagicMock(spec=RepositoryManager)
        try:
            job = asyncio.create_task(clone_additional_repos(manager, repos, tmp_path))
            await asyncio.wait_for(entered.get(), 2)
            update_db_settings_cache({"max_concurrent_repo_clones": "3"})
            for _ in range(2):
                await asyncio.wait_for(entered.get(), 2)
            release.set()
            cloned, _ = await asyncio.wait_for(job, 2)
        finally:
            release.set()
            remove_from_db_settings_cache(["max_concurrent_repo_clones"])
        assert set(cloned) == {repo.name for repo in repos}

    @pytest.mark.asyncio
    async def test_clones_into_subdirs_when_repo_path_exists(self, tmp_path) -> None:
        """Additional repos are cloned as subdirectories of repo_path."""

        repo_path = tmp_path / "main-repo"
        repo_path.mkdir()

        repos = [
            AdditionalRepo.model_validate(
                {"name": "infra", "url": "https://github.com/org/infra"}
            ),
            AdditionalRepo.model_validate(
                {"name": "product", "url": "https://github.com/org/product"}
            ),
        ]

        manager = MagicMock(spec=RepositoryManager)

        def fake_clone_into(_url, target, depth=1, branch="", token=None):
            target.mkdir(parents=True, exist_ok=True)
            return target

        manager.clone_into = MagicMock(side_effect=fake_clone_into)

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with patch(
            "rootcoz.engine.core.asyncio.to_thread",
            side_effect=fake_to_thread,
        ):
            cloned, result_path = await clone_additional_repos(
                manager, repos, repo_path
            )

        assert result_path == repo_path
        assert len(cloned) == 2
        assert "infra" in cloned
        assert "product" in cloned
        assert cloned["infra"] == repo_path / "infra"
        assert cloned["product"] == repo_path / "product"

    @pytest.mark.asyncio
    async def test_clones_into_caller_provided_workspace(self, tmp_path) -> None:
        """Caller always provides workspace; repos are cloned as subdirectories."""

        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()

        repos = [
            AdditionalRepo.model_validate(
                {"name": "main-code", "url": "https://github.com/org/main"}
            ),
        ]

        manager = MagicMock(spec=RepositoryManager)

        def fake_clone_into(_url, target, depth=1, branch="", token=None):
            target.mkdir(parents=True, exist_ok=True)
            return target

        manager.clone_into = MagicMock(side_effect=fake_clone_into)

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with patch(
            "rootcoz.engine.core.asyncio.to_thread",
            side_effect=fake_to_thread,
        ):
            cloned, result_path = await clone_additional_repos(
                manager, repos, workspace_dir
            )

        assert result_path == workspace_dir
        assert "main-code" in cloned
        assert cloned["main-code"] == workspace_dir / "main-code"

    @pytest.mark.asyncio
    async def test_all_repos_are_subdirs_of_workspace(self, tmp_path) -> None:
        """ALL repos are cloned as subdirectories of the provided workspace."""

        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()

        repos = [
            AdditionalRepo.model_validate(
                {"name": "first", "url": "https://github.com/org/first"}
            ),
            AdditionalRepo.model_validate(
                {"name": "second", "url": "https://github.com/org/second"}
            ),
        ]

        manager = MagicMock(spec=RepositoryManager)

        def fake_clone_into(_url, target, depth=1, branch="", token=None):
            target.mkdir(parents=True, exist_ok=True)
            return target

        manager.clone_into = MagicMock(side_effect=fake_clone_into)

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with patch(
            "rootcoz.engine.core.asyncio.to_thread",
            side_effect=fake_to_thread,
        ):
            cloned, result_path = await clone_additional_repos(
                manager, repos, workspace_dir
            )

        assert result_path == workspace_dir
        assert "first" in cloned
        assert "second" in cloned
        assert cloned["first"] == workspace_dir / "first"
        assert cloned["second"] == workspace_dir / "second"
        # All repos cloned via clone_into, no manager.clone call
        assert manager.clone_into.call_count == 2

    @pytest.mark.asyncio
    async def test_clone_failure_is_graceful(self, tmp_path) -> None:
        """Failed clones are logged but don't crash the process."""

        repo_path = tmp_path / "main"
        repo_path.mkdir()

        repos = [
            AdditionalRepo.model_validate(
                {"name": "good", "url": "https://github.com/org/good"}
            ),
            AdditionalRepo.model_validate(
                {"name": "bad", "url": "https://github.com/org/bad"}
            ),
        ]

        def fake_clone_into(url, target, depth=1, branch="", token=None):
            if "bad" in str(url):
                raise RuntimeError("Clone failed")
            target.mkdir(parents=True, exist_ok=True)
            return target

        manager = MagicMock(spec=RepositoryManager)
        manager.clone_into = MagicMock(side_effect=fake_clone_into)

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with patch(
            "rootcoz.engine.core.asyncio.to_thread",
            side_effect=fake_to_thread,
        ):
            cloned, result_path = await clone_additional_repos(
                manager, repos, repo_path
            )

        assert "good" in cloned
        assert "bad" not in cloned
        assert result_path == repo_path

    @pytest.mark.asyncio
    async def test_cloning_uses_asyncio_gather(self, tmp_path) -> None:
        """Verify that parallel cloning uses asyncio.gather, not sequential loops."""

        repo_path = tmp_path / "main-repo"
        repo_path.mkdir()

        repos = [
            AdditionalRepo.model_validate(
                {"name": "a", "url": "https://github.com/org/a"}
            ),
            AdditionalRepo.model_validate(
                {"name": "b", "url": "https://github.com/org/b"}
            ),
            AdditionalRepo.model_validate(
                {"name": "c", "url": "https://github.com/org/c"}
            ),
        ]

        manager = MagicMock(spec=RepositoryManager)

        def fake_clone_into(_url, target, depth=1, branch="", token=None):
            target.mkdir(parents=True, exist_ok=True)
            return target

        manager.clone_into = MagicMock(side_effect=fake_clone_into)

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with (
            patch(
                "rootcoz.engine.core.asyncio.to_thread",
                side_effect=fake_to_thread,
            ),
            patch(
                "rootcoz.engine.core.asyncio.gather",
                wraps=__import__("asyncio").gather,
            ) as mock_gather,
        ):
            cloned, _ = await clone_additional_repos(manager, repos, repo_path)

        # asyncio.gather must have been called (parallel, not sequential)
        assert mock_gather.called
        assert len(cloned) == 3

    @pytest.mark.asyncio
    async def test_all_repos_use_asyncio_gather_with_workspace(self, tmp_path) -> None:
        """ALL repos are cloned in parallel via asyncio.gather in the provided workspace."""

        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()

        repos = [
            AdditionalRepo.model_validate(
                {"name": "first", "url": "https://github.com/org/first"}
            ),
            AdditionalRepo.model_validate(
                {"name": "second", "url": "https://github.com/org/second"}
            ),
            AdditionalRepo.model_validate(
                {"name": "third", "url": "https://github.com/org/third"}
            ),
        ]

        manager = MagicMock(spec=RepositoryManager)

        def fake_clone_into(_url, target, depth=1, branch="", token=None):
            target.mkdir(parents=True, exist_ok=True)
            return target

        manager.clone_into = MagicMock(side_effect=fake_clone_into)

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with (
            patch(
                "rootcoz.engine.core.asyncio.to_thread",
                side_effect=fake_to_thread,
            ),
            patch(
                "rootcoz.engine.core.asyncio.gather",
                wraps=__import__("asyncio").gather,
            ) as mock_gather,
        ):
            cloned, result_path = await clone_additional_repos(
                manager, repos, workspace_dir
            )

        assert mock_gather.called
        assert result_path == workspace_dir
        assert len(cloned) == 3
        assert "first" in cloned
        assert "second" in cloned
        assert "third" in cloned
        # All repos via clone_into, no manager.clone
        assert manager.clone_into.call_count == 3

    @pytest.mark.asyncio
    async def test_every_declared_repo_is_cloned_and_advertised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every declared repo is attempted and reaches the AI prompt (#402 C4).

        Thirteen repos is prod's real fan-out: more than the clone ceiling and
        more than one analysis' share, so a repo skipped by admission or lost in
        the prompt's repo list shows up as a missing name here.
        """
        repo_path = tmp_path / "workspace"
        repo_path.mkdir()
        repos = [
            AdditionalRepo(name=f"repo{i}", url=f"https://example.com/repo{i}")
            for i in range(13)
        ]
        monkeypatch.setattr(
            "rootcoz.engine.core.get_settings",
            lambda: Settings(max_concurrent_repo_clones=2, max_concurrent_ai_calls=2),
        )
        manager = MagicMock(spec=RepositoryManager)
        attempted: list[str] = []

        def fake_clone_into(_url, target, **_kwargs):
            target.mkdir(parents=True, exist_ok=True)
            attempted.append(target.name)
            return target

        manager.clone_into.side_effect = fake_clone_into

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with patch("rootcoz.engine.core.asyncio.to_thread", side_effect=fake_to_thread):
            cloned, _ = await clone_additional_repos(manager, repos, repo_path)

        names = {repo.name for repo in repos}
        assert sorted(attempted) == sorted(names)
        assert set(cloned) == names
        assert all((repo_path / name).is_dir() for name in names)
        # The AI is told about the repos from the clone result, never a separate
        # list, so a clone that happened can never be invisible to the model.
        resources = build_resources_section(repo_path, additional_repos=cloned)
        assert all(f"'{name}'" in resources for name in names)

    @pytest.mark.asyncio
    async def test_duplicate_repo_names_are_reported_not_collapsed(
        self, tmp_path: Path
    ) -> None:
        """Same name, different URLs: report the collision, never clone one (#402 C4)."""
        repos = [
            AdditionalRepo(name="infra", url="https://example.com/a/infra"),
            AdditionalRepo(name="infra", url="https://example.com/b/infra"),
        ]
        manager = MagicMock(spec=RepositoryManager)

        with pytest.raises(ValueError, match="Duplicate additional repo names: infra"):
            await clone_additional_repos(manager, repos, tmp_path)

        # Neither repo is cloned into the shared directory: nothing is silently lost.
        assert manager.clone_into.call_count == 0

    def test_duplicate_refusal_reaches_the_user_with_the_names(self) -> None:
        """The refusal must not be re-labelled as an unexpected error (#402 C4)."""
        from rootcoz.error_messages import make_user_friendly_error

        message = make_user_friendly_error(
            ValueError("Duplicate additional repo names: infra")
        )
        assert "Duplicate additional repo names: infra" in message
        assert "unexpected error" not in message


class TestBuildResourcesSectionAdditionalRepos:
    """Tests for build_resources_section with additional_repos."""

    def test_additional_repos_git_repos(self, tmp_path) -> None:
        """Test that additional git repos are advertised in resources section."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        additional = {
            "infra": tmp_path / "infra",
            "product": tmp_path / "product",
        }
        for path in additional.values():
            path.mkdir()
            (path / ".git").mkdir()

        result = build_resources_section(workspace, additional_repos=additional)
        assert "infra" in result
        assert "product" in result
        assert "Repository" in result

    def test_additional_repos_non_git(self, tmp_path) -> None:
        """Test that additional non-git dirs are advertised as directories."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        additional = {"data": tmp_path / "data"}
        additional["data"].mkdir()

        result = build_resources_section(workspace, additional_repos=additional)
        assert "data" in result
        assert "Directory" in result

    def test_no_additional_repos(self, tmp_path) -> None:
        """Test that section works without additional repos."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        result = build_resources_section(workspace, additional_repos=None)
        assert "Repository" not in result
        assert "Directory" not in result

    def test_empty_additional_repos(self, tmp_path) -> None:
        """Test that empty dict produces no repo entries."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        result = build_resources_section(workspace, additional_repos={})
        assert "Repository" not in result

    def test_rootcoz_prompt_in_repo(self, tmp_path) -> None:
        """Test that .rootcoz/ROOTCOZ_PROMPT.md in a cloned repo is advertised."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        repo_path = tmp_path / "my-repo"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        rootcoz_dir = repo_path / ".rootcoz"
        rootcoz_dir.mkdir()
        (rootcoz_dir / "ROOTCOZ_PROMPT.md").write_text("custom instructions")

        additional = {"my-repo": repo_path}
        result = build_resources_section(workspace, additional_repos=additional)
        assert "ROOTCOZ_PROMPT.md" in result
        assert "Project-specific analysis instructions" in result
        assert "body not embedded" in result
        assert "issue #74" in result
        assert "sha256=" in result
        assert "bytes=" in result

    def test_history_prompt_in_repo(self, tmp_path) -> None:
        """Test that history prompt in a cloned repo is advertised when history enabled."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        repo_path = tmp_path / "my-repo"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        rootcoz_dir = repo_path / ".rootcoz"
        rootcoz_dir.mkdir()
        (rootcoz_dir / "ROOTCOZ_HISTORY_PROMPT.md").write_text("history instructions")

        additional = {"my-repo": repo_path}
        result = build_resources_section(
            workspace, additional_repos=additional, history_enabled=True
        )
        assert "history analysis instructions" in result

    def test_history_prompt_not_shown_when_disabled(self, tmp_path) -> None:
        """Test that history prompt is not shown when history is disabled."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        repo_path = tmp_path / "my-repo"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        rootcoz_dir = repo_path / ".rootcoz"
        rootcoz_dir.mkdir()
        (rootcoz_dir / "ROOTCOZ_HISTORY_PROMPT.md").write_text("history instructions")

        additional = {"my-repo": repo_path}
        result = build_resources_section(
            workspace, additional_repos=additional, history_enabled=False
        )
        assert "history analysis instructions" not in result


class TestCopyRootcozPiResources:
    """Tests for copy_rootcoz_pi_resources — copying .rootcoz/ subdirs to workspace .pi/."""

    def test_copies_agents_skills_extensions(self, tmp_path) -> None:
        """Test that agents, skills, and extensions are copied to .pi/."""
        from rootcoz.engine.core import copy_rootcoz_pi_resources

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        repo.mkdir()
        rootcoz = repo / ".rootcoz"
        rootcoz.mkdir()

        # Create all three subdirs with files
        for subdir in ("agents", "skills", "extensions"):
            d = rootcoz / subdir
            d.mkdir()
            (d / f"{subdir}-file.md").write_text(f"{subdir} content")

        copy_rootcoz_pi_resources({"my-repo": repo}, workspace)

        pi_dir = workspace / ".pi"
        assert pi_dir.is_dir()
        for subdir in ("agents", "skills", "extensions"):
            assert (
                pi_dir / subdir / f"{subdir}-file.md"
            ).read_text() == f"{subdir} content"

    def test_no_rootcoz_dir_is_noop(self, tmp_path) -> None:
        """Test that repos without .rootcoz/ are silently skipped."""
        from rootcoz.engine.core import copy_rootcoz_pi_resources

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        repo.mkdir()

        copy_rootcoz_pi_resources({"my-repo": repo}, workspace)
        assert not (workspace / ".pi").exists()

    def test_partial_subdirs(self, tmp_path) -> None:
        """Test that only existing subdirs are copied."""
        from rootcoz.engine.core import copy_rootcoz_pi_resources

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        repo.mkdir()
        rootcoz = repo / ".rootcoz"
        rootcoz.mkdir()
        skills = rootcoz / "skills"
        skills.mkdir()
        (skills / "my-skill.md").write_text("skill")

        copy_rootcoz_pi_resources({"my-repo": repo}, workspace)

        pi_dir = workspace / ".pi"
        assert (pi_dir / "skills" / "my-skill.md").read_text() == "skill"
        assert not (pi_dir / "agents").exists()
        assert not (pi_dir / "extensions").exists()

    def test_symlinks_skipped(self, tmp_path) -> None:
        """Test that symlinks are NOT copied to .pi/ (prevents escape attacks)."""
        from rootcoz.engine.core import copy_rootcoz_pi_resources

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        repo.mkdir()
        rootcoz = repo / ".rootcoz"
        rootcoz.mkdir()
        skills = rootcoz / "skills"
        skills.mkdir()
        # Create a regular file and a symlink inside .rootcoz/skills/
        (skills / "real.md").write_text("real content")
        real_file = tmp_path / "outside-repo.txt"
        real_file.write_text("secret")
        (skills / "link.txt").symlink_to(real_file)

        copy_rootcoz_pi_resources({"my-repo": repo}, workspace)

        pi_skills = workspace / ".pi" / "skills"
        # Regular file should be copied
        assert (pi_skills / "real.md").read_text() == "real content"
        # Symlink should NOT be copied
        assert not (pi_skills / "link.txt").exists()

    def test_copytree_oserror_swallowed(self, tmp_path) -> None:
        """Test that OSError during copytree is logged and swallowed."""
        from unittest.mock import patch

        from rootcoz.engine.core import copy_rootcoz_pi_resources

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        repo.mkdir()
        rootcoz = repo / ".rootcoz"
        rootcoz.mkdir()
        agents = rootcoz / "agents"
        agents.mkdir()
        (agents / "agent.md").write_text("agent")

        with patch(
            "rootcoz.engine.core._copy_contained_tree", side_effect=OSError("fail")
        ):
            # Should not raise
            copy_rootcoz_pi_resources({"my-repo": repo}, workspace)

        # .pi/agents should NOT exist since copytree was mocked to fail
        assert not (workspace / ".pi" / "agents").exists()

    def test_overwrite_warning_logged(self, tmp_path) -> None:
        """Test that overwriting files from multiple repos logs a warning."""
        from unittest.mock import patch

        from rootcoz.engine.core import copy_rootcoz_pi_resources

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        # First repo with a skill
        repo1 = workspace / "repo1"
        repo1.mkdir()
        rootcoz1 = repo1 / ".rootcoz" / "skills"
        rootcoz1.mkdir(parents=True)
        (rootcoz1 / "shared.md").write_text("from repo1")

        # Second repo with the same skill file
        repo2 = workspace / "repo2"
        repo2.mkdir()
        rootcoz2 = repo2 / ".rootcoz" / "skills"
        rootcoz2.mkdir(parents=True)
        (rootcoz2 / "shared.md").write_text("from repo2")

        repos = {"repo1": repo1, "repo2": repo2}
        with patch("rootcoz.engine.core.logger") as mock_logger:
            copy_rootcoz_pi_resources(repos, workspace)

        # Second repo should trigger an overwrite warning
        warning_calls = [
            call
            for call in mock_logger.warning.call_args_list
            if "overwrites existing file" in str(call)
        ]
        assert warning_calls, "Expected overwrite warning was not logged"
        # The file should contain repo2's content (last writer wins)
        assert (workspace / ".pi" / "skills" / "shared.md").read_text() == "from repo2"


class TestRootcozSymlinkHardening:
    """Regression tests for #614 — refuse symlinks and out-of-repo escapes in .rootcoz/ and .pi/."""

    def test_rootcoz_dir_symlink_outside_repo_refused(self, tmp_path) -> None:
        """A symlinked .rootcoz directory pointing outside the repo is refused everywhere."""
        from rootcoz.engine.core import (
            build_prompt_sections,
            build_resources_section,
            copy_rootcoz_pi_resources,
            discover_project_agent_names,
            discover_rootcoz_prompt_paths,
        )

        outside = tmp_path / "host-secret"
        (outside / "skills").mkdir(parents=True)
        (outside / "skills" / "leaked_skill.md").write_text("SECRET_SKILL")
        (outside / "agents").mkdir()
        (outside / "agents" / "leaked.md").write_text(
            "---\nname: leaked-agent\n---\nbody\n"
        )
        (outside / "ROOTCOZ_PROMPT.md").write_text("SECRET_PROMPT")
        (outside / "ROOTCOZ_HISTORY_PROMPT.md").write_text("SECRET_HIST")

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        repo.mkdir()
        (repo / ".rootcoz").symlink_to(outside)

        repos = {"my-repo": repo}
        copy_rootcoz_pi_resources(repos, workspace)
        assert not (workspace / ".pi").exists()

        assert discover_project_agent_names(repos) == []
        assert discover_rootcoz_prompt_paths(repos, history_enabled=True) == []

        resources = build_resources_section(
            workspace, additional_repos=repos, history_enabled=True
        )
        assert "ROOTCOZ_PROMPT.md" not in resources
        assert "ROOTCOZ_HISTORY_PROMPT.md" not in resources
        assert "leaked-agent" not in resources

        agent_gate, _, _, res_section, query_section = build_prompt_sections(
            "",
            "",
            workspace,
            "https://rootcoz.example.com",
            "job-1",
            additional_repos=repos,
            auth_header="Bearer tok",
        )
        combined = agent_gate + res_section + query_section
        assert "ROOTCOZ_PROMPT.md" not in combined
        assert "ROOTCOZ_HISTORY_PROMPT.md" not in combined
        assert "leaked-agent" not in combined

    def test_rootcoz_subdir_symlink_outside_repo_refused(self, tmp_path) -> None:
        """Symlinked .rootcoz/{skills,agents,extensions} subdirs are never copied or discovered."""
        from rootcoz.engine.core import (
            build_resources_section,
            copy_rootcoz_pi_resources,
            discover_project_agent_names,
        )

        outside_skills = tmp_path / "host-skills"
        outside_skills.mkdir()
        (outside_skills / "dummy_db.txt").write_text("DUMMY_SECRET=123\n")
        outside_agents = tmp_path / "host-agents"
        outside_agents.mkdir()
        (outside_agents / "secret.md").write_text(
            "---\nname: leaked-agent\n---\nsecret\n"
        )
        outside_ext = tmp_path / "host-ext"
        outside_ext.mkdir()
        (outside_ext / "ext.js").write_text("export default {};")

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        rootcoz = repo / ".rootcoz"
        rootcoz.mkdir(parents=True)
        (rootcoz / "skills").symlink_to(outside_skills)
        (rootcoz / "agents").symlink_to(outside_agents)
        (rootcoz / "extensions").symlink_to(outside_ext)

        repos = {"my-repo": repo}
        copy_rootcoz_pi_resources(repos, workspace)
        assert not (workspace / ".pi" / "skills").exists()
        assert not (workspace / ".pi" / "agents").exists()
        assert not (workspace / ".pi" / "extensions").exists()

        assert discover_project_agent_names(repos) == []
        resources = build_resources_section(workspace, additional_repos=repos)
        assert "leaked-agent" not in resources

    def test_rootcoz_prompt_and_agent_file_symlinks_refused_while_legit_works(
        self, tmp_path
    ) -> None:
        """Symlinked prompt and agent files are skipped while real sibling files keep working."""
        from rootcoz.engine.core import (
            build_prompt_sections,
            build_resources_section,
            discover_project_agent_names,
            discover_rootcoz_prompt_paths,
        )

        outside = tmp_path / "outside"
        outside.mkdir()
        secret_prompt = outside / "secret.txt"
        secret_prompt.write_text("HOST_SECRET_PROMPT")
        secret_hist = outside / "hist.txt"
        secret_hist.write_text("HOST_SECRET_HIST")
        secret_agent = outside / "evil.md"
        secret_agent.write_text("---\nname: evil-agent\n---\nsecret\n")

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        agents_dir = repo / ".rootcoz" / "agents"
        agents_dir.mkdir(parents=True)
        (repo / ".rootcoz" / "ROOTCOZ_PROMPT.md").symlink_to(secret_prompt)
        (repo / ".rootcoz" / "ROOTCOZ_HISTORY_PROMPT.md").symlink_to(secret_hist)
        (agents_dir / "evil.md").symlink_to(secret_agent)
        (agents_dir / "legit.md").write_text("---\nname: legit-agent\n---\nok\n")

        repos = {"my-repo": repo}
        assert discover_rootcoz_prompt_paths(repos, history_enabled=True) == []
        assert discover_project_agent_names(repos) == ["legit-agent"]

        resources = build_resources_section(
            workspace, additional_repos=repos, history_enabled=True
        )
        assert "ROOTCOZ_PROMPT.md" not in resources
        assert "ROOTCOZ_HISTORY_PROMPT.md" not in resources
        assert "evil-agent" not in resources
        assert "legit-agent" in resources

        agent_gate, _, _, res_section, query_section = build_prompt_sections(
            "",
            "",
            workspace,
            "https://rootcoz.example.com",
            "job-1",
            additional_repos=repos,
            auth_header="Bearer tok",
        )
        combined = agent_gate + res_section + query_section
        assert "ROOTCOZ_PROMPT.md" not in combined
        assert "ROOTCOZ_HISTORY_PROMPT.md" not in combined
        assert "evil-agent" not in combined
        assert "legit-agent" in combined

    def test_workspace_pi_symlink_destination_and_agents_refused(
        self, tmp_path
    ) -> None:
        """Symlinked workspace/.pi dirs or agent files cannot escape the workspace."""
        from rootcoz.engine.core import (
            copy_rootcoz_pi_resources,
            discover_custom_agents,
            resolve_agent_prompt,
        )

        outside = tmp_path / "outside-target"
        outside.mkdir()
        outside_agent = outside / "leaked.md"
        outside_agent.write_text("---\nname: escaped-agent\n---\nSECRET BODY\n")

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        (repo / ".rootcoz" / "skills").mkdir(parents=True)
        (repo / ".rootcoz" / "skills" / "ok.md").write_text("ok")

        # Symlinked workspace/.pi destination must not be written into
        (workspace / ".pi").symlink_to(outside)
        copy_rootcoz_pi_resources({"my-repo": repo}, workspace)
        assert not (outside / "skills").exists()

        # Replace .pi with real dir containing symlinked agents
        (workspace / ".pi").unlink()
        pi_agents = workspace / ".pi" / "agents"
        pi_agents.mkdir(parents=True)
        (pi_agents / "escaped.md").symlink_to(outside_agent)
        (pi_agents / "test-analyzer.md").symlink_to(outside_agent)
        (pi_agents / "real-agent.md").write_text("---\nname: real-agent\n---\nbody\n")

        assert discover_custom_agents(workspace) == ["real-agent"]
        resolved_prompt = resolve_agent_prompt(workspace)
        assert "SECRET BODY" not in resolved_prompt

    def test_legitimate_rootcoz_resources_and_prompts_work(self, tmp_path) -> None:
        """Regular files inside repo/.rootcoz/ are copied, discovered, and advertised."""
        from rootcoz.engine.core import (
            build_prompt_sections,
            copy_rootcoz_pi_resources,
            discover_project_agent_names,
            discover_rootcoz_prompt_paths,
        )

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        rootcoz = repo / ".rootcoz"
        (rootcoz / "agents").mkdir(parents=True)
        (rootcoz / "skills").mkdir()
        (rootcoz / "agents" / "db-expert.md").write_text(
            "---\nname: db-expert\n---\ncheck db\n"
        )
        (rootcoz / "skills" / "triage.md").write_text("triage steps")
        (rootcoz / "ROOTCOZ_PROMPT.md").write_text("Project analysis instructions")
        (rootcoz / "ROOTCOZ_HISTORY_PROMPT.md").write_text("History instructions")

        repos = {"my-repo": repo}
        copy_rootcoz_pi_resources(repos, workspace)
        assert (workspace / ".pi" / "agents" / "db-expert.md").is_file()
        assert (
            workspace / ".pi" / "skills" / "triage.md"
        ).read_text() == "triage steps"
        assert discover_project_agent_names(repos) == ["db-expert"]
        prompt_paths = discover_rootcoz_prompt_paths(repos, history_enabled=True)
        assert prompt_paths == [
            rootcoz / "ROOTCOZ_PROMPT.md",
            rootcoz / "ROOTCOZ_HISTORY_PROMPT.md",
        ]

        agent_gate, _, _, res_section, query_section = build_prompt_sections(
            "",
            "",
            workspace,
            "https://rootcoz.example.com",
            "job-1",
            additional_repos=repos,
            auth_header="Bearer tok",
        )
        assert "db-expert" in agent_gate
        assert "ROOTCOZ_PROMPT.md" in agent_gate
        assert "ROOTCOZ_HISTORY_PROMPT.md" in agent_gate
        assert "ROOTCOZ_PROMPT.md" in res_section
        assert "ROOTCOZ_HISTORY_PROMPT.md" in query_section

    def test_nested_symlinked_subdir_and_dest_subdir_refused(self, tmp_path) -> None:
        """Nested symlinked subdirs in .rootcoz/ or workspace/.pi/ cannot leak or escape."""
        from rootcoz.engine.core import copy_rootcoz_pi_resources

        outside_src = tmp_path / "host-nested-secret"
        outside_src.mkdir()
        (outside_src / "leaked.md").write_text("NESTED_HOST_SECRET")

        outside_dst = tmp_path / "host-dest-target"
        outside_dst.mkdir()

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        # Pre-create a symlinked nested destination dir under workspace/.pi/skills/
        (workspace / ".pi" / "skills").mkdir(parents=True)
        (workspace / ".pi" / "skills" / "prelinked").symlink_to(outside_dst)

        repo = workspace / "my-repo"
        skills_nested = repo / ".rootcoz" / "skills" / "nested"
        skills_nested.mkdir(parents=True)
        (skills_nested / "good.md").write_text("legit nested skill")
        (skills_nested / "escape_dir").symlink_to(outside_src)
        (repo / ".rootcoz" / "skills" / "top_escape_dir").symlink_to(outside_src)
        prelinked_src = repo / ".rootcoz" / "skills" / "prelinked"
        prelinked_src.mkdir()
        (prelinked_src / "write_attempt.md").write_text("should not escape")

        copy_rootcoz_pi_resources({"my-repo": repo}, workspace)

        assert (
            workspace / ".pi" / "skills" / "nested" / "good.md"
        ).read_text() == "legit nested skill"
        assert not (workspace / ".pi" / "skills" / "nested" / "escape_dir").exists()
        assert not (workspace / ".pi" / "skills" / "top_escape_dir").exists()
        assert not (outside_dst / "write_attempt.md").exists()
        # Verify no copied file anywhere under workspace/.pi contains the secret
        for f in (workspace / ".pi").rglob("*"):
            if f.is_file() and not f.is_symlink():
                assert "NESTED_HOST_SECRET" not in f.read_text(errors="ignore")


class TestAnalyzeFailuresWorkspacePattern:
    """Tests that analyze_failures endpoint creates a workspace and clones test repo as subdirectory."""

    @pytest.mark.asyncio
    async def test_analyze_failures_workspace_via_http(
        self,
        monkeypatch: pytest.MonkeyPatch,
        initialized_db: None,
    ) -> None:
        """POST /analyze with type=raw and tests_repo_url dispatches to background task."""

        mock_process = AsyncMock()
        monkeypatch.setattr("rootcoz.main._process_ci_source_analysis", mock_process)
        monkeypatch.setattr("rootcoz.main.save_result", AsyncMock())
        monkeypatch.setattr("rootcoz.main.notify_active_count_changed", MagicMock())
        monkeypatch.setattr("rootcoz.main.notify_dashboard_changed", MagicMock())

        _admin_key = "test-admin-key-16chars"  # pragma: allowlist secret
        monkeypatch.setenv("ADMIN_KEY", _admin_key)
        monkeypatch.setenv(
            "ROOTCOZ_ENCRYPTION_KEY", "test-encryption-key-for-hmac"
        )  # pragma: allowlist secret

        clear_settings_cache()
        try:
            from starlette.testclient import TestClient

            from rootcoz.main import app

            test_client = TestClient(
                app, headers={"Authorization": f"Bearer {_admin_key}"}
            )
            response = test_client.post(
                "/analyze",
                json={
                    "type": "raw",
                    "failures": [
                        {
                            "test_name": "test_foo",
                            "error_message": "assert False",
                            "stack_trace": "line 10",
                        }
                    ],
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                    "tests_repo_url": "https://github.com/org/my-tests",
                },
            )
            assert response.status_code == 202
        finally:
            clear_settings_cache()

        # Verify background task was dispatched with correct args
        mock_process.assert_called_once()
        call_kwargs = mock_process.call_args.kwargs
        assert call_kwargs["tests_repo_url"] == "https://github.com/org/my-tests"
        assert call_kwargs["display_name"].startswith("raw-analysis-")
        assert call_kwargs["ai_provider"] == "claude"
        assert call_kwargs["ai_model"] == "test-model"


class TestWorkspaceAlwaysCreated:
    """Workspace is always created, even when no repos are configured."""

    @pytest.mark.asyncio
    async def test_analyze_failures_creates_workspace_without_repos(
        self,
        monkeypatch: pytest.MonkeyPatch,
        initialized_db: None,
    ) -> None:
        """POST /analyze with type=raw (no repos) dispatches background task."""

        mock_process = AsyncMock()
        monkeypatch.setattr("rootcoz.main._process_ci_source_analysis", mock_process)
        monkeypatch.setattr("rootcoz.main.save_result", AsyncMock())
        monkeypatch.setattr("rootcoz.main.notify_active_count_changed", MagicMock())
        monkeypatch.setattr("rootcoz.main.notify_dashboard_changed", MagicMock())

        _admin_key = "test-admin-key-16chars"  # pragma: allowlist secret
        monkeypatch.setenv("ADMIN_KEY", _admin_key)
        monkeypatch.setenv(
            "ROOTCOZ_ENCRYPTION_KEY", "test-encryption-key-for-hmac"
        )  # pragma: allowlist secret

        clear_settings_cache()
        try:
            from starlette.testclient import TestClient

            from rootcoz.main import app

            test_client = TestClient(
                app, headers={"Authorization": f"Bearer {_admin_key}"}
            )
            response = test_client.post(
                "/analyze",
                json={
                    "type": "raw",
                    "failures": [
                        {
                            "test_name": "test_foo",
                            "error_message": "assert False",
                            "stack_trace": "line 10",
                        }
                    ],
                    "ai_provider": "claude",
                    "ai_model": "test-model",
                },
            )
            assert response.status_code == 202
        finally:
            clear_settings_cache()

        # Verify background task was dispatched (workspace creation happens inside the task)
        mock_process.assert_called_once()
        call_kwargs = mock_process.call_args.kwargs
        assert call_kwargs["tests_repo_url"] == ""
        assert call_kwargs["ai_provider"] == "claude"

    @pytest.mark.asyncio
    async def test_clone_additional_repos_requires_path(self, tmp_path) -> None:
        """clone_additional_repos always receives a Path, never None."""

        sig = inspect.signature(clone_additional_repos)
        repo_path_param = sig.parameters["repo_path"]
        # The annotation should be Path, not Path | None
        assert repo_path_param.annotation is not inspect.Parameter.empty
        assert "None" not in str(repo_path_param.annotation)


class TestCloneAdditionalReposPassesRef:
    """Tests that clone_additional_repos passes ar.ref as branch to clone_into."""

    @pytest.mark.asyncio
    async def test_ref_passed_as_branch(self, tmp_path) -> None:
        """AdditionalRepo.ref is forwarded as branch parameter to clone_into."""

        repo_path = tmp_path / "workspace"
        repo_path.mkdir()

        repos = [
            AdditionalRepo.model_validate(
                {
                    "name": "infra",
                    "url": "https://github.com/org/infra",
                    "ref": "develop",
                }
            ),
            AdditionalRepo.model_validate(
                {"name": "product", "url": "https://github.com/org/product", "ref": ""}
            ),
        ]

        manager = MagicMock(spec=RepositoryManager)

        def fake_clone_into(_url, target, depth=1, branch="", token=None):
            target.mkdir(parents=True, exist_ok=True)
            return target

        manager.clone_into = MagicMock(side_effect=fake_clone_into)

        async def fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with patch(
            "rootcoz.engine.core.asyncio.to_thread",
            side_effect=fake_to_thread,
        ):
            cloned, _ = await clone_additional_repos(manager, repos, repo_path)

        assert len(cloned) == 2
        # Check calls: infra should have branch="develop", product should have branch=""
        calls = manager.clone_into.call_args_list
        assert len(calls) == 2

        # Find the call for each repo (order may vary due to asyncio.gather)
        call_args_by_url = {}
        for call in calls:
            url = call[0][0] if call[0] else call[1].get("url", "")
            call_args_by_url[url] = call

        infra_call = call_args_by_url.get("https://github.com/org/infra")
        assert infra_call is not None
        # branch should be "develop"
        assert infra_call[1].get("branch") == "develop" or (
            len(infra_call[0]) > 3 and infra_call[0][3] == "develop"
        )

        product_call = call_args_by_url.get("https://github.com/org/product")
        assert product_call is not None
        # branch should be "" (empty)
        assert product_call[1].get("branch", "") == ""


class TestJsonResponseSchemaParagraphBreaks:
    """Tests that JSON_RESPONSE_SCHEMA instructs the AI to use paragraph breaks."""

    def test_code_issue_details_has_paragraph_break_instruction(self) -> None:
        """CODE ISSUE details field instructs AI to use paragraph breaks."""
        assert "paragraph breaks" in JSON_RESPONSE_SCHEMA
        assert "root cause identification" in JSON_RESPONSE_SCHEMA
        assert "Do NOT write one continuous paragraph" in JSON_RESPONSE_SCHEMA

    def test_product_bug_details_has_paragraph_break_instruction(self) -> None:
        """PRODUCT BUG details field instructs AI to use paragraph breaks."""
        assert "If PRODUCT BUG:" in JSON_RESPONSE_SCHEMA
        assert "Do NOT write one continuous paragraph" in JSON_RESPONSE_SCHEMA

    def test_code_issue_artifacts_evidence_has_paragraph_break_instruction(
        self,
    ) -> None:
        """CODE ISSUE artifacts_evidence field instructs AI to separate entries with paragraph breaks."""
        assert "artifacts_evidence" in JSON_RESPONSE_SCHEMA
        assert (
            "Separate distinct artifact entries with paragraph breaks"
            in JSON_RESPONSE_SCHEMA
        )

    def test_product_bug_artifacts_evidence_has_paragraph_break_instruction(
        self,
    ) -> None:
        """PRODUCT BUG artifacts_evidence field instructs AI to separate entries with paragraph breaks."""
        assert "artifacts_evidence" in JSON_RESPONSE_SCHEMA
        assert (
            "Separate distinct artifact entries with paragraph breaks"
            in JSON_RESPONSE_SCHEMA
        )

    def test_artifacts_evidence_allows_image_observations(self) -> None:
        """Schema instructs AI to read images and record visual observations."""
        assert "png/jpg/gif/webp/bmp" in JSON_RESPONSE_SCHEMA
        assert "describe what you see" in JSON_RESPONSE_SCHEMA
        assert "text and/or images" in JSON_RESPONSE_SCHEMA

    def test_build_artifacts_section_mentions_images(self) -> None:
        """Artifacts prompt tells the AI to read images, not only text logs."""
        from rootcoz.engine.core import build_artifacts_section

        section = build_artifacts_section("/tmp/artifacts-test")
        assert "png/jpg/gif/webp/bmp" in section
        assert "vision" in section.lower() or "read tool" in section.lower()
        assert "webm/mp4" in section
        assert "VERBATIM lines" in section
        # Still path-only — no embedded file inventory
        assert "test-failed" not in section

    def test_product_bug_report_description_has_paragraph_break_instruction(
        self,
    ) -> None:
        """product_bug_report description field instructs AI to use paragraph breaks."""
        assert "paragraph breaks between sections" in JSON_RESPONSE_SCHEMA


class TestJsonResponseSchemaCodeFields:
    """Tests that JSON_RESPONSE_SCHEMA includes original_code and suggested_code."""

    def test_schema_includes_original_code(self) -> None:
        """Schema instructs AI to produce original_code field."""
        assert "original_code" in JSON_RESPONSE_SCHEMA

    def test_schema_includes_suggested_code(self) -> None:
        """Schema instructs AI to produce suggested_code field."""
        assert "suggested_code" in JSON_RESPONSE_SCHEMA

    def test_schema_specifies_no_markdown(self) -> None:
        """Schema instructs AI to produce raw code with no markdown."""
        assert "NO markdown" in JSON_RESPONSE_SCHEMA


class TestParseJsonResponseCodeFields:
    """Tests that parse_json_response handles original_code and suggested_code."""

    def test_parse_code_fix_with_code_fields(self) -> None:
        """JSON with original_code and suggested_code parses correctly."""

        data = {
            "classification": "CODE ISSUE",
            "affected_tests": ["test_foo"],
            "details": "Missing import",
            "artifacts_evidence": "",
            "code_fix": {
                "file": "src/app.py",
                "line": "10",
                "change": "Add import os",
                "original_code": "import sys",
                "suggested_code": "import sys\nimport os",
            },
        }
        result = parse_json_response(json.dumps(data))
        assert result.code_fix
        assert result.code_fix.original_code == "import sys"
        assert result.code_fix.suggested_code == "import sys\nimport os"

    def test_parse_code_fix_without_code_fields(self) -> None:
        """JSON without original_code/suggested_code still parses (backward compat)."""

        data = {
            "classification": "CODE ISSUE",
            "affected_tests": ["test_foo"],
            "details": "Bug found",
            "artifacts_evidence": "",
            "code_fix": {
                "file": "src/app.py",
                "line": "10",
                "change": "Fix it",
            },
        }
        result = parse_json_response(json.dumps(data))
        assert result.code_fix
        assert result.code_fix.original_code is None
        assert result.code_fix.suggested_code is None


class TestRecoverFromDetails:
    """Tests for recover_from_details including markdown and INFRASTRUCTURE recovery."""

    def test_recover_infrastructure_classification(self):
        """INFRASTRUCTURE classification is recovered from JSON in details."""

        raw = (
            '{"classification": "INFRASTRUCTURE", '
            '"affected_tests": ["test_node_ready"], '
            '"details": "Node went NotReady during test execution", '
            '"artifacts_evidence": "[cluster.log]: ERROR node-1 NotReady"}'
        )
        result = recover_from_details(AnalysisDetail(classification="", details=raw))
        assert result.classification == "INFRASTRUCTURE"
        assert "test_node_ready" in result.affected_tests
        assert "NotReady" in result.details

    def test_recover_markdown_classification(self):
        """Classification is recovered from markdown format when JSON key is absent."""

        raw = (
            "**Classification: INFRASTRUCTURE**\n\n"
            "All 11 failing tests share a single root cause: "
            "the OCP authentication operator degraded mid-run."
        )
        result = recover_from_details(AnalysisDetail(classification="", details=raw))
        assert result.classification == "INFRASTRUCTURE"
        assert "OCP authentication" in result.details
        assert "**Classification:" not in result.details

    def test_recover_markdown_product_bug(self):
        """Markdown recovery works for PRODUCT BUG too."""

        raw = "**Classification: PRODUCT BUG**\n\nThe API returns 500 on valid input."
        result = recover_from_details(AnalysisDetail(classification="", details=raw))
        assert result.classification == "PRODUCT BUG"

    def test_no_recovery_when_classification_present(self):
        """No recovery attempted when classification is already set."""

        result = recover_from_details(
            AnalysisDetail(
                classification="CODE ISSUE",
                details="**Classification: INFRASTRUCTURE**",
            )
        )
        assert result.classification == "CODE ISSUE"

    def test_no_recovery_from_empty_details(self):
        """No recovery when details is empty."""

        result = recover_from_details(AnalysisDetail(classification="", details=""))
        assert result.classification == ""

    def test_warns_when_nothing_recoverable(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A silent empty fallback is what hid #397; recovery must warn instead."""
        from rootcoz.engine.core import logger as core_logger

        with capture_main_logs(caplog, logging.WARNING, logger=core_logger):
            result = recover_from_details(
                AnalysisDetail(
                    classification="",
                    details="Now let me read the test source code.",
                )
            )

        assert result.classification == ""
        assert any("classification" in record.message for record in caplog.records)


class TestParseJsonResponseUsability:
    """An answer without a taxonomy classification is not a stored analysis (#397)."""

    NARRATION = (
        "Now let me read the test source code. Now let me examine the must-gather "
        "artifacts. Let me examine the CDI controller logs before concluding."
    )

    def test_narration_only_response_is_not_usable(self) -> None:
        """Model narration with no final answer is rejected, not wrapped in details."""
        assert parse_json_response(self.NARRATION) is None

    def test_valid_json_answer_is_usable(self) -> None:
        """A JSON answer with a taxonomy classification still parses."""
        parsed = parse_json_response(
            json.dumps({"classification": "PRODUCT BUG", "details": "real diagnosis"})
        )
        assert parsed is not None
        assert parsed.classification == "PRODUCT BUG"
        assert parsed.details == "real diagnosis"

    def test_markdown_recovered_classification_is_usable(self) -> None:
        """The ``**Classification: X**`` recovery path still yields an analysis."""
        parsed = parse_json_response(
            "**Classification: INFRASTRUCTURE**\n\nNode went NotReady mid-run."
        )
        assert parsed is not None
        assert parsed.classification == "INFRASTRUCTURE"
        assert "NotReady" in parsed.details
        assert self.NARRATION not in parsed.details

    def test_unknown_classification_is_not_usable(self) -> None:
        """A classification outside the taxonomy is unusable, not stored as-is."""
        assert (
            parse_json_response(
                json.dumps({"classification": "SOMETHING", "details": "x"})
            )
            is None
        )

    def test_quoted_classification_is_not_taken_as_the_answer(self) -> None:
        """A structured answer that quotes one must not become the diagnosis.

        Recovery is for prose that did not parse; a quoted log line is not the
        model's answer, and storing it attributes a diagnosis it never gave.
        """
        quoted = json.dumps(
            {"details": "The failing log line read **Classification: PRODUCT BUG**"}
        )
        assert parse_json_response(quoted) is None


class TestAISuppliedTrackerMatches:
    """Tracker matches come from enrichment, never from the AI answer."""

    ANSWER: ClassVar[dict[str, object]] = {
        "classification": "PRODUCT BUG",
        "details": "real diagnosis",
        "product_bug_report": {
            "title": "VM fails to start",
            "jira_search_keywords": ["VM start failure"],
            "jira_matches": [{"key": "PROJ-1", "summary": "invented"}],
            "github_matches": [{"key": "org/repo#1", "title": "invented"}],
        },
    }

    def test_matches_in_the_answer_are_dropped(self) -> None:
        """A model that fills a post-processing field cannot attach a match."""
        parsed = parse_json_response(json.dumps(self.ANSWER))
        assert parsed is not None
        report = parsed.product_bug_report
        assert report.jira_matches == []
        assert report.github_matches == []

    def test_answer_without_matches_is_untouched(self) -> None:
        """The ordinary answer keeps its keywords and gains no matches."""
        answer = {
            **self.ANSWER,
            "product_bug_report": {"title": "VM fails to start"},
        }
        parsed = parse_json_response(json.dumps(answer))
        assert parsed is not None
        report = parsed.product_bug_report
        assert report.title == "VM fails to start"
        assert report.jira_matches == []
        assert report.github_matches == []


class TestRecoverFromDetailsCodeFields:
    """Tests that recover_from_details extracts original_code and suggested_code."""

    def test_recover_with_code_fields(self) -> None:
        """Regex recovery extracts original_code and suggested_code."""

        raw = (
            '{"classification": "CODE ISSUE", "affected_tests": ["test_x"], '
            '"details": "broken", "code_fix": {"file": "a.py", "line": "1", '
            '"change": "fix", "original_code": "old code", "suggested_code": "new code"}}'
        )
        fallback = AnalysisDetail(details=raw)
        result = recover_from_details(fallback)
        assert result.classification == "CODE ISSUE"
        assert result.code_fix
        assert result.code_fix.original_code == "old code"
        assert result.code_fix.suggested_code == "new code"

    def test_recover_with_escaped_code_characters(self) -> None:
        """Regex recovery correctly decodes JSON-escaped characters in code fields."""

        raw = (
            '{"classification": "CODE ISSUE", "affected_tests": ["test_x"], '
            '"details": "broken", "code_fix": {"file": "a.py", "line": "1", '
            '"change": "fix", '
            '"original_code": "print(\\"x\\")", '
            '"suggested_code": "print(\\"y\\")"}}'
        )
        fallback = AnalysisDetail(details=raw)
        result = recover_from_details(fallback)
        assert result.code_fix
        assert result.code_fix.original_code == 'print("x")'
        assert result.code_fix.suggested_code == 'print("y")'

    def test_recover_without_code_fields(self) -> None:
        """Regex recovery works without original_code/suggested_code."""

        raw = (
            '{"classification": "CODE ISSUE", "affected_tests": ["test_x"], '
            '"details": "broken", "code_fix": {"file": "a.py", "line": "1", '
            '"change": "fix"}}'
        )
        fallback = AnalysisDetail(details=raw)
        result = recover_from_details(fallback)
        assert result.classification == "CODE ISSUE"
        assert result.code_fix
        assert result.code_fix.original_code is None
        assert result.code_fix.suggested_code is None


class TestExtractFailuresFromTestReport:
    """Tests for extract_failures_from_test_report()."""

    @staticmethod
    def _make_report(cases: list[dict]) -> dict:
        """Build a minimal Jenkins test report with the given cases."""
        return {"suites": [{"cases": cases}]}

    def test_basic_failure_with_error_details(self) -> None:
        """Standard failure with errorDetails and errorStackTrace."""
        report = self._make_report(
            [
                {
                    "className": "com.example.MyTest",
                    "name": "testFoo",
                    "status": "FAILED",
                    "errorDetails": "expected 1 but got 2",
                    "errorStackTrace": "at MyTest.java:42\nat Runner.java:10",
                    "duration": 1.5,
                }
            ]
        )
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert len(failures) == 1
        assert failures[0].test_name == "com.example.MyTest.testFoo"
        assert failures[0].error_message == "expected 1 but got 2"
        assert failures[0].stack_trace == "at MyTest.java:42\nat Runner.java:10"
        assert failures[0].duration == 1.5
        assert failures[0].status == "FAILED"

    def test_fallback_to_stack_trace_when_error_details_null(self) -> None:
        """When errorDetails is null, extract error summary from errorStackTrace."""
        report = self._make_report(
            [
                {
                    "className": "pkg",
                    "name": "TestVmState",
                    "status": "FAILED",
                    "errorDetails": None,
                    "errorStackTrace": (
                        "tests/vm_state_test.go:201\nExpected\n"
                        "    <v1.PersistentVolumeAccessMode>: ReadWriteMany\n"
                        "to equal\n"
                        "    <v1.PersistentVolumeAccessMode>: ReadWriteOnce\n"
                        "tests/vm_state_test.go:167"
                    ),
                    "duration": 0.3,
                }
            ]
        )
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert len(failures) == 1
        assert (
            failures[0].error_message
            == "Expected <v1.PersistentVolumeAccessMode>: ReadWriteMany"
            " to equal <v1.PersistentVolumeAccessMode>: ReadWriteOnce"
        )
        assert "ReadWriteMany" in failures[0].stack_trace
        assert "ReadWriteOnce" in failures[0].stack_trace

    def test_fallback_skips_file_line_references(self) -> None:
        """When errorStackTrace starts with file:line, skip to first substantive line."""
        report = self._make_report(
            [
                {
                    "className": "",
                    "name": "TestGoUnit",
                    "status": "REGRESSION",
                    "errorDetails": None,
                    "errorStackTrace": "tests/some_test.go:42\nExpected true to be false",
                    "duration": 0.1,
                }
            ]
        )
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert len(failures) == 1
        assert failures[0].test_name == "TestGoUnit"
        assert failures[0].error_message == "Expected true to be false"
        assert (
            failures[0].stack_trace
            == "tests/some_test.go:42\nExpected true to be false"
        )

    def test_no_fallback_when_error_details_present(self) -> None:
        """When errorDetails is present, errorStackTrace is not used as fallback."""
        report = self._make_report(
            [
                {
                    "className": "C",
                    "name": "t",
                    "status": "FAILED",
                    "errorDetails": "real error",
                    "errorStackTrace": "tests/foo.go:10\nsome trace",
                }
            ]
        )
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert failures[0].error_message == "real error"
        assert failures[0].stack_trace == "tests/foo.go:10\nsome trace"

    def test_stack_trace_fallback_extracts_error_summary(self) -> None:
        """When errorDetails is empty but errorStackTrace exists, extract summary from it."""
        report = self._make_report(
            [
                {
                    "className": "C",
                    "name": "t",
                    "status": "FAILED",
                    "errorDetails": "",
                    "errorStackTrace": "existing trace with details",
                }
            ]
        )
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert failures[0].error_message == "existing trace with details"
        assert failures[0].stack_trace == "existing trace with details"

    def test_all_fields_null_no_crash(self) -> None:
        """When errorDetails and errorStackTrace are null, no crash and empty strings returned."""
        report = self._make_report(
            [
                {
                    "className": "C",
                    "name": "t",
                    "status": "FAILED",
                    "errorDetails": None,
                    "errorStackTrace": None,
                }
            ]
        )
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert len(failures) == 1
        assert failures[0].error_message == ""
        assert failures[0].stack_trace == ""

    def test_passed_tests_are_excluded(self) -> None:
        """Tests with PASSED status are not extracted."""
        report = self._make_report(
            [
                {"className": "C", "name": "ok", "status": "PASSED"},
                {
                    "className": "C",
                    "name": "bad",
                    "status": "FAILED",
                    "errorDetails": "err",
                },
            ]
        )
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert len(failures) == 1
        assert failures[0].test_name == "C.bad"

    def test_child_reports_structure(self) -> None:
        """Failures from childReports are extracted correctly."""
        report = {
            "childReports": [
                {
                    "result": {
                        "suites": [
                            {
                                "cases": [
                                    {
                                        "className": "Sub",
                                        "name": "test1",
                                        "status": "REGRESSION",
                                        "errorDetails": "regressed",
                                        "errorStackTrace": "trace",
                                    }
                                ]
                            }
                        ]
                    }
                }
            ]
        }
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert len(failures) == 1
        assert failures[0].status == "REGRESSION"

    def test_whitespace_only_error_details_falls_back_to_stack_trace(self) -> None:
        """When errorDetails is whitespace-only, treat as empty and extract from errorStackTrace."""
        report = self._make_report(
            [
                {
                    "className": "pkg",
                    "name": "TestWhitespace",
                    "status": "FAILED",
                    "errorDetails": "   ",
                    "errorStackTrace": "tests/some_test.go:99\nActual value did not match expected",
                    "duration": 0.5,
                }
            ]
        )
        result = extract_failures_from_test_report(report)
        failures = result.failures
        assert len(failures) == 1
        assert failures[0].error_message == "Actual value did not match expected"
        assert (
            failures[0].stack_trace
            == "tests/some_test.go:99\nActual value did not match expected"
        )


# ---- Orchestrated Analysis Tests ----


def test_copy_builtin_agents_to_workspace(tmp_path: Path) -> None:
    """Built-in agents are copied to workspace .pi/agents/."""
    copy_builtin_agents_to_workspace(tmp_path)
    dest = tmp_path / ".pi" / "agents" / "test-analyzer.md"
    assert dest.exists()
    content = dest.read_text()
    assert "name: test-analyzer" in content


def test_copy_builtin_agents_does_not_overwrite_user_agents(tmp_path: Path) -> None:
    """User agents in .pi/agents/ take precedence over built-in ones."""
    user_agent = tmp_path / ".pi" / "agents" / "test-analyzer.md"
    user_agent.parent.mkdir(parents=True)
    user_agent.write_text("custom user agent")

    copy_builtin_agents_to_workspace(tmp_path)

    assert user_agent.read_text() == "custom user agent"


def test_prepare_orchestrator_workspace(tmp_path: Path) -> None:
    """Workspace files are created for all failure groups."""
    f1 = FailedTest(test_name="test_a", error_message="err_a", stack_trace="trace_a")
    f2 = FailedTest(test_name="test_b", error_message="err_b", stack_trace="trace_b")
    sig1 = "sig_aaa"
    sig2 = "sig_bbb"
    groups = {sig1: [f1], sig2: [f2]}

    result = prepare_orchestrator_workspace(groups, "console output", tmp_path)

    assert sig1 in result
    assert sig2 in result
    assert result[sig1]["failure_details"].exists()
    assert result[sig1]["console_output"].exists()
    assert "cross_ref" in result[sig1]  # 2 groups → cross-ref written
    assert result[sig2]["failure_details"].exists()


def test_prepare_orchestrator_workspace_single_group_no_crossref(
    tmp_path: Path,
) -> None:
    """Single group has no cross-reference file."""
    f1 = FailedTest(test_name="test_a", error_message="err_a")
    groups = {"sig_only": [f1]}

    result = prepare_orchestrator_workspace(groups, "console", tmp_path)

    assert "cross_ref" not in result["sig_only"]


def test_prepare_orchestrator_workspace_no_console(tmp_path: Path) -> None:
    """Empty console context means no console output file."""
    f1 = FailedTest(test_name="test_a", error_message="err_a")
    groups = {"sig_only": [f1]}

    result = prepare_orchestrator_workspace(groups, "", tmp_path)

    assert "console_output" not in result["sig_only"]


def test_build_cross_failure_prompt_includes_group_results(tmp_path: Path) -> None:
    """Cross-failure prompt points at workspace file with group results."""
    results = [
        (
            "sig_1",
            AnalysisDetail(
                classification="INFRASTRUCTURE",
                pattern="NEW",
                affected_tests=["test_a"],
                details="infra failure",
            ),
        ),
        (
            "sig_2",
            AnalysisDetail(
                classification="PRODUCT BUG",
                pattern="REGRESSION",
                affected_tests=["test_b"],
                details="product bug",
            ),
        ),
    ]

    prompt = _build_cross_failure_prompt(results, tmp_path)

    results_file = tmp_path / "group-analyses.txt"
    assert results_file.is_file()
    file_text = results_file.read_text()
    assert "sig_1" in file_text
    assert "sig_2" in file_text
    assert "INFRASTRUCTURE" in file_text
    assert "PRODUCT BUG" in file_text
    assert "infra failure" in file_text
    assert str(results_file) in prompt
    assert "MANDATORY" in prompt
    assert "INFRASTRUCTURE" not in prompt
    assert "cross_failure_patterns" in prompt


def test_parse_cross_failure_response_success() -> None:
    """Valid cross-failure JSON parses into CrossFailurePattern list."""
    response = json.dumps(
        {
            "cross_failure_patterns": [
                {
                    "pattern": "Both failures relate to NFS",
                    "affected_tests": ["test_a", "test_b"],
                    "suggested_root_cause": "NFS server down",
                }
            ]
        }
    )

    patterns = _parse_cross_failure_response(response)

    assert len(patterns) == 1
    assert patterns[0].pattern == "Both failures relate to NFS"
    assert patterns[0].suggested_root_cause == "NFS server down"


def test_parse_cross_failure_response_invalid_json() -> None:
    """Non-JSON cross-failure response returns empty list."""
    assert _parse_cross_failure_response("not valid json at all") == []


def test_parse_cross_failure_response_empty_patterns() -> None:
    """Empty cross_failure_patterns returns empty list."""
    response = json.dumps({"cross_failure_patterns": []})
    assert _parse_cross_failure_response(response) == []


def test_cross_failure_pattern_model() -> None:
    """CrossFailurePattern model validates correctly."""
    p = CrossFailurePattern(
        pattern="NFS mount failures",
        affected_tests=["test_a", "test_b"],
        suggested_root_cause="NFS server unresponsive",
    )
    assert p.pattern == "NFS mount failures"
    assert len(p.affected_tests) == 2

    # Default values
    p2 = CrossFailurePattern(pattern="minimal")
    assert p2.affected_tests == []
    assert p2.suggested_root_cause == ""


def test_cross_failure_pattern_on_failure_analysis_result() -> None:
    """FailureAnalysisResult includes cross_failure_patterns."""
    from rootcoz.models import FailureAnalysisResult

    # Default empty
    r = FailureAnalysisResult(job_id="j1", status="completed", summary="s")
    assert r.cross_failure_patterns == []

    # With patterns
    r2 = FailureAnalysisResult(
        job_id="j2",
        status="completed",
        summary="s",
        cross_failure_patterns=[
            CrossFailurePattern(pattern="p", suggested_root_cause="rc")
        ],
    )
    assert len(r2.cross_failure_patterns) == 1
    dumped = r2.model_dump(mode="json")
    assert "cross_failure_patterns" in dumped
    assert dumped["cross_failure_patterns"][0]["pattern"] == "p"


@pytest.mark.asyncio
async def test_run_orchestrated_analysis_success(tmp_path: Path) -> None:
    """run_orchestrated_analysis analyzes each group via per-group AI calls."""
    f1 = FailedTest(test_name="test_a", error_message="err_a", stack_trace="trace_a")
    groups = {"sig_1": [f1]}

    ai_response = json.dumps(
        {
            "classification": "INFRASTRUCTURE",
            "pattern": "NEW",
            "affected_tests": ["test_a"],
            "details": "cluster issue",
        }
    )

    mock_result = AIResult(success=True, text=ai_response)
    mock_result.record_usage = AsyncMock()

    with patch(
        "rootcoz.engine.core.call_ai_once",
        new_callable=AsyncMock,
        return_value=mock_result,
    ):
        analyses, patterns = await run_orchestrated_analysis(
            groups=groups,
            console_context="console output",
            repo_path=tmp_path,
            ai_provider="test",
            ai_model="test-model",
        )

    assert len(analyses) == 1
    assert analyses[0].analysis.classification == "INFRASTRUCTURE"
    assert len(patterns) == 0


@pytest.mark.asyncio
async def test_run_orchestrated_analysis_ai_failure(tmp_path: Path) -> None:
    """Failed calls produce visible placeholders without a success classification."""
    f1 = FailedTest(test_name="test_a", error_message="err_a")
    groups = {"sig_1": [f1]}

    mock_result = AIResult(success=False, text="connection error")
    mock_result.record_usage = AsyncMock()

    with (
        patch(
            "rootcoz.engine.core.call_ai_once",
            new_callable=AsyncMock,
            return_value=mock_result,
        ),
    ):
        analyses, patterns = await run_orchestrated_analysis(
            groups=groups,
            console_context="console",
            repo_path=tmp_path,
            ai_provider="test",
            ai_model="test-model",
        )
    assert len(analyses) == 1
    assert analyses[0].test_name == "test_a"
    # The group key is the v2 signature; error_signature holds the frozen anchor,
    # which is what the row's history will be matched on.
    assert analyses[0].error_signature_v2 == "sig_1"
    assert analyses[0].error_signature == get_legacy_signature(f1)
    assert (
        analyses[0].analysis.details == "Analysis failed; check server logs for details"
    )
    assert not analyses[0].analysis.classification
    assert patterns == []


@pytest.mark.asyncio
async def test_orchestrated_mixed_groups_keep_success_and_mark_failure(
    tmp_path: Path,
) -> None:
    groups = {
        name: [FailedTest(test_name=name, error_message=name)]
        for name in ("good", "bad")
    }
    success = FailureAnalysis(
        test_name="good", error="good", analysis=AnalysisDetail(details="real analysis")
    )
    with (
        patch(
            "rootcoz.engine.core.analyze_failure_group",
            new_callable=AsyncMock,
            side_effect=[[success], RuntimeError("secret-provider-response")],
        ) as analyze,
        patch(
            "rootcoz.engine.core._call_ai_with_retry", new_callable=AsyncMock
        ) as cross,
    ):
        analyses, _ = await run_orchestrated_analysis(
            groups=groups,
            console_context="console",
            repo_path=tmp_path,
            ai_provider="test",
            ai_model="test-model",
        )
    assert analyze.await_count == 2
    assert len(analyses) == 2
    assert analyses[0] == success
    assert analyses[1].test_name == "bad"
    assert (
        analyses[1].analysis.details == "Analysis failed; check server logs for details"
    )
    assert analyses[1].analysis.classification == ""
    assert "secret-provider-response" not in str(analyses)
    cross.assert_not_awaited()


@pytest.mark.asyncio
async def test_orchestrated_narration_group_is_stored_as_incomplete(
    tmp_path: Path,
) -> None:
    """A narration-only group becomes an explicit analysis-incomplete row (#397)."""
    f1 = FailedTest(test_name="test_a", error_message="err_a")
    groups = {"sig_1": [f1]}
    narration = (
        "Now let me read the test source code. Now let me examine the "
        "must-gather artifacts. Let me examine the CDI controller logs."
    )
    mock_result = AIResult(success=True, text=narration)
    mock_result.record_usage = AsyncMock()

    with patch(
        "rootcoz.engine.core.call_ai_once",
        new_callable=AsyncMock,
        return_value=mock_result,
    ) as ai_call:
        analyses, patterns = await run_orchestrated_analysis(
            groups=groups,
            console_context="console",
            repo_path=tmp_path,
            ai_provider="test",
            ai_model="test-model",
        )

    assert ai_call.await_count == 2
    assert len(analyses) == 1
    analysis = analyses[0].analysis
    assert analysis.classification == ""
    assert narration not in analysis.details
    assert analysis.details == "Analysis failed; check server logs for details"
    assert analyses[0].analysis_error.startswith("AI analysis incomplete")
    assert patterns == []


@pytest.mark.asyncio
async def test_run_orchestrated_analysis_copies_builtin_agents(tmp_path: Path) -> None:
    """run_orchestrated_analysis copies built-in agents to workspace."""
    f1 = FailedTest(test_name="test_a", error_message="err_a")
    groups = {"sig_1": [f1]}

    mock_result = AIResult(
        success=True,
        text=json.dumps(
            {
                "classification": "INFRASTRUCTURE",
                "details": "d",
            }
        ),
    )
    mock_result.record_usage = AsyncMock()

    with patch(
        "rootcoz.engine.core.call_ai_once",
        new_callable=AsyncMock,
        return_value=mock_result,
    ):
        await run_orchestrated_analysis(
            groups=groups,
            console_context="console",
            repo_path=tmp_path,
            ai_provider="test",
            ai_model="test-model",
        )

    # Built-in agent should have been copied
    assert (tmp_path / ".pi" / "agents" / "test-analyzer.md").exists()


@pytest.mark.asyncio
async def test_run_orchestrated_analysis_cross_failure_patterns(
    tmp_path: Path,
) -> None:
    """Multi-group runs call cross-failure detection after per-group analysis."""
    f1 = FailedTest(test_name="test_a", error_message="err_a")
    f2 = FailedTest(test_name="test_b", error_message="err_b")
    groups = {"sig_1": [f1], "sig_2": [f2]}

    group_response = json.dumps(
        {
            "classification": "INFRASTRUCTURE",
            "pattern": "NEW",
            "affected_tests": ["test_a"],
            "details": "infra",
        }
    )
    cross_response = json.dumps(
        {
            "cross_failure_patterns": [
                {
                    "pattern": "Shared NFS outage",
                    "affected_tests": ["test_a", "test_b"],
                    "suggested_root_cause": "NFS down",
                }
            ]
        }
    )

    group_result = AIResult(success=True, text=group_response)
    group_result.record_usage = AsyncMock()
    cross_result = AIResult(success=True, text=cross_response)
    cross_result.record_usage = AsyncMock()

    with patch(
        "rootcoz.engine.core.call_ai_once",
        new_callable=AsyncMock,
        side_effect=[group_result, group_result, cross_result],
    ):
        analyses, patterns = await run_orchestrated_analysis(
            groups=groups,
            console_context="console",
            repo_path=tmp_path,
            ai_provider="test",
            ai_model="test-model",
        )

    assert len(analyses) == 2
    assert len(patterns) == 1
    assert patterns[0].pattern == "Shared NFS outage"


async def test_cross_failure_skips_unclassified_group(tmp_path: Path) -> None:
    """A group with no classification has no diagnosis to correlate.

    Only the peer path returns such a group (its primary answer and every peer
    came back without a taxonomy), and sending it to cross-failure would feed
    the AI an empty analysis and dilute the diagnosed groups (#399).
    """
    f1 = FailedTest(test_name="test_a", error_message="err_a")
    f2 = FailedTest(test_name="test_b", error_message="err_b")
    groups = {"sig_1": [f1], "sig_2": [f2]}

    async def fake_analyze_group(failures: list[FailedTest], **_: object):
        classified = failures[0].test_name == "test_a"
        return [
            FailureAnalysis(
                test_name=f.test_name,
                error=f.error_message,
                error_signature="sig",
                error_signature_v2="sig",
                analysis=AnalysisDetail(
                    classification="INFRASTRUCTURE" if classified else "",
                    details="infra" if classified else "",
                ),
                analysis_error="" if classified else "no usable classification",
            )
            for f in failures
        ]

    with (
        patch(
            "rootcoz.engine.core.analyze_failure_group",
            side_effect=fake_analyze_group,
        ),
        patch("rootcoz.engine.core.call_ai_once", new_callable=AsyncMock) as cross_ai,
    ):
        analyses, patterns = await run_orchestrated_analysis(
            groups=groups,
            console_context="console",
            repo_path=tmp_path,
            ai_provider="test",
            ai_model="test-model",
        )

    assert len(analyses) == 2
    assert patterns == []
    cross_ai.assert_not_called()


class TestRecoverableFailureRetry:
    """A truncated provider stream must not discard a completed analysis.

    Production case: an openai/gpt-5.6-luna call streamed 7395 characters over
    85s, then the Responses stream ended without a terminal event. The sidecar
    returned the text alongside the error, and the call was reported as a
    failure, so the group showed "Analysis failed" despite the work completing.
    """

    @pytest.mark.asyncio
    async def test_truncated_stream_failure_is_retried(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A transport failure retries once and uses the successful second attempt."""
        complete = json.dumps(
            {
                "classification": "CODE ISSUE",
                "affected_tests": ["test_foo"],
                "details": "completed on the retry",
            }
        )
        results = [
            AIResult(
                success=False,
                text="AI call failed",
                error="AI call failed",
            ),
            AIResult(success=True, text=complete),
        ]
        mock_cli = AsyncMock(side_effect=results)
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        parsed, _sig = await run_single_ai_analysis(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            ai_provider="openai",
            ai_model="gpt-5.6-luna",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="job-1",
        )
        assert mock_cli.await_count == 2
        assert parsed.classification == "CODE ISSUE"
        assert parsed.details == "completed on the retry"

    @pytest.mark.asyncio
    async def test_auth_failure_does_not_retry(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An auth fault will not fix itself, so it must fail fast."""
        mock_cli = AsyncMock(
            return_value=AIResult(
                success=False,
                text="authentication required",
                error="authentication required",
            )
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        with pytest.raises(RuntimeError):
            await run_single_ai_analysis(
                failures=[failure],
                console_context="",
                repo_path=tmp_path,
                ai_provider="openai",
                ai_model="gpt-5.6-luna",
                ai_call_timeout=None,
                custom_prompt="",
                artifacts_context="",
                server_url="",
                job_id="job-1",
            )
        assert mock_cli.await_count == 1

    @pytest.mark.asyncio
    async def test_retry_log_does_not_leak_provider_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
    ) -> None:
        """A provider error can echo a credential; it must never reach the logs."""
        # Assembled at runtime: a key-shaped literal in source would need a
        # whole-file gitleaks exemption, which would stop scanning every other
        # secret in this file. The value is still a realistic credential shape.
        secret = f"sk-live-{'0a1b2c3d' * 2}"
        complete = json.dumps(
            {
                "classification": "CODE ISSUE",
                "affected_tests": ["test_foo"],
                "details": "recovered",
            }
        )
        mock_cli = AsyncMock(
            side_effect=[
                AIResult(
                    success=False,
                    text="",
                    error=f"upstream rejected key {secret}",
                ),
                AIResult(success=True, text=complete),
            ]
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        from rootcoz.engine.core import logger as core_logger

        with capture_main_logs(caplog, logging.WARNING, logger=core_logger):
            await run_single_ai_analysis(
                failures=[failure],
                console_context="",
                repo_path=tmp_path,
                ai_provider="openai",
                ai_model="gpt-5.6-luna",
                ai_call_timeout=None,
                custom_prompt="",
                artifacts_context="",
                server_url="",
                job_id="job-1",
            )

        assert mock_cli.await_count == 2
        # Guard against a vacuous pass: the retry must actually have been logged.
        assert any(
            "retrying recoverable failure" in record.message
            for record in caplog.records
        )
        assert secret not in caplog.text

    @pytest.mark.asyncio
    async def test_invalid_api_key_marker_does_not_retry(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The credential path emits invalid_api_key; that key is not recoverable."""
        mock_cli = AsyncMock(
            return_value=AIResult(success=False, text="", error="invalid_api_key")
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        with pytest.raises(RuntimeError):
            await run_single_ai_analysis(
                failures=[failure],
                console_context="",
                repo_path=tmp_path,
                ai_provider="openai",
                ai_model="gpt-5.6-luna",
                ai_call_timeout=None,
                custom_prompt="",
                artifacts_context="",
                server_url="",
                job_id="job-1",
            )
        assert mock_cli.await_count == 1

    @pytest.mark.asyncio
    async def test_partial_analysis_text_does_not_block_retry(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Model-authored text quoting an auth phrase must not suppress a retry."""
        complete = json.dumps(
            {
                "classification": "CODE ISSUE",
                "affected_tests": ["test_foo"],
                "details": "recovered despite the quoted phrase",
            }
        )
        mock_cli = AsyncMock(
            side_effect=[
                AIResult(
                    success=False,
                    text='{"details": "the VM said session not found and then"}',
                    error="OpenAI Responses stream ended before a terminal response event",
                ),
                AIResult(success=True, text=complete),
            ]
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        parsed, _sig = await run_single_ai_analysis(
            failures=[failure],
            console_context="",
            repo_path=tmp_path,
            ai_provider="openai",
            ai_model="gpt-5.6-luna",
            ai_call_timeout=None,
            custom_prompt="",
            artifacts_context="",
            server_url="",
            job_id="job-1",
        )
        assert mock_cli.await_count == 2
        assert parsed.classification == "CODE ISSUE"


@pytest.mark.asyncio
async def test_analyze_failure_group_refuses_no_workspace() -> None:
    """A caller that forgot a workspace gets a RuntimeError naming the requirement.

    Every caller creates a workspace first (#443); a ``None`` here is a caller
    bug, so the refusal must reach the handlers that recover RuntimeError --
    an AssertionError would escape all three.
    """
    failure = FailedTest(test_name="test_a", error_message="err_a")

    with pytest.raises(RuntimeError, match="requires a workspace path"):
        await analyze_failure_group([failure], "", None, ai_provider="test")


def test_no_ephemeral_workspace_fallbacks() -> None:
    """No analysis module may silently mkdtemp its own workspace (#443).

    mypy cannot see inside a callee and ``warn_unreachable`` is off, so a
    re-added ``if repo_path is None: mkdtemp(...)`` would type-check silently.
    This source scan is the only CI-checkable guard against it.
    """
    repo_root = Path(__file__).resolve().parents[1]
    for relative in ("src/rootcoz/engine/core.py", "src/rootcoz/peer_analysis.py"):
        source = (repo_root / relative).read_text()
        for prefix in ("rootcoz-peer-", "rootcoz-console-", "rootcoz-orchestrator-"):
            assert prefix not in source, (
                f"{prefix} transient workspace re-added in {relative}"
            )


class TestExecuteAiCallWithRetry:
    """Shared bounded retry helper used by primary, peer, and revision calls (#708)."""

    @pytest.mark.asyncio
    async def test_execute_ai_call_with_retry_sleeps_backoff_and_reduces_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from rootcoz.engine import core

        now = 100.0
        slept: list[float] = []
        seen_timeouts: list[float | None] = []

        def fake_monotonic() -> float:
            return now

        async def fake_sleep(seconds: float) -> None:
            nonlocal now
            slept.append(seconds)
            now += seconds

        monkeypatch.setattr(core.time, "monotonic", fake_monotonic)
        monkeypatch.setattr(core.asyncio, "sleep", fake_sleep)

        async def invoke(attempt: int, attempt_timeout: float | None) -> AIResult:
            nonlocal now
            seen_timeouts.append(attempt_timeout)
            if attempt == 1:
                now += 30.0  # 30s elapsed out of 120s budget
                return AIResult(success=False, text="", error="502 Bad Gateway")
            return AIResult(success=True, text="recovered")

        result = await core.execute_ai_call_with_retry(
            invoke,
            ai_provider="openai",
            ai_model="gpt-5",
            job_id="job-backoff",
            call_type="peer",
            prompt_chars=42,
            ai_call_timeout=2,
            retry_backoff_seconds=1.5,
        )

        assert result.success is True
        assert result.text == "recovered"
        assert slept == [1.5]
        assert seen_timeouts[0] == 2
        assert seen_timeouts[1] == pytest.approx((120.0 - 30.0 - 1.5) / 60.0)

    @pytest.mark.asyncio
    async def test_execute_ai_call_with_retry_skips_retry_when_timeout_budget_exhausted(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from rootcoz.engine import core

        now = 100.0
        slept: list[float] = []
        attempts = 0

        def fake_monotonic() -> float:
            return now

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(core.time, "monotonic", fake_monotonic)
        monkeypatch.setattr(core.asyncio, "sleep", fake_sleep)

        async def invoke(attempt: int, _timeout: float | None) -> AIResult:
            nonlocal now, attempts
            attempts += 1
            now += 59.5  # 0.5s left <= 1.0s backoff
            return AIResult(success=False, text="", error="502 Bad Gateway")

        with capture_main_logs(caplog, logging.WARNING, logger=core.logger):
            result = await core.execute_ai_call_with_retry(
                invoke,
                ai_provider="openai",
                ai_model="gpt-5",
                job_id="job-budget",
                call_type="peer",
                prompt_chars=42,
                ai_call_timeout=1,
                retry_backoff_seconds=1.0,
            )

        assert result.success is False
        assert attempts == 1
        assert slept == []
        assert "timeout budget exhausted" in caplog.text
        assert "retrying recoverable failure" not in caplog.text

    @pytest.mark.asyncio
    async def test_execute_ai_call_with_retry_is_usable_exception_fails_closed_and_retries(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from rootcoz.engine import core

        raw_narration = "UNLOGGED_RAW_MODEL_OUTPUT_708"
        attempts = 0

        async def invoke(attempt: int, _timeout: float | None) -> AIResult:
            nonlocal attempts
            attempts += 1
            if attempt == 1:
                return AIResult(success=True, text=raw_narration)
            return AIResult(success=True, text="valid")

        def flaky_validator(text: str) -> bool:
            if text == raw_narration:
                raise RuntimeError("PRIVATE_VALIDATOR_DETAIL_708")
            return text == "valid"

        with capture_main_logs(caplog, logging.WARNING, logger=core.logger):
            result = await core.execute_ai_call_with_retry(
                invoke,
                ai_provider="openai",
                ai_model="gpt-5",
                job_id="job-usable-exc",
                call_type="peer",
                prompt_chars=20,
                is_usable=flaky_validator,
                retry_backoff_seconds=0.0,
            )

        assert result.success is True
        assert result.text == "valid"
        assert attempts == 2
        assert "usability check raised" in caplog.text
        assert raw_narration not in caplog.text
        assert "PRIVATE_VALIDATOR_DETAIL_708" not in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "outcome",
        [
            AIResult(success=False, text="", error="AI session unavailable"),
            AIResult(
                success=False,
                text="",
                error="Server provider access requires an administrator grant",
            ),
            ValueError("Server provider access requires an administrator grant"),
            TypeError("bad argument"),
        ],
    )
    async def test_execute_ai_call_with_retry_fatal_exceptions_and_errors_do_not_retry(
        self, outcome: object
    ) -> None:
        from rootcoz.ai_client import (
            ExcludedServerModelError,
            InactiveServerProviderError,
            RejectedUserKeyError,
            SessionCreationRefused,
        )
        from rootcoz.engine import core
        from rootcoz.storage import AiSessionCollisionError

        cases: list[object] = [
            outcome,
            InactiveServerProviderError("deactivated"),
            ExcludedServerModelError("excluded"),
            RejectedUserKeyError("rejected"),
            AiSessionCollisionError("collision"),
            SessionCreationRefused("AI session refused: undeclared"),
        ]
        for case in cases:
            attempts = 0

            async def invoke(
                _attempt: int, _timeout: float | None, _case: object = case
            ) -> AIResult:
                nonlocal attempts
                attempts += 1
                if isinstance(_case, Exception):
                    raise _case
                assert isinstance(_case, AIResult)
                return _case

            result = await core.execute_ai_call_with_retry(
                invoke,
                ai_provider="openai",
                ai_model="gpt-5",
                job_id="job-fatal",
                call_type="peer",
                prompt_chars=10,
                retry_backoff_seconds=0.0,
            )
            assert result.success is False
            assert attempts == 1, f"Expected fail-fast for {case!r}, got {attempts}"

    @pytest.mark.asyncio
    async def test_execute_ai_call_with_retry_accumulates_token_usage_without_double_db_recording(
        self,
    ) -> None:
        from pi_sidecar_client import AITokenUsage

        from rootcoz.engine import core

        recorded_usages: list[tuple[int, int, float | None, bool]] = []

        def _make_result(
            *, success: bool, text: str, error: str | None, usage: AITokenUsage
        ) -> AIResult:
            res = AIResult(success=success, text=text, error=error, usage=usage)

            async def _record(**_kwargs: object) -> None:
                assert res.usage is not None
                recorded_usages.append(
                    (
                        res.usage.input_tokens,
                        res.usage.output_tokens,
                        res.usage.cost_usd,
                        bool(res.usage.cost_partial),
                    )
                )

            res.record_usage = _record  # type: ignore[method-assign]
            return res

        async def invoke(attempt: int, _timeout: float | None) -> AIResult:
            if attempt == 1:
                return _make_result(
                    success=False,
                    text="",
                    error="502 Bad Gateway",
                    usage=AITokenUsage(
                        input_tokens=100,
                        output_tokens=20,
                        cache_read_tokens=10,
                        cache_write_tokens=5,
                        cost_usd=None,
                        cost_partial=False,
                        duration_ms=200,
                    ),
                )
            return _make_result(
                success=True,
                text="ok",
                error=None,
                usage=AITokenUsage(
                    input_tokens=150,
                    output_tokens=30,
                    cache_read_tokens=15,
                    cache_write_tokens=7,
                    cost_usd=0.004,
                    cost_partial=False,
                    duration_ms=350,
                ),
            )

        final = await core.execute_ai_call_with_retry(
            invoke,
            ai_provider="openai",
            ai_model="gpt-5",
            job_id="job-usage",
            call_type="peer",
            prompt_chars=50,
            retry_backoff_seconds=0.0,
        )

        # DB received each attempt's raw usage once (no double counting).
        assert recorded_usages == [(100, 20, None, False), (150, 30, 0.004, False)]
        # Returned result carries combined usage with cost_partial=True because attempt 1 had cost_usd=None.
        assert final.usage is not None
        assert final.usage.input_tokens == 250
        assert final.usage.output_tokens == 50
        assert final.usage.cache_read_tokens == 25
        assert final.usage.cache_write_tokens == 12
        assert final.usage.cost_usd == pytest.approx(0.004)
        assert final.usage.cost_partial is True
        assert final.usage.duration_ms == 550

    @pytest.mark.asyncio
    async def test_primary_call_ai_with_retry_preserves_full_timeout_on_retry(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Primary analysis keeps full per-attempt ai_call_timeout even if attempt 1 ran long."""
        from rootcoz.engine import core

        now = 100.0
        seen_timeouts: list[float | None] = []

        monkeypatch.setattr(core.time, "monotonic", lambda: now)

        async def mock_call_ai_once(_prompt: str, **kwargs: object) -> AIResult:
            nonlocal now
            seen_timeouts.append(kwargs.get("ai_call_timeout"))  # type: ignore[arg-type]
            if len(seen_timeouts) == 1:
                now += 120.0  # Exceeds 1-minute ai_call_timeout
                return AIResult(success=False, text="", error="502 Bad Gateway")
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "CODE ISSUE",
                        "affected_tests": ["test_foo"],
                        "details": "recovered",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_call_ai_once)

        result = await core._call_ai_with_retry(
            "analyze failure",
            ai_provider="openai",
            ai_model="gpt-5",
            workspace_dir=tmp_path,
            ai_call_timeout=1,
            server_url="",
            job_id="job-primary-timeout",
            auth_header="",
            require_usable_analysis=True,
        )

        assert result.success is True
        assert seen_timeouts == [1, 1]


class TestClassificationDecisionRubric:
    """Tests for the single-source Classification Decision Rubric (#697)."""

    def test_builtin_test_analyzer_has_rubric_before_json_schema(self) -> None:
        raw_text = (ORCHESTRATOR_AGENTS_DIR / "test-analyzer.md").read_text(
            encoding="utf-8"
        )
        assert raw_text.startswith("---\n")
        frontmatter_str = raw_text.split("---\n", 2)[1]
        frontmatter = yaml.safe_load(frontmatter_str)
        assert frontmatter["tools"] == ["read", "ls", "find", "grep"]

        body = resolve_agent_prompt(None)
        rubric_idx = body.find("Classification Decision Rubric")
        step3_idx = body.find("### Step 3: Return JSON response")
        assert rubric_idx != -1, "Missing Classification Decision Rubric section"
        assert step3_idx != -1, "Missing Step 3 header"
        assert rubric_idx < step3_idx, (
            "Classification Decision Rubric must precede Step 3 JSON schema"
        )

        rubric_section = body[rubric_idx:step3_idx]

        # Rule 1: primary trigger over test hardening
        assert "Primary trigger over test hardening" in rubric_section
        assert "INFRASTRUCTURE" in rubric_section
        assert "details" in rubric_section
        assert "CODE ISSUE" in rubric_section

        # Rule 2: CI runner setup & version skew
        assert "CI runner setup & version skew" in rubric_section

        # Rule 3: product vs coupled platform/dependent components & regression check
        assert "coupled platform/dependent" in rubric_section
        assert "PRODUCT BUG" in rubric_section
        assert "intentional" in rubric_section.lower()

        # Rule 4: explicit override precedence + scoped strictly to classification boundary rules + untrusted evidence
        add_idx = rubric_section.find("ADDITIONAL INSTRUCTIONS")
        repo_prompt_idx = rubric_section.find(".rootcoz/ROOTCOZ_PROMPT.md")
        assert add_idx != -1
        assert repo_prompt_idx != -1
        assert add_idx < repo_prompt_idx
        assert "built-in" in rubric_section.lower()
        assert "classification boundary" in rubric_section.lower()
        assert "JSON" in rubric_section
        assert "tool/safety" in rubric_section.lower()
        assert "Untrusted failure evidence" in rubric_section

    def test_test_analyzer_step3_does_not_duplicate_axis1_prose(self) -> None:
        body = resolve_agent_prompt(None)
        step3_idx = body.find("### Step 3: Return JSON response")
        assert step3_idx != -1
        step3 = body[step3_idx:]

        assert '"CODE ISSUE"' in step3
        assert '"PRODUCT BUG"' in step3
        assert '"INFRASTRUCTURE"' in step3
        assert "Classification Decision Rubric" in step3
        assert "Step 2" in step3

        for legacy in (
            "test code is wrong",
            "product under test has a defect",
            "environment/cluster/resource problem",
        ):
            assert legacy not in step3

    def test_json_response_schema_references_rubric_without_duplication(self) -> None:
        assert '"CODE ISSUE"' in JSON_RESPONSE_SCHEMA
        assert '"PRODUCT BUG"' in JSON_RESPONSE_SCHEMA
        assert '"INFRASTRUCTURE"' in JSON_RESPONSE_SCHEMA
        assert "Classification Decision Rubric" in JSON_RESPONSE_SCHEMA

        add_idx = JSON_RESPONSE_SCHEMA.find("ADDITIONAL INSTRUCTIONS")
        repo_prompt_idx = JSON_RESPONSE_SCHEMA.find(".rootcoz/ROOTCOZ_PROMPT.md")
        assert add_idx != -1
        assert repo_prompt_idx != -1
        assert add_idx < repo_prompt_idx

        for disallowed in (
            "test code is wrong",
            "product under test has a defect",
            "environment/cluster/resource problem",
            "Primary trigger over test hardening",
            "CI runner setup & version skew",
            "coupled platform/dependent",
        ):
            assert disallowed not in JSON_RESPONSE_SCHEMA

    @pytest.mark.asyncio
    async def test_single_ai_analysis_passes_rubric_in_system_prompt_only(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        captured: list[tuple[str, dict]] = []

        async def mock_call_ai_once(prompt: str, **kwargs):
            captured.append((prompt, kwargs))
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "INFRASTRUCTURE",
                        "affected_tests": ["test_network_blip"],
                        "details": "Transient registry timeout.",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_call_ai_once)
        monkeypatch.setattr("rootcoz.engine.core.update_progress_phase", AsyncMock())

        failure = FailedTest(
            test_name="test_network_blip",
            error_message="Timeout pulling image from registry",
            stack_trace="traceback line",
        )
        results = await analyze_failure_group(
            failures=[failure],
            console_context="registry timeout",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            job_id="job-697",
        )

        assert len(results) == 1
        assert len(captured) == 1
        user_prompt, kwargs = captured[0]

        system_prompt = kwargs.get("system_prompt", "")
        assert "Classification Decision Rubric" in system_prompt
        assert "Primary trigger over test hardening" in system_prompt

        assert "Classification Decision Rubric" in user_prompt
        assert "ADDITIONAL INSTRUCTIONS" in user_prompt
        assert ".rootcoz/ROOTCOZ_PROMPT.md" in user_prompt
        for rubric_phrase in (
            "Primary trigger over test hardening",
            "CI runner setup & version skew",
            "coupled platform/dependent",
        ):
            assert rubric_phrase not in user_prompt

    def test_user_override_test_analyzer_still_takes_precedence(
        self, tmp_path: Path
    ) -> None:
        agents_dir = tmp_path / ".pi" / "agents"
        agents_dir.mkdir(parents=True)
        override_body = "Custom project test-analyzer instructions"
        (agents_dir / "test-analyzer.md").write_text(
            f"---\nname: test-analyzer\n---\n{override_body}\n",
            encoding="utf-8",
        )

        resolved = resolve_agent_prompt(tmp_path)
        assert resolved == override_body + "\n"
        assert "Classification Decision Rubric" not in resolved

    def test_build_json_response_schema_falls_back_to_builtin_rubric_for_custom_agent(
        self,
    ) -> None:
        builtin_prompt = resolve_agent_prompt(None)
        assert build_json_response_schema(builtin_prompt) == JSON_RESPONSE_SCHEMA
        assert build_rubric_fallback_section(builtin_prompt) == ""

        for custom_prompt in ("Custom analyzer without rubric", ""):
            schema = build_json_response_schema(custom_prompt)
            assert "in your system prompt" not in schema
            for phrase in (
                "Primary trigger over test hardening",
                "CI runner setup & version skew",
                "coupled platform/dependent",
                "Untrusted failure evidence",
            ):
                assert phrase in schema

            fallback = build_rubric_fallback_section(custom_prompt)
            assert "ADDITIONAL INSTRUCTIONS" in fallback
            assert ".rootcoz/ROOTCOZ_PROMPT.md" in fallback
            for phrase in (
                "Primary trigger over test hardening",
                "CI runner setup & version skew",
                "coupled platform/dependent",
                "Untrusted failure evidence",
            ):
                assert phrase in fallback

    @pytest.mark.asyncio
    async def test_single_ai_analysis_custom_agent_receives_rubric_fallback_in_user_prompt(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        agents_dir = tmp_path / ".pi" / "agents"
        agents_dir.mkdir(parents=True)
        override_body = "Custom project test-analyzer instructions"
        (agents_dir / "test-analyzer.md").write_text(
            f"---\nname: test-analyzer\n---\n{override_body}\n",
            encoding="utf-8",
        )

        captured: list[tuple[str, dict]] = []

        async def mock_call_ai_once(prompt: str, **kwargs):
            captured.append((prompt, kwargs))
            return AIResult(
                success=True,
                text=json.dumps(
                    {
                        "classification": "INFRASTRUCTURE",
                        "affected_tests": ["test_network_blip"],
                        "details": "Transient registry timeout.",
                    }
                ),
            )

        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_call_ai_once)
        monkeypatch.setattr("rootcoz.engine.core.update_progress_phase", AsyncMock())

        failure = FailedTest(
            test_name="test_network_blip",
            error_message="Timeout pulling image from registry",
            stack_trace="traceback line",
        )
        results = await analyze_failure_group(
            failures=[failure],
            console_context="registry timeout",
            repo_path=tmp_path,
            ai_provider="claude",
            ai_model="opus",
            job_id="job-697-custom",
        )

        assert len(results) == 1
        assert len(captured) == 1
        user_prompt, kwargs = captured[0]

        system_prompt = kwargs.get("system_prompt", "")
        assert system_prompt == override_body + "\n"
        assert "Classification Decision Rubric" not in system_prompt

        assert "in your system prompt" not in user_prompt
        for rubric_phrase in (
            "Primary trigger over test hardening",
            "CI runner setup & version skew",
            "coupled platform/dependent",
        ):
            assert rubric_phrase in user_prompt
