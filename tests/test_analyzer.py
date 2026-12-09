"""Tests for analyzer module."""

import asyncio
import hashlib
import json
import logging
import threading
from pathlib import Path
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import jenkins
import pytest
import requests
from pi_sidecar_client import AIResult

from rootcoz.config import (
    Settings,
    clear_settings_cache,
    remove_from_db_settings_cache,
    update_db_settings_cache,
)
from rootcoz.engine.core import (
    AnalysisIncompleteError,
    _build_cross_failure_prompt,
    _parse_cross_failure_response,
    analyze_failure_group,
    build_resources_section,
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
    """Build a ``Settings`` instance pre-filled with dummy Jenkins credentials."""
    data = Settings().model_dump(mode="python")
    data["jenkins_url"] = "https://jenkins.example.com"
    data["jenkins_user"] = "user"
    data["jenkins_password"] = _FAKE_JENKINS_PASSWORD
    data.update(overrides)
    return Settings.model_validate(data)


def _make_mock_jenkins_client(
    *,
    console: str = "Build failed with error",
    test_report: dict | None = None,
    url: str | None = None,
) -> MagicMock:
    """Build a mock JenkinsClient for analyze_child_job tests."""
    mock_client = MagicMock()
    build_info: dict[str, object] = {"result": "FAILURE", "building": False}
    if url is not None:
        build_info["url"] = url
    mock_client.get_build_info_safe.return_value = build_info
    mock_client.get_build_console.return_value = console
    mock_client.get_test_report.return_value = test_report
    mock_client.get_running_builds = MagicMock(return_value=[])
    return mock_client


def _report_case(
    name: str,
    status: str = "FAILED",
    *,
    cls: str = "pkg",
    error: str | None = "boom",
    trace: str | None = "trace",
    duration: float | None = None,
) -> dict[str, object]:
    """Build a Jenkins JUnit test-case dict for report extraction/child tests."""
    case: dict[str, object] = {
        "className": cls,
        "name": name,
        "status": status,
        "errorDetails": error,
        "errorStackTrace": trace,
    }
    if duration is not None:
        case["duration"] = duration
    return case


def _patch_jenkins_client(
    monkeypatch: pytest.MonkeyPatch,
    mock_client: MagicMock,
) -> None:
    """Monkeypatch ``JenkinsClient`` construction and ``asyncio.to_thread``."""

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


async def _call_single_ai(
    tmp_path: Path,
    *,
    failures: list[FailedTest] | None = None,
    console_context: str = "",
    ai_provider: str = "claude",
    ai_model: str = "opus",
    job_id: str = "job-1",
    all_groups: dict[str, list[FailedTest]] | None = None,
) -> tuple[AnalysisDetail, str]:
    """Run ``run_single_ai_analysis`` with minimal test defaults."""
    return await run_single_ai_analysis(
        failures=failures
        or [FailedTest(test_name="test_foo", error_message="err", stack_trace="st")],
        console_context=console_context,
        repo_path=tmp_path,
        ai_provider=ai_provider,
        ai_model=ai_model,
        ai_call_timeout=None,
        custom_prompt="",
        artifacts_context="",
        server_url="",
        job_id=job_id,
        all_groups=all_groups,
    )


class TestHandleJenkinsException:
    """Tests for the handle_jenkins_exception function."""

    @pytest.mark.parametrize(
        ("exc", "build_number", "expected_status", "expected_substrings"),
        [
            (
                jenkins.NotFoundException("Job not found"),
                123,
                404,
                ("my-job", "123"),
            ),
            (jenkins.JenkinsException("Job does not exist"), 456, 404, ()),
            (
                jenkins.JenkinsException("Error 404: Resource not available"),
                789,
                404,
                (),
            ),
            (
                jenkins.JenkinsException("401 Unauthorized"),
                123,
                502,
                ("authentication failed",),
            ),
            (
                jenkins.JenkinsException("403 Forbidden"),
                123,
                502,
                ("access denied", "my-job"),
            ),
            (
                jenkins.JenkinsException("Connection timeout"),
                123,
                502,
                ("jenkins error",),
            ),
            (
                ValueError("Some other error"),
                123,
                502,
                ("failed to connect to jenkins",),
            ),
        ],
    )
    def test_jenkins_exception_status_and_message(
        self,
        exc: Exception,
        build_number: int,
        expected_status: int,
        expected_substrings: tuple[str, ...],
    ) -> None:
        """Jenkins and generic exceptions map to the expected HTTP status and detail."""
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", build_number)
        assert exc_info.value.status_code == expected_status
        lowered = str(exc_info.value).lower()
        for sub in expected_substrings:
            assert sub in lowered

    @pytest.mark.parametrize(
        ("exc", "raw_detail"),
        [
            (
                requests.exceptions.Timeout("Connection timed out"),
                "Connection timed out",
            ),
            (
                requests.exceptions.ConnectionError("Connection refused"),
                "Connection refused",
            ),
        ],
    )
    def test_connectivity_errors_return_504_without_leaking_raw_message(
        self, exc: Exception, raw_detail: str
    ) -> None:
        """Timeout and connection errors return 504 with generic message only."""
        with pytest.raises(JenkinsError) as exc_info:
            handle_jenkins_exception(exc, "my-job", 123)
        assert exc_info.value.status_code == 504
        assert (
            str(exc_info.value)
            == "Jenkins is unreachable or timed out. Check server connectivity."
        )
        assert raw_detail not in str(exc_info.value)


class TestRunSingleAiAnalysis:
    """Tests for the run_single_ai_analysis shared helper."""

    @pytest.mark.asyncio
    async def test_returns_parsed_analysis_and_signature(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Usable first response parses without retrying and writes console file."""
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
        parsed, sig = await _call_single_ai(
            tmp_path, failures=[failure], console_context="console lines", job_id=""
        )
        mock_cli.assert_awaited_once()
        assert parsed.classification == "CODE ISSUE"
        assert parsed.details == "broken assertion"
        assert isinstance(sig, str) and len(sig) == 64  # SHA-256 hex
        # The surviving console writer puts its file in the workspace (#443)
        assert (tmp_path / f"console-output-{sig}.txt").read_text() == "console lines"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first_text", "expected_details"),
        [
            ("", "recovered after retry"),
            ("Now let me read the test source code.", "node went NotReady"),
        ],
        ids=["empty", "narration"],
    )
    async def test_unusable_first_response_retries_once_then_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        first_text: str,
        expected_details: str,
    ) -> None:
        """Empty or narration-only first response triggers one retry and uses the second."""
        good = json.dumps(
            {
                "classification": "INFRASTRUCTURE",
                "affected_tests": ["test_foo"],
                "details": expected_details,
            }
        )
        mock_cli = AsyncMock(
            side_effect=[
                AIResult(success=True, text=first_text),
                AIResult(success=True, text=good),
            ]
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        parsed, _sig = await _call_single_ai(
            tmp_path, ai_provider="cursor", ai_model="cursor:grok"
        )
        assert mock_cli.await_count == 2
        assert parsed.classification == "INFRASTRUCTURE"
        assert parsed.details == expected_details

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ai_result", "exc_type", "match"),
        [
            (
                AIResult(success=False, text="CLI timeout"),
                RuntimeError,
                "AI call failed",
            ),
            (
                AIResult(success=True, text=""),
                RuntimeError,
                "AI returned empty response",
            ),
            (
                AIResult(
                    success=True,
                    text=(
                        "Now let me read the test source code. Now let me examine the "
                        "must-gather artifacts. Let me examine the CDI controller logs."
                    ),
                ),
                AnalysisIncompleteError,
                "no usable classification",
            ),
        ],
        ids=["failed_call", "empty_twice", "narration_twice"],
    )
    async def test_repeated_failure_or_unusable_response_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        ai_result: AIResult,
        exc_type: type[Exception],
        match: str,
    ) -> None:
        """Recoverable failure, empty, or narration-only response retries once then raises."""
        mock_cli = AsyncMock(return_value=ai_result)
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        with pytest.raises(exc_type, match=match):
            await _call_single_ai(
                tmp_path, ai_provider="cursor", ai_model="cursor:grok"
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

    def test_writes_error_stack_tests_and_signature_filename(
        self, tmp_path: Path
    ) -> None:
        f1 = FailedTest(
            test_name="test_a",
            error_message="boom",
            stack_trace="line1\nline2",
        )
        f2 = FailedTest(test_name="test_b", error_message="boom", stack_trace="line1")
        filepath = write_failure_details_file([f1, f2], "abcdef12deadbeef", tmp_path)
        assert filepath.exists()
        assert filepath.name == "failure-details-abcdef12deadbeef.txt"
        content = filepath.read_text()
        for expected in (
            "abcdef12deadbeef",
            "test_a",
            "test_b",
            "boom",
            "line1",
            "line2",
        ):
            assert expected in content


class TestWriteOtherGroupsFile:
    """Tests for write_other_groups_file cross-reference file writer."""

    @pytest.mark.parametrize("case", ["single_group", "write_error"])
    def test_returns_none_when_single_group_or_write_error(
        self, tmp_path: Path, case: str
    ) -> None:
        """Returns None when only one group exists or the target dir is unwritable."""
        f1 = FailedTest(test_name="test_a", error_message="err1")
        if case == "single_group":
            assert write_other_groups_file({"sig1": [f1]}, "sig1", tmp_path) is None
        else:
            f2 = FailedTest(test_name="test_b", error_message="err2")
            bad_dir = tmp_path / "nonexistent" / "deep"
            assert (
                write_other_groups_file({"sig1": [f1], "sig2": [f2]}, "sig1", bad_dir)
                is None
            )

    def test_writes_other_groups_content_position_uncapped_and_isolation(
        self, tmp_path: Path
    ) -> None:
        """Writes all other groups without truncation, excludes current, includes isolation rules."""
        long_msg = "x" * 200
        groups: dict[str, list[FailedTest]] = {
            "sig1_long": [FailedTest(test_name="test_first", error_message="err1")],
            "sig2_current": [
                FailedTest(test_name="test_current", error_message="err2")
            ],
            "sig3_many": [
                FailedTest(test_name=f"test_many_{i}", error_message=long_msg)
                for i in range(8)
            ],
        }
        for i in range(13):
            groups[f"extra_{i}"] = [
                FailedTest(test_name=f"test_extra_{i}", error_message=f"err_{i}")
            ]

        filepath = write_other_groups_file(groups, "sig2_current", tmp_path)
        assert filepath is not None
        assert filepath.exists()
        assert filepath.name == "other-failure-groups-sig2_cur.txt"
        content = filepath.read_text()
        assert "OTHER FAILURE GROUPS" in content
        assert "You are analyzing group 2 of 16." in content
        assert "Group 16/" in content
        assert "test_current" not in content
        assert "test_first" in content
        assert long_msg in content
        assert "Do NOT reference" in content
        assert "Focus ONLY" in content
        for i in range(8):
            assert f"test_many_{i}" in content
        for i in range(13):
            assert f"test_extra_{i}" in content


class TestRunSingleAiAnalysisGroupContext:
    """Tests for cross-reference and timeline context in AI prompt."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("multi_group", [True, False])
    async def test_group_context_and_timeline_in_prompt(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, multi_group: bool
    ) -> None:
        """Timeline rule is always present; other-groups file only when multiple groups exist."""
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

        f1 = FailedTest(test_name="test_a", error_message="err", stack_trace="trace")
        groups = (
            {
                "sig1": [f1],
                "sig2": [
                    FailedTest(
                        test_name="test_b",
                        error_message="other err",
                        stack_trace="trace2",
                    )
                ],
            }
            if multi_group
            else None
        )
        await _call_single_ai(tmp_path, failures=[f1], job_id="", all_groups=groups)

        prompt = captured_prompt["text"]
        assert "TIMELINE RULE" in prompt
        assert "chronological order" in prompt
        groups_files = list(tmp_path.glob("other-failure-groups-*.txt"))
        if multi_group:
            assert "MANDATORY" in prompt
            assert "other-failure-groups-" in prompt
            assert len(groups_files) == 1
            assert "test_b" in groups_files[0].read_text()
        else:
            assert "other-failure-groups" not in prompt
            assert groups_files == []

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


class TestAnalyzeFailureGroupPeerDelegation:
    """Tests for peer analysis delegation in analyze_failure_group."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("peers", "extra_kwargs", "expected_kwargs"),
        [
            (
                [
                    AiConfigEntry(ai_provider="cursor", ai_model="gpt"),
                    AiConfigEntry(ai_provider="gemini", ai_model="pro"),
                ],
                {},
                {"max_rounds": 3, "group_label": ""},
            ),
            (
                [{"ai_provider": "cursor", "ai_model": "gpt"}],
                {
                    "peer_analysis_max_rounds": 5,
                    "group_label": "2/5",
                    "max_concurrent_ai_calls": 7,
                },
                {
                    "max_rounds": 5,
                    "group_label": "2/5",
                    "max_concurrent_ai_calls": 7,
                },
            ),
        ],
        ids=["defaults", "dict_peers_and_overrides"],
    )
    async def test_delegates_to_peer_analysis_with_forwarded_options(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        peers: list,
        extra_kwargs: dict,
        expected_kwargs: dict,
    ) -> None:
        """Peer configs (models or dicts) and options forward to analyze_failure_group_with_peers."""
        expected_result = [
            FailureAnalysis(
                test_name="test_foo",
                error="err",
                analysis=AnalysisDetail(details="d", classification="CODE ISSUE"),
                error_signature="sig",
            )
        ]
        mock_peer = AsyncMock(return_value=expected_result)
        monkeypatch.setattr(
            "rootcoz.peer_analysis.analyze_failure_group_with_peers", mock_peer
        )

        failure = FailedTest(
            test_name="test_foo", error_message="err", stack_trace="st"
        )
        result = await analyze_failure_group(
            [failure],
            "",
            tmp_path,
            ai_provider="claude",
            ai_model="opus",
            peer_ai_configs=peers,
            **extra_kwargs,
        )
        assert mock_peer.called
        assert result == expected_result
        call_kwargs = mock_peer.call_args.kwargs
        assert call_kwargs["main_ai_provider"] == "claude"
        assert call_kwargs["main_ai_model"] == "opus"
        assert all(isinstance(c, AiConfigEntry) for c in call_kwargs["peer_ai_configs"])
        assert len(call_kwargs["peer_ai_configs"]) == len(peers)
        for key, value in expected_kwargs.items():
            assert call_kwargs[key] == value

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
        assert mock_cli.called
        assert len(result) == 1


class TestConsoleOnlyPeerAnalysis:
    """Tests that console-only and leaf child job paths wire peers, counts, and ingest_only."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "peers",
        [[AiConfigEntry(ai_provider="gemini", ai_model="pro")], None],
        ids=["with_peers", "no_peers"],
    )
    async def test_child_job_console_only_forwards_peer_configs(
        self, monkeypatch: pytest.MonkeyPatch, peers: list[AiConfigEntry] | None
    ) -> None:
        """analyze_child_job console-only path forwards peer_ai_configs to analyze_failure_group."""
        _patch_jenkins_client(monkeypatch, _make_mock_jenkins_client())
        mock_afg = AsyncMock(
            return_value=[
                FailureAnalysis(
                    test_name="child-job#1",
                    error="Console-only analysis",
                    analysis=AnalysisDetail(classification="CODE ISSUE", details="d"),
                )
            ]
        )
        monkeypatch.setattr("rootcoz.engine.core.analyze_failure_group", mock_afg)

        await analyze_child_job(
            job_name="child-job",
            build_number=1,
            settings=_make_jenkins_settings(),
            peer_ai_configs=peers,
        )

        mock_afg.assert_called_once()
        assert mock_afg.call_args.kwargs["peer_ai_configs"] == peers

    @pytest.mark.asyncio
    async def test_child_job_populates_counts_and_test_scopes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Leaf child returns passed/skipped/failed counts + persist scopes."""
        cases = [
            _report_case("test_pass", "PASSED", error=None, trace=None, duration=0.1),
            _report_case("test_skip", "SKIPPED", error=None, trace=None, duration=0.0),
            _report_case("test_fail", "FAILED", duration=0.5),
        ]
        mock_client = _make_mock_jenkins_client(
            console="fail log",
            url="https://jenkins.example.com/job/leaf/9/",
            test_report={"suites": [{"cases": cases}]},
        )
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
        assert {e["status"] for e in entries} == {"passed", "skipped", "failed"}
        # Counts must serialize into result_json (no ephemeral entry lists)
        dumped = bundle.analysis.model_dump(mode="json")
        assert (
            dumped["passed_count"],
            dumped["skipped_count"],
            dumped["failed_count"],
        ) == (1, 1, 1)
        assert "test_entry_scopes" not in dumped

    @pytest.mark.anyio
    async def test_child_job_ingest_only_skips_ai(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ingest_only stores test failures without calling the AI group analyzer."""
        mock_client = _make_mock_jenkins_client(
            console="fail log",
            url="https://jenkins.example.com/job/leaf/9/",
            test_report={
                "suites": [{"cases": [_report_case("test_fail", duration=0.5)]}]
            },
        )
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

    @pytest.mark.parametrize(
        ("request_repos", "settings_repos", "expected_names"),
        [
            (
                [
                    AdditionalRepo.model_validate(
                        {"name": "infra", "url": "https://github.com/org/infra"}
                    )
                ],
                "other:https://github.com/org/other",
                ["infra"],
            ),
            (None, "infra:https://github.com/org/infra", ["infra"]),
            (None, "", []),
            ([], "infra:https://github.com/org/infra", []),
        ],
        ids=[
            "request_overrides_settings",
            "fallback_to_settings",
            "both_empty",
            "explicit_empty_overrides_settings",
        ],
    )
    def test_resolve_additional_repos_precedence(
        self,
        request_repos: list[AdditionalRepo] | None,
        settings_repos: str,
        expected_names: list[str],
    ) -> None:
        """Request additional_repos (including explicit []) takes priority over settings."""
        request = AnalyzeRequest(
            job_name="test", build_number=1, additional_repos=request_repos
        )
        settings = MagicMock()
        settings.additional_repos = settings_repos
        result = resolve_additional_repos(request, settings)
        assert [repo.name for repo in result] == expected_names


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


class TestBuildResourcesSectionAdditionalRepos:
    """Tests for build_resources_section with additional_repos."""

    @pytest.mark.parametrize(
        ("repo_spec", "expected_present", "expected_absent"),
        [
            (
                {"infra": True, "product": True},
                ("infra", "product", "Repository"),
                (),
            ),
            ({"data": False}, ("data", "Directory"), ()),
            (None, (), ("Repository", "Directory")),
            ({}, (), ("Repository",)),
        ],
        ids=["git_repos", "non_git_dir", "none", "empty"],
    )
    def test_additional_repos_listing(
        self,
        tmp_path: Path,
        repo_spec: dict[str, bool] | None,
        expected_present: tuple[str, ...],
        expected_absent: tuple[str, ...],
    ) -> None:
        """Additional git/non-git repos are advertised; None/empty produce no entries."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        additional: dict[str, Path] | None = None
        if repo_spec is not None:
            additional = {}
            for name, is_git in repo_spec.items():
                path = tmp_path / name
                path.mkdir()
                if is_git:
                    (path / ".git").mkdir()
                additional[name] = path

        result = build_resources_section(workspace, additional_repos=additional)
        for token in expected_present:
            assert token in result
        for token in expected_absent:
            assert token not in result

    @pytest.mark.parametrize("history_enabled", [True, False])
    def test_rootcoz_and_history_prompts_in_repo(
        self, tmp_path: Path, history_enabled: bool
    ) -> None:
        """ROOTCOZ_PROMPT.md is always advertised without embedding; history prompt obeys flag."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        repo_path = tmp_path / "my-repo"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        rootcoz_dir = repo_path / ".rootcoz"
        rootcoz_dir.mkdir()
        (rootcoz_dir / "ROOTCOZ_PROMPT.md").write_text("custom instructions")
        (rootcoz_dir / "ROOTCOZ_HISTORY_PROMPT.md").write_text("history instructions")

        result = build_resources_section(
            workspace,
            additional_repos={"my-repo": repo_path},
            history_enabled=history_enabled,
        )
        for expected in (
            "ROOTCOZ_PROMPT.md",
            "Project-specific analysis instructions",
            "body not embedded",
            "issue #74",
            "sha256=",
            "bytes=",
        ):
            assert expected in result
        if history_enabled:
            assert "history analysis instructions" in result
        else:
            assert "history analysis instructions" not in result


class TestCopyRootcozPiResources:
    """Tests for copy_rootcoz_pi_resources — copying .rootcoz/ subdirs to workspace .pi/."""

    @pytest.mark.parametrize(
        "subdirs",
        [("agents", "skills", "extensions"), ("skills",), ()],
        ids=["all_subdirs", "partial_subdirs", "no_rootcoz_dir"],
    )
    def test_copies_present_subdirs_and_noop_without_rootcoz(
        self, tmp_path: Path, subdirs: tuple[str, ...]
    ) -> None:
        """Copies whichever .rootcoz/{agents,skills,extensions} subdirs exist, or no-ops."""
        from rootcoz.engine.core import copy_rootcoz_pi_resources

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        repo = workspace / "my-repo"
        repo.mkdir()
        if subdirs:
            rootcoz = repo / ".rootcoz"
            rootcoz.mkdir()
            for subdir in subdirs:
                d = rootcoz / subdir
                d.mkdir()
                (d / f"{subdir}-file.md").write_text(f"{subdir} content")

        copy_rootcoz_pi_resources({"my-repo": repo}, workspace)

        pi_dir = workspace / ".pi"
        if not subdirs:
            assert not pi_dir.exists()
            return
        assert pi_dir.is_dir()
        for subdir in ("agents", "skills", "extensions"):
            if subdir in subdirs:
                assert (
                    pi_dir / subdir / f"{subdir}-file.md"
                ).read_text() == f"{subdir} content"
            else:
                assert not (pi_dir / subdir).exists()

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
    """Tests that POST /analyze (type=raw) dispatches background analysis with or without repos."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tests_repo_url", "expected_url"),
        [
            ("https://github.com/org/my-tests", "https://github.com/org/my-tests"),
            (None, ""),
        ],
        ids=["with_tests_repo", "without_repos"],
    )
    async def test_analyze_failures_workspace_via_http(
        self,
        monkeypatch: pytest.MonkeyPatch,
        initialized_db: None,
        tests_repo_url: str | None,
        expected_url: str,
    ) -> None:
        """POST /analyze with type=raw dispatches to background task."""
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

        payload: dict[str, object] = {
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
        }
        if tests_repo_url is not None:
            payload["tests_repo_url"] = tests_repo_url

        clear_settings_cache()
        try:
            from starlette.testclient import TestClient

            from rootcoz.main import app

            test_client = TestClient(
                app, headers={"Authorization": f"Bearer {_admin_key}"}
            )
            response = test_client.post("/analyze", json=payload)
            assert response.status_code == 202
        finally:
            clear_settings_cache()

        mock_process.assert_called_once()
        call_kwargs = mock_process.call_args.kwargs
        assert call_kwargs["tests_repo_url"] == expected_url
        assert call_kwargs["display_name"].startswith("raw-analysis-")
        assert call_kwargs["ai_provider"] == "claude"
        assert call_kwargs["ai_model"] == "test-model"


class TestParseJsonResponse:
    """Tests for parse_json_response code fields and taxonomy usability (#397)."""

    NARRATION = (
        "Now let me read the test source code. Now let me examine the must-gather "
        "artifacts. Let me examine the CDI controller logs before concluding."
    )

    @pytest.mark.parametrize(
        ("extra_fields", "expected_orig", "expected_sugg"),
        [
            (
                {
                    "original_code": "import sys",
                    "suggested_code": "import sys\nimport os",
                },
                "import sys",
                "import sys\nimport os",
            ),
            ({}, None, None),
        ],
        ids=["with_code_fields", "without_code_fields"],
    )
    def test_parse_code_fix_code_fields(
        self,
        extra_fields: dict[str, str],
        expected_orig: str | None,
        expected_sugg: str | None,
    ) -> None:
        """original_code and suggested_code parse when present and default to None."""
        data = {
            "classification": "CODE ISSUE",
            "affected_tests": ["test_foo"],
            "details": "Missing import",
            "artifacts_evidence": "",
            "code_fix": {
                "file": "src/app.py",
                "line": "10",
                "change": "Fix it",
                **extra_fields,
            },
        }
        result = parse_json_response(json.dumps(data))
        assert result is not None and result.code_fix
        assert result.code_fix.original_code == expected_orig
        assert result.code_fix.suggested_code == expected_sugg

    @pytest.mark.parametrize(
        ("raw", "expected_classification", "expected_details_sub"),
        [
            (NARRATION, None, None),
            (
                json.dumps(
                    {"classification": "PRODUCT BUG", "details": "real diagnosis"}
                ),
                "PRODUCT BUG",
                "real diagnosis",
            ),
            (
                "**Classification: INFRASTRUCTURE**\n\nNode went NotReady mid-run.",
                "INFRASTRUCTURE",
                "NotReady",
            ),
            (
                json.dumps({"classification": "SOMETHING", "details": "x"}),
                None,
                None,
            ),
            (
                json.dumps(
                    {
                        "details": (
                            "The failing log line read **Classification: PRODUCT BUG**"
                        )
                    }
                ),
                None,
                None,
            ),
        ],
        ids=[
            "narration_unusable",
            "valid_json",
            "markdown_recovered",
            "unknown_classification",
            "quoted_classification_rejected",
        ],
    )
    def test_response_usability(
        self,
        raw: str,
        expected_classification: str | None,
        expected_details_sub: str | None,
    ) -> None:
        """Only answers with a valid taxonomy classification are accepted."""
        parsed = parse_json_response(raw)
        if expected_classification is None:
            assert parsed is None
        else:
            assert parsed is not None
            assert parsed.classification == expected_classification
            assert expected_details_sub is not None
            assert expected_details_sub in parsed.details


class TestRecoverFromDetails:
    """Tests for recover_from_details including markdown, INFRASTRUCTURE, and code fields."""

    @pytest.mark.parametrize(
        ("initial_cls", "raw", "expected_cls", "must_contain", "must_not_contain"),
        [
            (
                "",
                (
                    '{"classification": "INFRASTRUCTURE", '
                    '"affected_tests": ["test_node_ready"], '
                    '"details": "Node went NotReady during test execution", '
                    '"artifacts_evidence": "[cluster.log]: ERROR node-1 NotReady"}'
                ),
                "INFRASTRUCTURE",
                "NotReady",
                None,
            ),
            (
                "",
                (
                    "**Classification: INFRASTRUCTURE**\n\n"
                    "All 11 failing tests share a single root cause: "
                    "the OCP authentication operator degraded mid-run."
                ),
                "INFRASTRUCTURE",
                "OCP authentication",
                "**Classification:",
            ),
            (
                "",
                "**Classification: PRODUCT BUG**\n\nThe API returns 500 on valid input.",
                "PRODUCT BUG",
                "500",
                None,
            ),
            (
                "CODE ISSUE",
                "**Classification: INFRASTRUCTURE**",
                "CODE ISSUE",
                None,
                None,
            ),
            ("", "", "", None, None),
        ],
        ids=[
            "json_infrastructure",
            "markdown_infrastructure",
            "markdown_product_bug",
            "already_classified",
            "empty_details",
        ],
    )
    def test_recover_classification_cases(
        self,
        initial_cls: str,
        raw: str,
        expected_cls: str,
        must_contain: str | None,
        must_not_contain: str | None,
    ) -> None:
        """recover_from_details recovers JSON/markdown classifications without overwriting existing ones."""
        result = recover_from_details(
            AnalysisDetail(classification=initial_cls, details=raw)
        )
        assert result.classification == expected_cls
        if must_contain is not None:
            assert must_contain in result.details
        if must_not_contain is not None:
            assert must_not_contain not in result.details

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

    @pytest.mark.parametrize(
        ("code_fragment", "expected_orig", "expected_sugg"),
        [
            (
                ', "original_code": "old code", "suggested_code": "new code"',
                "old code",
                "new code",
            ),
            (
                ', "original_code": "print(\\"x\\")", "suggested_code": "print(\\"y\\")"',
                'print("x")',
                'print("y")',
            ),
            ("", None, None),
        ],
        ids=["plain", "escaped_chars", "absent"],
    )
    def test_recover_code_fields(
        self,
        code_fragment: str,
        expected_orig: str | None,
        expected_sugg: str | None,
    ) -> None:
        """Regex recovery extracts plain or JSON-escaped original/suggested code fields."""
        raw = (
            '{"classification": "CODE ISSUE", "affected_tests": ["test_x"], '
            '"details": "broken", "code_fix": {"file": "a.py", "line": "1", '
            f'"change": "fix"{code_fragment}}}}}'
        )
        result = recover_from_details(AnalysisDetail(details=raw))
        assert result.classification == "CODE ISSUE"
        assert result.code_fix
        assert result.code_fix.original_code == expected_orig
        assert result.code_fix.suggested_code == expected_sugg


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


class TestExtractFailuresFromTestReport:
    """Tests for extract_failures_from_test_report()."""

    @staticmethod
    def _make_report(cases: list[dict]) -> dict:
        """Build a minimal Jenkins test report with the given cases."""
        return {"suites": [{"cases": cases}]}

    @pytest.mark.parametrize(
        (
            "case",
            "expected_name",
            "expected_error",
            "expected_trace",
            "expected_status",
        ),
        [
            (
                _report_case(
                    "testFoo",
                    cls="com.example.MyTest",
                    error="expected 1 but got 2",
                    trace="at MyTest.java:42\nat Runner.java:10",
                    duration=1.5,
                ),
                "com.example.MyTest.testFoo",
                "expected 1 but got 2",
                "at MyTest.java:42\nat Runner.java:10",
                "FAILED",
            ),
            (
                _report_case(
                    "TestVmState",
                    error=None,
                    trace=(
                        "tests/vm_state_test.go:201\nExpected\n"
                        "    <v1.PersistentVolumeAccessMode>: ReadWriteMany\n"
                        "to equal\n"
                        "    <v1.PersistentVolumeAccessMode>: ReadWriteOnce\n"
                        "tests/vm_state_test.go:167"
                    ),
                    duration=0.3,
                ),
                "pkg.TestVmState",
                (
                    "Expected <v1.PersistentVolumeAccessMode>: ReadWriteMany"
                    " to equal <v1.PersistentVolumeAccessMode>: ReadWriteOnce"
                ),
                None,
                "FAILED",
            ),
            (
                _report_case(
                    "TestGoUnit",
                    "REGRESSION",
                    cls="",
                    error=None,
                    trace="tests/some_test.go:42\nExpected true to be false",
                    duration=0.1,
                ),
                "TestGoUnit",
                "Expected true to be false",
                "tests/some_test.go:42\nExpected true to be false",
                "REGRESSION",
            ),
            (
                _report_case(
                    "t",
                    cls="C",
                    error="real error",
                    trace="tests/foo.go:10\nsome trace",
                ),
                "C.t",
                "real error",
                "tests/foo.go:10\nsome trace",
                "FAILED",
            ),
            (
                _report_case(
                    "t", cls="C", error="", trace="existing trace with details"
                ),
                "C.t",
                "existing trace with details",
                "existing trace with details",
                "FAILED",
            ),
            (
                _report_case("t", cls="C", error=None, trace=None),
                "C.t",
                "",
                "",
                "FAILED",
            ),
            (
                _report_case(
                    "TestWhitespace",
                    error="   ",
                    trace="tests/some_test.go:99\nActual value did not match expected",
                    duration=0.5,
                ),
                "pkg.TestWhitespace",
                "Actual value did not match expected",
                "tests/some_test.go:99\nActual value did not match expected",
                "FAILED",
            ),
        ],
        ids=[
            "basic_with_error_details",
            "null_details_gomega_stack_fallback",
            "skips_file_line_and_empty_class",
            "prefers_error_details_over_stack",
            "empty_details_stack_fallback",
            "all_fields_null",
            "whitespace_details_stack_fallback",
        ],
    )
    def test_extract_single_failure_case(
        self,
        case: dict,
        expected_name: str,
        expected_error: str,
        expected_trace: str | None,
        expected_status: str,
    ) -> None:
        """Extracts test name, error summary (with stack fallback), trace, and status."""
        failures = extract_failures_from_test_report(self._make_report([case])).failures
        assert len(failures) == 1
        f = failures[0]
        assert f.test_name == expected_name
        assert f.error_message == expected_error
        assert f.status == expected_status
        if expected_trace is not None:
            assert f.stack_trace == expected_trace
        else:
            assert "ReadWriteMany" in f.stack_trace
            assert "ReadWriteOnce" in f.stack_trace
        if "duration" in case:
            assert f.duration == case["duration"]

    def test_excludes_passed_and_extracts_child_reports(self) -> None:
        """PASSED cases are skipped; childReports failures are extracted."""
        suite_report = self._make_report(
            [
                _report_case("ok", "PASSED", cls="C", error=None, trace=None),
                _report_case("bad", cls="C", error="err", trace=None),
            ]
        )
        suite_failures = extract_failures_from_test_report(suite_report).failures
        assert [f.test_name for f in suite_failures] == ["C.bad"]

        child_report = {
            "childReports": [
                {
                    "result": self._make_report(
                        [
                            _report_case(
                                "test1", "REGRESSION", cls="Sub", error="regressed"
                            )
                        ]
                    )
                }
            ]
        }
        child_failures = extract_failures_from_test_report(child_report).failures
        assert len(child_failures) == 1
        assert child_failures[0].status == "REGRESSION"


# ---- Orchestrated Analysis Tests ----


def test_copy_builtin_agents_to_workspace_respects_user_override(
    tmp_path: Path,
) -> None:
    """Built-in agents copy to .pi/agents/ without overwriting existing user agents."""
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    copy_builtin_agents_to_workspace(fresh)
    dest = fresh / ".pi" / "agents" / "test-analyzer.md"
    assert dest.exists()
    assert "name: test-analyzer" in dest.read_text()

    override = tmp_path / "override"
    user_agent = override / ".pi" / "agents" / "test-analyzer.md"
    user_agent.parent.mkdir(parents=True)
    user_agent.write_text("custom user agent")
    copy_builtin_agents_to_workspace(override)
    assert user_agent.read_text() == "custom user agent"


@pytest.mark.parametrize(
    ("multi_group", "console", "expect_cross_ref", "expect_console"),
    [
        (True, "console output", True, True),
        (False, "console", False, True),
        (False, "", False, False),
    ],
    ids=["multi_group_with_console", "single_group_no_crossref", "no_console"],
)
def test_prepare_orchestrator_workspace(
    tmp_path: Path,
    multi_group: bool,
    console: str,
    expect_cross_ref: bool,
    expect_console: bool,
) -> None:
    """Workspace files are created per group, with cross_ref/console only when applicable."""
    groups = {
        "sig_aaa": [
            FailedTest(test_name="test_a", error_message="err_a", stack_trace="trace_a")
        ]
    }
    if multi_group:
        groups["sig_bbb"] = [
            FailedTest(test_name="test_b", error_message="err_b", stack_trace="trace_b")
        ]

    result = prepare_orchestrator_workspace(groups, console, tmp_path)

    assert set(result) == set(groups)
    for sig in groups:
        assert result[sig]["failure_details"].exists()
        assert ("cross_ref" in result[sig]) is expect_cross_ref
        assert ("console_output" in result[sig]) is expect_console
        if expect_console:
            assert result[sig]["console_output"].exists()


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
    for expected in (
        "sig_1",
        "sig_2",
        "INFRASTRUCTURE",
        "PRODUCT BUG",
        "infra failure",
    ):
        assert expected in file_text
    assert str(results_file) in prompt
    assert "MANDATORY" in prompt
    assert "INFRASTRUCTURE" not in prompt
    assert "cross_failure_patterns" in prompt


@pytest.mark.parametrize(
    ("response", "expected_pattern", "expected_root_cause"),
    [
        (
            json.dumps(
                {
                    "cross_failure_patterns": [
                        {
                            "pattern": "Both failures relate to NFS",
                            "affected_tests": ["test_a", "test_b"],
                            "suggested_root_cause": "NFS server down",
                        }
                    ]
                }
            ),
            "Both failures relate to NFS",
            "NFS server down",
        ),
        ("not valid json at all", None, None),
        (json.dumps({"cross_failure_patterns": []}), None, None),
    ],
    ids=["valid", "invalid_json", "empty_patterns"],
)
def test_parse_cross_failure_response(
    response: str, expected_pattern: str | None, expected_root_cause: str | None
) -> None:
    """Valid cross-failure JSON parses patterns; invalid or empty returns []."""
    patterns = _parse_cross_failure_response(response)
    if expected_pattern is None:
        assert patterns == []
    else:
        assert len(patterns) == 1
        assert patterns[0].pattern == expected_pattern
        assert patterns[0].suggested_root_cause == expected_root_cause


@pytest.mark.asyncio
async def test_run_orchestrated_analysis_success(tmp_path: Path) -> None:
    """run_orchestrated_analysis copies builtin agents and analyzes each group."""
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
    assert patterns == []
    assert (tmp_path / ".pi" / "agents" / "test-analyzer.md").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mock_result", "expect_incomplete_prefix"),
    [
        (AIResult(success=False, text="connection error"), False),
        (
            AIResult(
                success=True,
                text=(
                    "Now let me read the test source code. Now let me examine the "
                    "must-gather artifacts. Let me examine the CDI controller logs."
                ),
            ),
            True,
        ),
    ],
    ids=["ai_failure", "narration_only"],
)
async def test_run_orchestrated_analysis_unusable_or_failed_group(
    tmp_path: Path, mock_result: AIResult, expect_incomplete_prefix: bool
) -> None:
    """Failed or narration-only calls produce placeholder rows without classification (#397)."""
    f1 = FailedTest(test_name="test_a", error_message="err_a")
    groups = {"sig_1": [f1]}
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
    assert analyses[0].test_name == "test_a"
    assert analyses[0].error_signature_v2 == "sig_1"
    assert analyses[0].error_signature == get_legacy_signature(f1)
    assert (
        analyses[0].analysis.details == "Analysis failed; check server logs for details"
    )
    assert not analyses[0].analysis.classification
    assert patterns == []
    if expect_incomplete_prefix:
        assert mock_result.text not in analyses[0].analysis.details
        assert analyses[0].analysis_error.startswith("AI analysis incomplete")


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
    """A group with no classification has no diagnosis to correlate (#399)."""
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
    """A truncated provider stream retries once, auth faults fail fast, and retry logs scrub errors."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first_text", "first_error"),
        [
            ("AI call failed", "AI call failed"),
            (
                '{"details": "the VM said session not found and then"}',
                "OpenAI Responses stream ended before a terminal response event",
            ),
        ],
        ids=["truncated_stream", "partial_text_quoting_auth_phrase"],
    )
    async def test_recoverable_failure_is_retried(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        first_text: str,
        first_error: str,
    ) -> None:
        """Recoverable transport errors retry once even when partial text quotes auth phrases."""
        complete = json.dumps(
            {
                "classification": "CODE ISSUE",
                "affected_tests": ["test_foo"],
                "details": "completed on the retry",
            }
        )
        mock_cli = AsyncMock(
            side_effect=[
                AIResult(success=False, text=first_text, error=first_error),
                AIResult(success=True, text=complete),
            ]
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        parsed, _sig = await _call_single_ai(
            tmp_path, ai_provider="openai", ai_model="gpt-5.6-luna"
        )
        assert mock_cli.await_count == 2
        assert parsed.classification == "CODE ISSUE"
        assert parsed.details == "completed on the retry"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("text", "error"),
        [
            ("authentication required", "authentication required"),
            ("", "invalid_api_key"),
        ],
        ids=["auth_required", "invalid_api_key"],
    )
    async def test_auth_failure_does_not_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        text: str,
        error: str,
    ) -> None:
        """Auth faults fail fast without retrying."""
        mock_cli = AsyncMock(
            return_value=AIResult(success=False, text=text, error=error)
        )
        monkeypatch.setattr("rootcoz.engine.core.call_ai_once", mock_cli)

        with pytest.raises(RuntimeError):
            await _call_single_ai(
                tmp_path, ai_provider="openai", ai_model="gpt-5.6-luna"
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

        from rootcoz.engine.core import logger as core_logger

        with capture_main_logs(caplog, logging.WARNING, logger=core_logger):
            await _call_single_ai(
                tmp_path, ai_provider="openai", ai_model="gpt-5.6-luna"
            )

        assert mock_cli.await_count == 2
        # Guard against a vacuous pass: the retry must actually have been logged.
        assert any(
            "retrying recoverable failure" in record.message
            for record in caplog.records
        )
        assert secret not in caplog.text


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
    async def test_execute_ai_call_with_retry_fatal_exceptions_and_errors_do_not_retry(
        self,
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
            AIResult(success=False, text="", error="AI session unavailable"),
            AIResult(
                success=False,
                text="",
                error="Server provider access requires an administrator grant",
            ),
            ValueError("Server provider access requires an administrator grant"),
            TypeError("bad argument"),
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
    """Behavioral tests for custom agent precedence and rubric fallback (#697)."""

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

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "custom_override", [False, True], ids=["builtin", "custom"]
    )
    async def test_single_ai_analysis_rubric_routing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, custom_override: bool
    ) -> None:
        """Built-in agent carries rubric in system prompt; custom override gets fallback in user prompt."""
        override_body = "Custom project test-analyzer instructions"
        if custom_override:
            agents_dir = tmp_path / ".pi" / "agents"
            agents_dir.mkdir(parents=True)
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
            job_id="job-697",
        )

        assert len(results) == 1
        assert len(captured) == 1
        user_prompt, kwargs = captured[0]
        system_prompt = kwargs.get("system_prompt", "")

        if custom_override:
            assert system_prompt == override_body + "\n"
            assert "Classification Decision Rubric" not in system_prompt
            assert "in your system prompt" not in user_prompt
            assert "Classification Decision Rubric" in user_prompt
        else:
            assert "Classification Decision Rubric" in system_prompt
            assert "in your system prompt" in user_prompt
