"""Tests for comment enrichment."""

import time
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from rootcoz.comment_enrichment import (
    detect_github_issues,
    detect_github_prs,
    detect_jira_keys,
    detect_mentions,
    fetch_github_issue_status,
    fetch_github_pr_status,
    fetch_jira_ticket_status,
)
from rootcoz.jira import resolve_jira_connection_from_params


def _make_response(status_code: int, payload: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if payload is not None:
        resp.json.return_value = payload
    return resp


@contextmanager
def _mock_async_client(
    *, response: MagicMock | None = None, side_effect: object = None
):
    with patch("rootcoz.comment_enrichment.httpx.AsyncClient") as mock_client:
        mock_instance = AsyncMock()
        if side_effect is not None:
            mock_instance.get.side_effect = side_effect
        else:
            mock_instance.get.return_value = response
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=False)
        mock_client.return_value = mock_instance
        yield mock_client, mock_instance


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Fix merged: https://github.com/org/repo/pull/123",
            [{"owner": "org", "repo": "repo", "number": 123}],
        ),
        (
            "See https://github.com/a/b/pull/1 and https://github.com/c/d/pull/2",
            [
                {"owner": "a", "repo": "b", "number": 1},
                {"owner": "c", "repo": "d", "number": 2},
            ],
        ),
        ("just a regular comment", []),
    ],
)
def test_detect_github_prs(text: str, expected: list[dict]) -> None:
    assert detect_github_prs(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "See https://github.com/RedHatQE/mtv-api-tests/issues/359",
            [{"owner": "RedHatQE", "repo": "mtv-api-tests", "number": 359}],
        ),
        (
            "See https://github.com/a/b/issues/1 and https://github.com/c/d/issues/2",
            [
                {"owner": "a", "repo": "b", "number": 1},
                {"owner": "c", "repo": "d", "number": 2},
            ],
        ),
        ("just a regular comment", []),
        ("https://github.com/org/repo/pull/42", []),
    ],
)
def test_detect_github_issues(text: str, expected: list[dict]) -> None:
    assert detect_github_issues(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Opened bug: OCPBUGS-12345", ["OCPBUGS-12345"]),
        ("See OCPBUGS-100 and CNV-200", ["OCPBUGS-100", "CNV-200"]),
        ("no jira here", []),
    ],
)
def test_detect_jira_keys(text: str, expected: list[str]) -> None:
    assert detect_jira_keys(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hey @alice, can you check this?", ["alice"]),
        ("@bob and @carol please review", ["bob", "carol"]),
        ("@alice @bob @alice @carol @bob", ["alice", "bob", "carol"]),
        ("just a regular comment", []),
        ("Contact user@domain.com for help", []),
        ("@my-user and @another_user", ["my-user", "another_user"]),
        ("@user123 did this", ["user123"]),
        ("@admin please fix", ["admin"]),
        ("@alice and user@domain.com and @bob", ["alice", "bob"]),
    ],
)
def test_detect_mentions(text: str, expected: list[str]) -> None:
    assert detect_mentions(text) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [
        (200, {"state": "closed", "merged": True}, "merged"),
        (200, {"state": "open", "merged": False}, "open"),
        (404, None, None),
    ],
)
async def test_fetch_github_pr_status(
    status_code: int, payload: dict | None, expected: str | None
) -> None:
    with _mock_async_client(response=_make_response(status_code, payload)):
        assert await fetch_github_pr_status("org", "repo", 123) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "side_effect", "token", "expected"),
    [
        (_make_response(200, {"state": "open"}), None, None, "open"),
        (_make_response(200, {"state": "closed"}), None, None, "closed"),
        (_make_response(404), None, None, None),
        (_make_response(200, {"state": "open"}), None, "ghp_test123", "open"),
        (None, httpx.ConnectError("connection refused"), None, None),
    ],
)
async def test_fetch_github_issue_status(
    response: MagicMock | None,
    side_effect: object,
    token: str | None,
    expected: str | None,
) -> None:
    with _mock_async_client(response=response, side_effect=side_effect) as (
        _,
        mock_instance,
    ):
        kwargs = {"token": token} if token else {}
        assert await fetch_github_issue_status("org", "repo", 42, **kwargs) == expected
        if token:
            headers = mock_instance.get.call_args.kwargs.get("headers", {})
            assert headers.get("Authorization") == f"Bearer {token}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("conn_kwargs", "response", "side_effect", "expected", "expected_calls"),
    [
        pytest.param(
            {
                "jira_cloud_url": "https://myorg.atlassian.net",
                "jira_email": "user@example.com",
                "jira_token": "api-token",
            },
            _make_response(
                200,
                {
                    "issues": [
                        {"key": "PROJ-100", "fields": {"status": {"name": "Closed"}}}
                    ]
                },
            ),
            None,
            "Closed",
            None,
            id="cloud_v3",
        ),
        pytest.param(
            {
                "jira_server_url": "https://jira-server.example.com",
                "jira_pat": "pat-token",
            },
            None,
            [
                _make_response(410),
                _make_response(
                    200,
                    {
                        "issues": [
                            {"key": "PROJ-200", "fields": {"status": {"name": "Open"}}}
                        ]
                    },
                ),
            ],
            "Open",
            2,
            id="fallback_v3_to_v2",
        ),
        pytest.param(
            {"jira_server_url": "https://jira.example.com", "jira_pat": "bad-token"},
            _make_response(403),
            None,
            None,
            None,
            id="non_200_non_410",
        ),
        pytest.param(
            {"jira_server_url": "https://jira.example.com", "jira_pat": "pat"},
            None,
            httpx.ConnectError("connection refused"),
            None,
            None,
            id="network_exception",
        ),
        pytest.param(
            {"jira_server_url": "https://jira.example.com", "jira_pat": "pat"},
            _make_response(200, {"issues": []}),
            None,
            None,
            None,
            id="empty_issues",
        ),
    ],
)
async def test_fetch_jira_ticket_status(
    conn_kwargs: dict,
    response: MagicMock | None,
    side_effect: object,
    expected: str | None,
    expected_calls: int | None,
) -> None:
    with _mock_async_client(response=response, side_effect=side_effect) as (
        _,
        mock_instance,
    ):
        status = await fetch_jira_ticket_status(
            resolve_jira_connection_from_params(**conn_kwargs),
            "PROJ-100",
        )
        assert status == expected
        if expected_calls is not None:
            assert mock_instance.get.call_count == expected_calls


