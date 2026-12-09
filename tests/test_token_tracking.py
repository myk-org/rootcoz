"""Tests for token_tracking module."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pi_sidecar_client import AIResult, AITokenUsage

from rootcoz.token_tracking import (
    build_token_usage_summary,
    failure_group_usage,
    reanalysis_usage_scope,
    record_ai_usage,
    summarize_token_usage,
)


class TestRecordAiUsage:
    """Tests for record_ai_usage."""

    @pytest.mark.asyncio
    async def test_records_usage_when_present(self) -> None:
        """Records token usage when AIResult has usage data."""
        usage = AITokenUsage(
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=10,
            cache_write_tokens=5,
            cost_usd=0.05,
            duration_ms=1200,
            provider="claude",
            model="opus-4",
        )
        result = AIResult(success=True, text="analysis output", usage=usage)

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage(
                job_id="job-123",
                result=result,
                call_type="analysis",
                prompt_chars=500,
            )
            mock_record.assert_called_once_with(
                job_id="job-123",
                ai_provider="claude",
                ai_model="opus-4",
                call_type="analysis",
                input_tokens=100,
                output_tokens=50,
                cache_read_tokens=10,
                cache_write_tokens=5,
                cost_usd=0.05,
                duration_ms=1200,
                prompt_chars=500,
                response_chars=len("analysis output"),
                credential_source="unknown",
                username="",
                user_id=None,
                error_signature="",
                error_signature_v2="",
                child_job_name="",
                child_build_number=0,
                failure_id="",
                usage_attempt="",
                success=True,
                cost_partial=False,
                session_id="",
                thinking_level="",
            )

    @pytest.mark.asyncio
    async def test_records_username_from_contextvar(self) -> None:
        """Records attributed username and user_id from ai_username/ai_user_id ContextVars."""
        from rootcoz.ai_client import ai_user_id, ai_username

        usage = AITokenUsage(input_tokens=10, output_tokens=5, cost_usd=0.01)
        result = AIResult(success=True, text="ok", usage=usage)
        u_token = ai_username.set("Alice")
        id_token = ai_user_id.set(42)
        try:
            with patch(
                "rootcoz.token_tracking.storage.record_token_usage",
                new_callable=AsyncMock,
            ) as mock_record:
                await record_ai_usage(job_id="job-u", result=result, call_type="chat")
                assert mock_record.call_args.kwargs["username"] == "Alice"
                assert mock_record.call_args.kwargs["user_id"] == 42
        finally:
            ai_user_id.reset(id_token)
            ai_username.reset(u_token)

    @pytest.mark.asyncio
    async def test_records_failed_call_outcome(self) -> None:
        """A failed call that still consumed tokens is stored as failed, not skipped."""
        usage = AITokenUsage(input_tokens=10, output_tokens=0, cost_usd=0.01)
        result = AIResult(success=False, text="", usage=usage)

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage(job_id="job-1", result=result, call_type="primary")
            assert mock_record.call_args.kwargs["success"] is False

    @pytest.mark.asyncio
    async def test_records_partial_prompt_cost(self) -> None:
        """A prompt cost covering only some turns is stored as a lower bound.

        pi-sidecar-client puts the flag on the usage object, so that is where
        rootcoz must read it from.
        """
        usage = AITokenUsage(
            input_tokens=100, output_tokens=50, cost_usd=0.02, cost_partial=True
        )
        result = SimpleNamespace(success=True, text="analysis output", usage=usage)

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage(job_id="job-1", result=result, call_type="primary")
            assert mock_record.call_args.kwargs["cost_partial"] is True

    @pytest.mark.asyncio
    async def test_falls_back_to_result_when_usage_has_no_flag(self) -> None:
        """An older client without the usage field still propagates a result-level flag."""

        class LegacyUsage:
            """Client before cost_partial existed: no such attribute at all."""

            provider = "gemini"
            model = "pro"
            input_tokens = 100
            output_tokens = 50
            cache_read_tokens = 0
            cache_write_tokens = 0
            cost_usd = 0.02
            duration_ms = 10

        result = SimpleNamespace(
            success=True,
            text="output",
            usage=LegacyUsage(),
            cost_partial=True,
        )

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage(job_id="job-1", result=result, call_type="primary")
            assert mock_record.call_args.kwargs["cost_partial"] is True

    @pytest.mark.asyncio
    async def test_missing_partial_flag_means_complete_cost(self) -> None:
        """Clients without cost_partial report a complete cost, not a partial one."""
        usage = AITokenUsage(input_tokens=10, output_tokens=5, cost_usd=0.01)
        result = AIResult(success=True, text="output", usage=usage)

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage(job_id="job-1", result=result, call_type="primary")
            assert mock_record.call_args.kwargs["cost_partial"] is False

    def test_summary_flags_partial_totals(self) -> None:
        """A group summary is partial when any recorded call in it was partial."""
        records = [
            {
                "ai_provider": "gemini",
                "ai_model": "test",
                "call_type": "primary",
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 15,
                "cost_usd": 0.02,
                "duration_ms": 5,
                "credential_source": "user",
                "cost_partial": True,
            },
        ]
        assert summarize_token_usage(records).cost_partial is True

    def test_legacy_rows_without_success_stay_unknown(self) -> None:
        """Rows predating outcome tracking report None, not a guessed failure."""
        records = [
            {
                "ai_provider": "gemini",
                "ai_model": "test",
                "call_type": "primary",
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 2,
                "cost_usd": 0.01,
                "duration_ms": 5,
                "credential_source": "user",
            },
            {
                "ai_provider": "gemini",
                "ai_model": "test",
                "call_type": "primary",
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 2,
                "cost_usd": 0.01,
                "duration_ms": 5,
                "credential_source": "user",
                "success": 0,
            },
        ]
        calls = summarize_token_usage(records).calls
        assert [c.success for c in calls] == [None, False]

    @pytest.mark.asyncio
    async def test_records_zero_usage_without_metadata(self) -> None:
        result = AIResult(success=True, text="output")
        assert result.usage is None

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage("job-123", result, "analysis")
            mock_record.assert_called_once()
            assert mock_record.call_args.kwargs["input_tokens"] == 0
            assert mock_record.call_args.kwargs["output_tokens"] == 0
            assert mock_record.call_args.kwargs["credential_source"] == "unknown"

    @pytest.mark.asyncio
    async def test_skips_when_job_id_empty(self) -> None:
        """Does nothing when job_id is empty."""
        usage = AITokenUsage(
            input_tokens=100, output_tokens=50, provider="claude", model="opus"
        )
        result = AIResult(success=True, text="output", usage=usage)

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage(job_id="", result=result, call_type="analysis")
            mock_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_best_effort_errors_dont_propagate(self) -> None:
        """Errors in storage do not propagate."""
        usage = AITokenUsage(
            input_tokens=100, output_tokens=50, provider="claude", model="opus"
        )
        result = AIResult(success=True, text="output", usage=usage)

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
            side_effect=RuntimeError("DB unavailable"),
        ):
            # Should not raise
            await record_ai_usage(job_id="job-123", result=result, call_type="analysis")

    @pytest.mark.asyncio
    async def test_falls_back_to_parameter_provider_model(self) -> None:
        """Uses parameter provider/model when usage lacks them."""
        usage = AITokenUsage(input_tokens=100, output_tokens=50, provider="", model="")
        result = AIResult(success=True, text="output", usage=usage)

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage(
                job_id="job-123",
                result=result,
                call_type="peer_review",
                ai_provider="gemini",
                ai_model="2.5-pro",
            )
            call_kwargs = mock_record.call_args.kwargs
            assert call_kwargs["ai_provider"] == "gemini"
            assert call_kwargs["ai_model"] == "2.5-pro"
            assert call_kwargs["call_type"] == "peer_review"

    @pytest.mark.asyncio
    async def test_reanalysis_scope_marks_primary_only_and_resets(self) -> None:
        result = AIResult(success=True, text="ok", usage=AITokenUsage(input_tokens=3))
        with patch(
            "rootcoz.token_tracking.storage.record_token_usage", new_callable=AsyncMock
        ) as mock_record:
            with (
                reanalysis_usage_scope("failure-uuid"),
                failure_group_usage("job-1", "signature"),
            ):
                await record_ai_usage("job-1", result, "primary")
                await record_ai_usage("job-1", result, "peer")
            with failure_group_usage("job-1", "signature"):
                await record_ai_usage("job-1", result, "primary")
        first, second, third = (call.kwargs for call in mock_record.call_args_list)
        assert first["call_type"] == "reanalysis"
        assert first["failure_id"] == "failure-uuid"
        assert first["usage_attempt"]
        assert second["call_type"] == "peer"
        assert second["error_signature"] == ""
        assert third["call_type"] == "primary"
        assert third["error_signature"] == "signature"

    @pytest.mark.asyncio
    async def test_records_correct_response_chars(self) -> None:
        """response_chars is derived from len(result.text)."""
        long_text = "x" * 12345
        usage = AITokenUsage(
            input_tokens=10, output_tokens=20, provider="claude", model="m"
        )
        result = AIResult(success=True, text=long_text, usage=usage)

        with patch(
            "rootcoz.token_tracking.storage.record_token_usage",
            new_callable=AsyncMock,
        ) as mock_record:
            await record_ai_usage(job_id="job-1", result=result, call_type="analysis")
            assert mock_record.call_args.kwargs["response_chars"] == 12345


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (["user"], "user"),
        (["server"], "server"),
        (["user", "server", None], "mixed"),
        (["user", "unknown"], "unknown"),
        (["server", None], "unknown"),
        ([], "unknown"),
    ],
)
def test_per_failure_credential_source(sources, expected) -> None:
    records = [
        {
            "ai_provider": "gemini",
            "ai_model": "test",
            "call_type": "primary",
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "total_tokens": 0,
            "cost_usd": None,
            "duration_ms": None,
            "credential_source": source,
        }
        for source in sources
    ]
    assert summarize_token_usage(records).credential_source == expected


class TestBuildTokenUsageSummary:
    """Tests for build_token_usage_summary."""

    @pytest.mark.asyncio
    async def test_detailed_totals_come_from_storage_not_calls(self) -> None:
        totals = {
            "total_calls": 7,
            "total_input_tokens": 900,
            "total_output_tokens": 100,
            "total_cache_read_tokens": 8,
            "total_cache_write_tokens": 4,
            "total_tokens": 1000,
            "total_cost_usd": None,
            "total_duration_ms": 12,
            "credential_source": "server",
            "cost_partial": False,
        }
        record = {
            "ai_provider": "gemini",
            "ai_model": "test",
            "call_type": "analysis",
            "input_tokens": 1,
            "output_tokens": 2,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "total_tokens": 3,
            "cost_usd": 0.01,
            "duration_ms": 5,
        }
        with (
            patch(
                "rootcoz.token_tracking.storage.get_job_token_usage_totals",
                new_callable=AsyncMock,
                return_value=totals,
            ) as mock_totals,
            patch(
                "rootcoz.token_tracking.storage.get_job_token_usage_details",
                new_callable=AsyncMock,
                return_value=(totals, [record]),
            ) as mock_calls,
        ):
            detailed = await build_token_usage_summary("job-123")
            aggregate = await build_token_usage_summary("job-123", detailed=False)
        assert detailed is not None and aggregate is not None
        assert (
            detailed.model_dump(exclude={"calls"})
            == aggregate.model_dump(exclude={"calls"})
            == totals
        )
        assert len(detailed.calls) == 1
        assert aggregate.calls == []
        mock_totals.assert_awaited_once_with("job-123")
        mock_calls.assert_awaited_once_with("job-123")

    @pytest.mark.asyncio
    async def test_returns_none_when_no_records(self) -> None:
        """Returns None when no records exist."""
        with patch(
            "rootcoz.token_tracking.storage.get_job_token_usage_details",
            new_callable=AsyncMock,
            return_value=(None, []),
        ):
            result = await build_token_usage_summary("job-123")
            assert result is None

    @pytest.mark.asyncio
    async def test_builds_correct_summary(self) -> None:
        """Builds correct summary from multiple records."""
        records = [
            {
                "ai_provider": "claude",
                "ai_model": "opus-4",
                "call_type": "analysis",
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_tokens": 10,
                "cache_write_tokens": 5,
                "total_tokens": 150,
                "cost_usd": 0.05,
                "duration_ms": 1200,
            },
            {
                "ai_provider": "gemini",
                "ai_model": "2.5-pro",
                "call_type": "peer_review",
                "input_tokens": 200,
                "output_tokens": 80,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 280,
                "cost_usd": 0.03,
                "duration_ms": 800,
            },
        ]
        with (
            patch(
                "rootcoz.token_tracking.storage.get_job_token_usage_details",
                new_callable=AsyncMock,
                return_value=(
                    {
                        "total_calls": 2,
                        "total_input_tokens": 300,
                        "total_output_tokens": 130,
                        "total_cache_read_tokens": 10,
                        "total_cache_write_tokens": 5,
                        "total_tokens": 430,
                        "total_cost_usd": 0.08,
                        "total_duration_ms": 2000,
                    },
                    records,
                ),
            ),
        ):
            summary = await build_token_usage_summary("job-123")

        assert summary is not None
        assert summary.total_calls == 2
        assert summary.total_input_tokens == 300
        assert summary.total_output_tokens == 130
        assert summary.total_cache_read_tokens == 10
        assert summary.total_cache_write_tokens == 5
        assert summary.total_tokens == 430
        assert summary.total_cost_usd == pytest.approx(0.08)
        assert summary.total_duration_ms == 2000
        assert len(summary.calls) == 2
        assert summary.calls[0].provider == "claude"
        assert summary.calls[1].call_type == "peer_review"

    @pytest.mark.asyncio
    async def test_handles_none_cost_usd(self) -> None:
        """Sets total cost to None if any call lacks cost."""
        records = [
            {
                "ai_provider": "claude",
                "ai_model": "opus-4",
                "call_type": "analysis",
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 150,
                "cost_usd": 0.05,
                "duration_ms": 1000,
            },
            {
                "ai_provider": "gemini",
                "ai_model": "2.5-pro",
                "call_type": "analysis",
                "input_tokens": 200,
                "output_tokens": 80,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 280,
                "cost_usd": None,
                "duration_ms": 500,
            },
        ]
        with (
            patch(
                "rootcoz.token_tracking.storage.get_job_token_usage_details",
                new_callable=AsyncMock,
                return_value=(
                    {
                        "total_calls": 2,
                        "total_input_tokens": 300,
                        "total_output_tokens": 130,
                        "total_cache_read_tokens": 0,
                        "total_cache_write_tokens": 0,
                        "total_tokens": 430,
                        "total_cost_usd": None,
                        "total_duration_ms": 1500,
                    },
                    records,
                ),
            ),
        ):
            summary = await build_token_usage_summary("job-123")

        assert summary is not None
        assert summary.total_cost_usd is None
        # Other totals should still be correct
        assert summary.total_input_tokens == 300

    @pytest.mark.asyncio
    async def test_returns_none_on_storage_error(self) -> None:
        """Returns None when storage raises an exception."""
        with patch(
            "rootcoz.token_tracking.storage.get_job_token_usage_details",
            new_callable=AsyncMock,
            side_effect=RuntimeError("DB error"),
        ):
            result = await build_token_usage_summary("job-123")
            assert result is None

    @pytest.mark.asyncio
    async def test_handles_none_duration_ms(self) -> None:
        """None duration_ms values are treated as 0 in totals."""
        records = [
            {
                "ai_provider": "claude",
                "ai_model": "opus-4",
                "call_type": "analysis",
                "input_tokens": 50,
                "output_tokens": 20,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 70,
                "cost_usd": 0.01,
                "duration_ms": None,
            },
        ]
        with (
            patch(
                "rootcoz.token_tracking.storage.get_job_token_usage_details",
                new_callable=AsyncMock,
                return_value=(
                    {
                        "total_calls": 1,
                        "total_input_tokens": 50,
                        "total_output_tokens": 20,
                        "total_cache_read_tokens": 0,
                        "total_cache_write_tokens": 0,
                        "total_tokens": 70,
                        "total_cost_usd": 0.01,
                        "total_duration_ms": 0,
                    },
                    records,
                ),
            ),
        ):
            summary = await build_token_usage_summary("job-123")

        assert summary is not None
        assert summary.total_duration_ms == 0
