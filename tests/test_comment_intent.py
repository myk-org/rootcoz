"""Tests for the /api/analyze-comment-intent endpoint."""

import asyncio
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from pi_sidecar_client import AIResult
from starlette.testclient import TestClient

from rootcoz import storage
from tests.conftest import build_test_env

_ADMIN_AUTH_HEADERS = {
    "Authorization": "Bearer test-admin-key-16chars"
}  # pragma: allowlist secret


@contextmanager
def _intent_client(temp_db_path: Path, *, with_ai_env: bool = True):
    """Build a TestClient with or without server-level AI env vars."""
    env_kwargs: dict[str, str] = {"DB_PATH": str(temp_db_path)}
    if with_ai_env:
        env_kwargs.update(
            AI_PROVIDER="gemini",
            AI_MODEL="gemini-2.5-flash",
            GEMINI_API_KEY="test-key",  # pragma: allowlist secret
        )
    env = build_test_env(**env_kwargs)
    if not with_ai_env:
        env.pop("AI_PROVIDER", None)
        env.pop("AI_MODEL", None)

    from rootcoz.config import clear_settings_cache
    from rootcoz.main import app

    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(storage, "DB_PATH", temp_db_path),
    ):
        clear_settings_cache()
        try:
            with TestClient(app, headers=_ADMIN_AUTH_HEADERS) as c:
                yield c
        finally:
            clear_settings_cache()


def _store_job_with_ai_config(
    temp_db_path: Path, job_id: str, ai_provider: str, ai_model: str
) -> None:
    result_data = {
        "job_id": job_id,
        "status": "completed",
        "summary": "test",
        "request_params": {"ai_provider": ai_provider, "ai_model": ai_model},
        "failures": [],
    }

    async def _save() -> None:
        await storage.init_db()
        await storage.save_result(job_id, "http://jenkins/1", "completed", result_data)

    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(_save())


@pytest.fixture
def client(temp_db_path: Path):
    with _intent_client(temp_db_path, with_ai_env=True) as c:
        yield c


class TestAnalyzeCommentIntent:
    """Tests for /api/analyze-comment-intent endpoint."""

    @pytest.mark.parametrize(
        ("ai_response", "comment", "expected_reviewed", "expected_reason"),
        [
            pytest.param(
                AIResult(
                    success=True,
                    text='{"suggests_reviewed": true, "reason": "Bug filed with Jira link"}',
                ),
                "Filed JIRA-123 for this failure",
                True,
                "Bug filed with Jira link",
                id="suggests_reviewed",
            ),
            pytest.param(
                AIResult(
                    success=True,
                    text='{"suggests_reviewed": false, "reason": "Sharing a URL for context"}',
                ),
                "Here's the docs link: https://docs.example.com/troubleshooting",
                False,
                "Sharing a URL for context",
                id="context_only",
            ),
            pytest.param(
                AIResult(success=False, text="AI service unavailable"),
                "Fixed in commit abc123",
                False,
                "",
                id="ai_failure_default",
            ),
            pytest.param(
                AIResult(success=True, text="This is not valid JSON at all"),
                "some comment",
                False,
                "",
                id="invalid_json_default",
            ),
        ],
    )
    def test_intent_classification_and_fallbacks(
        self,
        client: TestClient,
        ai_response: AIResult,
        comment: str,
        expected_reviewed: bool,
        expected_reason: str,
    ) -> None:
        with patch("rootcoz.main.call_ai_once", return_value=ai_response) as mock_ai:
            response = client.post(
                "/api/analyze-comment-intent", json={"comment": comment}
            )
        assert response.status_code == 200
        data = response.json()
        assert data["suggests_reviewed"] is expected_reviewed
        assert data["reason"] == expected_reason
        mock_ai.assert_called_once()

    def test_records_usage_and_forwards_provider_and_model(
        self, client: TestClient
    ) -> None:
        ai_response = AIResult(
            success=True,
            text='{"suggests_reviewed": true, "reason": "Bug filed"}',
        )
        with (
            patch("rootcoz.main.call_ai_once", return_value=ai_response) as mock_ai,
            patch("rootcoz.token_tracking.record_ai_usage") as mock_record,
        ):
            response = client.post(
                "/api/analyze-comment-intent",
                json={
                    "comment": "Filed JIRA-123",
                    "ai_provider": "claude",
                    "ai_model": "claude-sonnet-4-20250514",
                },
            )
        assert response.status_code == 200
        assert response.json()["suggests_reviewed"] is True
        assert mock_ai.call_args.kwargs["ai_provider"] == "claude"
        assert mock_ai.call_args.kwargs["ai_model"] == "claude-sonnet-4-20250514"
        mock_record.assert_called_once()
        assert mock_record.call_args.kwargs["job_id"] == "comment-intent"
        assert mock_record.call_args.kwargs["call_type"] == "comment_intent"

    def test_missing_comment_field_returns_422(self, client: TestClient) -> None:
        assert client.post("/api/analyze-comment-intent", json={}).status_code == 422