@pytest.mark.asyncio
async def test_fetch_jira_ticket_status_sa_mode_skips_v2_fallback() -> None:
    """Service account connections hit only v3 (the gateway has no v2)."""
    import rootcoz.jira as jira_module

    jira_module._sa_token_cache.clear()
    jira_module._sa_token_cache[
        ("test-client-id", "ATOA-test-secret")
    ] = (  # pragma: allowlist secret
        "minted-test-token",
        time.monotonic() + 3600,
    )
    try:
        with _mock_async_client(response=_make_response(410, {"issues": []})) as (
            mock_client,
            mock_instance,
        ):
            status = await fetch_jira_ticket_status(
                resolve_jira_connection_from_params(
                    jira_oauth_client_secret="ATOA-test-secret",  # pragma: allowlist secret
                    atlassian_oauth_client_id="test-client-id",
                    atlassian_oauth_cloud_id="2b9e35e3-6bd3-4cec-b838-f4249ee02432",
                    jira_site_url="https://myorg.atlassian.net",
                ),
                "PROJ-500",
            )
            assert status is None
            assert mock_instance.get.await_count == 1
            assert mock_instance.get.call_args.args[0].endswith(
                "/rest/api/3/search/jql"
            )
            assert (
                mock_client.call_args.kwargs["headers"]["Authorization"]
                == "Bearer minted-test-token"
            )
    finally:
        jira_module._sa_token_cache.clear()