class TestAnalyzeCommentIntentJobFallback:
    """Tests for AI config fallback and precedence across body, env, and stored job."""

    @pytest.mark.parametrize(
        ("with_ai_env", "job_ai", "body_extra", "expected_provider", "expected_model"),
        [
            pytest.param(
                False,
                ("claude", "claude-sonnet-4-20250514"),
                {},
                "claude",
                "claude-sonnet-4-20250514",
                id="job_fallback",
            ),
            pytest.param(
                False,
                ("gemini", "gemini-2.5-flash"),
                {"ai_provider": "claude", "ai_model": "claude-sonnet-4-20250514"},
                "claude",
                "claude-sonnet-4-20250514",
                id="body_over_job",
            ),
            pytest.param(
                True,
                ("claude", "claude-sonnet-4-20250514"),
                {},
                "gemini",
                "gemini-2.5-flash",
                id="env_over_job",
            ),
        ],
    )
    def test_ai_config_precedence(
        self,
        temp_db_path: Path,
        with_ai_env: bool,
        job_ai: tuple[str, str],
        body_extra: dict,
        expected_provider: str,
        expected_model: str,
    ) -> None:
        _store_job_with_ai_config(temp_db_path, "job-1", *job_ai)
        ai_response = AIResult(
            success=True, text='{"suggests_reviewed": true, "reason": "ok"}'
        )
        with (
            _intent_client(temp_db_path, with_ai_env=with_ai_env) as c,
            patch("rootcoz.main.call_ai_once", return_value=ai_response) as mock_ai,
        ):
            resp = c.post(
                "/api/analyze-comment-intent",
                json={"comment": "Filed JIRA-123", "job_id": "job-1", **body_extra},
            )
        assert resp.status_code == 200
        assert mock_ai.call_args.kwargs["ai_provider"] == expected_provider
        assert mock_ai.call_args.kwargs["ai_model"] == expected_model

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"comment": "Filed JIRA-123"}, id="no_job_id"),
            pytest.param(
                {"comment": "Filed JIRA-123", "job_id": "nonexistent"},
                id="nonexistent_job_id",
            ),
        ],
    )
    def test_no_ai_config_returns_400(self, temp_db_path: Path, payload: dict) -> None:
        with _intent_client(temp_db_path, with_ai_env=False) as c:
            assert (
                c.post("/api/analyze-comment-intent", json=payload).status_code == 400
            )


class TestCommentIntentTurnUsability:
    """#569: the ninth `call_ai_once` site names its own ``accept_turn``."""

    @pytest.mark.parametrize(
        ("ai_response", "expected_reviewed", "check_accept_turn"),
        [
            pytest.param(
                AIResult(
                    success=False,
                    text="Let me look at the comment...",
                    error="503 Service Unavailable",
                    status_code=503,
                ),
                False,
                True,
                id="error_bearing_narration_unusable",
            ),
            pytest.param(
                AIResult(
                    success=True,
                    text='{"suggests_reviewed": true, "reason": "linked"}',
                    error="503 Service Unavailable",
                ),
                True,
                False,
                id="completed_json_turn_usable",
            ),
        ],
    )
    def test_turn_usability(
        self,
        client: TestClient,
        ai_response: AIResult,
        expected_reviewed: bool,
        check_accept_turn: bool,
    ) -> None:
        with patch("rootcoz.main.call_ai_once", return_value=ai_response) as mock_ai:
            response = client.post(
                "/api/analyze-comment-intent", json={"comment": "filed"}
            )
        assert response.status_code == 200
        assert response.json()["suggests_reviewed"] is expected_reviewed
        if check_accept_turn:
            accept_turn = mock_ai.call_args.kwargs["accept_turn"]
            assert accept_turn('{"suggests_reviewed": true}') is True
            assert accept_turn("Let me look at the comment...") is False
