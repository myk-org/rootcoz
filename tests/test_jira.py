"""Tests for Jira integration."""

import os
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import rootcoz.jira as jira_module
from rootcoz.config import Settings, jira_availability, jira_unavailable_reason
from rootcoz.error_messages import unavailable_sentence
from rootcoz.jira import (
    ATLASSIAN_TOKEN_URL,
    JiraClient,
    JiraOAuthMintError,
    _extract_text_from_adf,
    complete_jira_connection,
    enrich_with_jira_matches,
    mint_atlassian_access_token,
    resolve_jira_connection,
    resolve_jira_connection_from_params,
)
from rootcoz.models import AnalysisDetail, FailureAnalysis, JiraMatch, ProductBugReport

_BASE_JIRA_ENV = {
    "JENKINS_URL": "https://jenkins.example.com",
    "JENKINS_USER": "testuser",
    "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
}
_CLOUD_ID = "2b9e35e3-6bd3-4cec-b838-f4249ee02432"
_GATEWAY = f"https://api.atlassian.com/ex/jira/{_CLOUD_ID}"
_OAUTH_CREDS = {
    "ATLASSIAN_OAUTH_CLIENT_ID": "test-client-id",
    "JIRA_OAUTH_CLIENT_SECRET": "ATOA-test-secret",  # pragma: allowlist secret
}


def _jira_settings(extra_env: dict[str, str] | None = None) -> Settings:
    env = {**_BASE_JIRA_ENV, **(extra_env or {})}
    auth_mode = env.pop("JIRA_AUTH_MODE", "")
    with patch.dict(os.environ, env, clear=True):
        return Settings(_env_file=None, jira_auth_mode=auth_mode or None)


def _mint_response(
    token: str = "minted-token", expires_in: int = 3600
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": token,
            "expires_in": expires_in,
            "scope": "read:jira-work write:jira-work",
            "token_type": "Bearer",
        },
        request=httpx.Request("POST", ATLASSIAN_TOKEN_URL),
    )


def _mock_async_client(
    *, get_return: Any = None, get_side_effect: Any = None, post_return: Any = None
) -> AsyncMock:
    inst = AsyncMock()
    if get_return is not None:
        inst.get.return_value = get_return
    if get_side_effect is not None:
        inst.get.side_effect = get_side_effect
    if post_return is not None:
        inst.post.return_value = post_return
    inst.__aenter__ = AsyncMock(return_value=inst)
    inst.__aexit__ = AsyncMock(return_value=False)
    return inst


def _mock_jira_client(
    search_return: Any = None, search_side_effect: Any = None
) -> AsyncMock:
    inst = AsyncMock()
    if search_side_effect is not None:
        inst.search = AsyncMock(side_effect=search_side_effect)
    else:
        inst.search = AsyncMock(
            return_value=[] if search_return is None else search_return
        )
    inst.__aenter__ = AsyncMock(return_value=inst)
    inst.__aexit__ = AsyncMock(return_value=False)
    return inst


@pytest.fixture
def jira_settings() -> Settings:
    return _jira_settings(
        {
            "JIRA_URL": "https://testorg.atlassian.net",
            "JIRA_AUTH_MODE": "basic",
            "JIRA_EMAIL": "user@example.com",
            "JIRA_API_TOKEN": "test-token",
            "JIRA_PROJECT_KEY": "PROJ",
        }
    )


@pytest.fixture
def product_bug_failure() -> FailureAnalysis:
    return FailureAnalysis(
        test_name="test_login",
        error="HTTP 500",
        analysis=AnalysisDetail(
            classification="PRODUCT BUG",
            details="Auth service broken",
            product_bug_report=ProductBugReport(
                title="Login fails",
                severity="high",
                component="auth",
                description="Login service returns 500 error",
                jira_search_keywords=["login", "authentication", "500 error"],
            ),
        ),
    )


class TestExtractTextFromAdf:
    @pytest.mark.parametrize(
        ("adf", "expected_sub", "exact"),
        [
            (
                {
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [
                                {"type": "text", "text": "Hello"},
                                {"type": "text", "text": "World"},
                            ],
                        }
                    ],
                },
                "Hello World",
                True,
            ),
            ({}, "", True),
            (
                {
                    "type": "doc",
                    "content": [
                        {
                            "type": "bulletList",
                            "content": [
                                {
                                    "type": "listItem",
                                    "content": [
                                        {
                                            "type": "paragraph",
                                            "content": [
                                                {"type": "text", "text": "item"}
                                            ],
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
                "item",
                False,
            ),
        ],
    )
    def test_extract_text_from_adf(
        self, adf: dict[str, Any], expected_sub: str, exact: bool
    ) -> None:
        text = _extract_text_from_adf(adf)
        assert (text == expected_sub) if exact else (expected_sub in text)


class TestJiraClient:
    @pytest.mark.parametrize(
        ("env", "mode", "api_path", "search_path", "auth", "bearer"),
        [
            (
                {
                    "JIRA_URL": "https://testorg.atlassian.net",
                    "JIRA_AUTH_MODE": "basic",
                    "JIRA_EMAIL": "user@example.com",
                    "JIRA_API_TOKEN": "test-token",
                },
                "cloud",
                "/rest/api/3",
                "/rest/api/3/search/jql",
                ("user@example.com", "test-token"),
                None,
            ),
            (
                {
                    "JIRA_URL": "https://jira.corp.example.com",
                    "JIRA_AUTH_MODE": "basic",
                    "JIRA_EMAIL": "user@example.com",
                    "JIRA_API_TOKEN": "test-token",
                },
                "cloud",
                "/rest/api/3",
                "/rest/api/3/search/jql",
                ("user@example.com", "test-token"),
                None,
            ),
            (
                {
                    "JIRA_URL": "https://jira-server.example.com",
                    "JIRA_AUTH_MODE": "pat",
                    "JIRA_PAT": "server-pat-token",
                },
                "server",
                "/rest/api/2",
                "/rest/api/2/search",
                None,
                "Bearer server-pat-token",
            ),
            (
                {
                    "JIRA_URL": "https://jira.atlassian.net.example.com",
                    "JIRA_AUTH_MODE": "pat",
                    "JIRA_PAT": "server-pat",
                },
                "server",
                "/rest/api/2",
                "/rest/api/2/search",
                None,
                "Bearer server-pat",
            ),
            (
                {
                    "JIRA_URL": "https://myorg.com/atlassian.net",
                    "JIRA_AUTH_MODE": "pat",
                    "JIRA_PAT": "server-pat",
                },
                "server",
                "/rest/api/2",
                "/rest/api/2/search",
                None,
                "Bearer server-pat",
            ),
            (
                {
                    "JIRA_URL": "https://myorg.atlassian.net",
                    "JIRA_AUTH_MODE": "pat",
                    "JIRA_PAT": "ATATT3xFfGF0AbM93-cloud-api-token",
                },
                "server",
                "/rest/api/3",
                "/rest/api/3/search/jql",
                None,
                "Bearer ATATT3xFfGF0AbM93-cloud-api-token",
            ),
        ],
    )
    async def test_auth_and_host_path_detection(
        self,
        env: dict[str, str],
        mode: str,
        api_path: str,
        search_path: str,
        auth: tuple[str, str] | None,
        bearer: str | None,
    ) -> None:
        settings = _jira_settings(env)
        conn = resolve_jira_connection(settings)
        assert (conn.mode, conn.api_path, conn.search_path) == (
            mode,
            api_path,
            search_path,
        )
        async with JiraClient(settings) as client:
            assert (client._api_path, client._search_path, client._auth) == (
                api_path,
                search_path,
                auth,
            )
            assert client._headers.get("Authorization") == bearer

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            (
                "list",
                [
                    {"key": "PROJ", "name": "My Project"},
                    {"key": "OTHER", "name": "Other Project"},
                ],
            ),
            (
                "paginated",
                [
                    {"key": "PROJ", "name": "My Project"},
                    {"key": "OTHER", "name": "Other Project"},
                ],
            ),
            ("fallback", [{"key": "FALL", "name": "Fallback"}]),
            ("error", []),
        ],
    )
    async def test_list_projects(
        self, jira_settings: Settings, mode: str, expected: list[dict[str, str]]
    ) -> None:
        req = httpx.Request("GET", "https://jira.example.com")
        client = JiraClient(jira_settings)
        if mode == "list":
            mock_get = AsyncMock(
                return_value=httpx.Response(200, json=expected, request=req)
            )
        elif mode == "paginated":
            mock_get = AsyncMock(
                return_value=httpx.Response(
                    200, json={"values": expected, "maxResults": 50}, request=req
                )
            )
        elif mode == "fallback":
            fallback_resp = httpx.Response(200, json=expected, request=req)

            async def _side_effect(path: str, **kwargs: Any) -> httpx.Response:
                if "/project/search" in path:
                    raise httpx.HTTPError("search failed")
                return fallback_resp

            mock_get = AsyncMock(side_effect=_side_effect)
        else:
            mock_get = AsyncMock(side_effect=httpx.HTTPError("fail"))
        with patch.object(client._client, "get", mock_get):
            assert await client.list_projects() == expected
        await client.close()

    @pytest.mark.parametrize(
        ("project_key", "payload", "raises", "expected"),
        [
            (
                "PROJ",
                {
                    "levels": [
                        {
                            "id": "10",
                            "name": "Internal",
                            "description": "Internal only",
                        },
                        {"id": "20", "name": "Public"},
                    ]
                },
                False,
                [
                    {"id": "10", "name": "Internal", "description": "Internal only"},
                    {"id": "20", "name": "Public", "description": ""},
                ],
            ),
            ("", None, False, []),
            ("PROJ", None, True, []),
        ],
    )
    async def test_list_security_levels(
        self,
        jira_settings: Settings,
        project_key: str,
        payload: dict[str, Any] | None,
        raises: bool,
        expected: list[dict[str, str]],
    ) -> None:
        client = JiraClient(jira_settings)
        req = httpx.Request("GET", "https://jira.example.com")
        mock_get = (
            AsyncMock(side_effect=httpx.HTTPError("fail"))
            if raises
            else AsyncMock(
                return_value=httpx.Response(200, json=payload or {}, request=req)
            )
        )
        with patch.object(client._client, "get", mock_get):
            assert await client.list_security_levels(project_key) == expected
        await client.close()

    @pytest.mark.parametrize(
        ("keywords", "issues", "expected_first"),
        [
            ([], [], None),
            (
                ["login", "authentication"],
                [
                    {
                        "key": "PROJ-123",
                        "fields": {
                            "summary": "Login failure",
                            "description": "Users cannot log in",
                            "status": {"name": "Open"},
                            "priority": {"name": "High"},
                        },
                    }
                ],
                {
                    "key": "PROJ-123",
                    "summary": "Login failure",
                    "description": "Users cannot log in",
                    "url_prefix": "https://testorg.atlassian.net/browse/",
                },
            ),
            (
                ["test"],
                [
                    {
                        "key": "PROJ-789",
                        "fields": {
                            "summary": "Some issue",
                            "description": None,
                            "status": None,
                            "priority": None,
                        },
                    }
                ],
                {"key": "PROJ-789", "status": "", "priority": "", "description": ""},
            ),
            (
                ["test"],
                [
                    {
                        "key": "PROJ-100",
                        "fields": {
                            "summary": "ADF test",
                            "description": {
                                "type": "doc",
                                "content": [
                                    {
                                        "type": "paragraph",
                                        "content": [
                                            {
                                                "type": "text",
                                                "text": "ADF description text",
                                            }
                                        ],
                                    }
                                ],
                            },
                            "status": {"name": "Open"},
                            "priority": {"name": "High"},
                        },
                    }
                ],
                {"key": "PROJ-100", "description": "ADF description text"},
            ),
        ],
    )
    async def test_search_candidates_and_jql(
        self,
        jira_settings: Settings,
        keywords: list[str],
        issues: list[dict[str, Any]],
        expected_first: dict[str, str] | None,
    ) -> None:
        resp = httpx.Response(
            200,
            json={"issues": issues},
            request=httpx.Request("GET", "https://jira.example.com"),
        )
        client = JiraClient(jira_settings)
        with patch.object(
            client._client, "get", new_callable=AsyncMock, return_value=resp
        ) as mock_get:
            candidates = await client.search(keywords)
        if expected_first is None:
            assert candidates == [] and mock_get.call_count == 0
        else:
            assert len(candidates) == 1
            for k, v in expected_first.items():
                assert (
                    candidates[0]["url"].startswith(v)
                    if k == "url_prefix"
                    else candidates[0][k] == v
                )
            if keywords == ["login", "authentication"]:
                jql = mock_get.call_args.kwargs["params"]["jql"]
                assert (
                    "issuetype = Bug" in jql
                    and 'summary ~ "login"' in jql
                    and 'project = "PROJ"' in jql
                )
        await client.close()


class TestEnrichWithJiraMatches:
    """Jira-specific enrichment contract (generic loop covered in test_issue_matching.py)."""

    @pytest.mark.parametrize("mode", ["disabled", "no_product_bugs", "no_keywords"])
    async def test_skips_when_unavailable_or_nothing_to_search(
        self, product_bug_failure: FailureAnalysis, jira_settings: Settings, mode: str
    ) -> None:
        if mode == "disabled":
            settings, failures = _jira_settings(), [product_bug_failure]
        elif mode == "no_product_bugs":
            settings = jira_settings
            failures = [
                FailureAnalysis(
                    test_name="t",
                    error="e",
                    analysis=AnalysisDetail(classification="CODE ISSUE", details="d"),
                )
            ]
        else:
            settings = jira_settings
            failures = [
                FailureAnalysis(
                    test_name="t",
                    error="e",
                    analysis=AnalysisDetail(
                        classification="PRODUCT BUG",
                        details="d",
                        product_bug_report=ProductBugReport(title="Timeout"),
                    ),
                )
            ]

        with patch("rootcoz.jira.JiraClient") as mock_cls:
            record = await enrich_with_jira_matches(failures, settings)
            mock_cls.assert_not_called()
        assert record["searched"] is False
        if mode == "disabled":
            assert record["reason"] and record["scope"] == []
            assert (
                "auth" not in record["reason"]
                and "Server Settings" not in record["reason"]
            )
        elif mode == "no_keywords":
            assert "keywords" in record["reason"]

    async def test_enriches_with_ai_filtering_and_raw_jira_keys(
        self, product_bug_failure: FailureAnalysis, jira_settings: Settings
    ) -> None:
        mock_cands = [
            {
                "key": "PROJ-100",
                "summary": "Login fails",
                "description": "500",
                "status": "Open",
                "priority": "High",
                "url": "https://jira.example.com/browse/PROJ-100",
            }
        ]
        mock_matches = [
            JiraMatch(key="PROJ-100", summary="Login fails", status="Open", score=0.9)
        ]
        with (
            patch(
                "rootcoz.jira.JiraClient",
                return_value=_mock_jira_client(search_return=mock_cands),
            ),
            patch(
                "rootcoz.jira.filter_matches_with_ai",
                new_callable=AsyncMock,
                return_value=mock_matches,
            ) as mock_filter,
        ):
            record = await enrich_with_jira_matches(
                [product_bug_failure], jira_settings, "claude", "test-model"
            )
        assert [c["key"] for c in mock_filter.call_args.kwargs["candidates"]] == [
            "PROJ-100"
        ]
        assert [
            (m.key, m.score)
            for m in product_bug_failure.analysis.product_bug_report.jira_matches
        ] == [("PROJ-100", 0.9)]
        assert record["scope"] == ["PROJ"] and record["matches"] == 1

    async def test_no_ai_fallback_and_keyword_deduplication(
        self, jira_settings: Settings
    ) -> None:
        f1 = FailureAnalysis(
            test_name="a",
            error="e",
            analysis=AnalysisDetail(
                classification="PRODUCT BUG",
                product_bug_report=ProductBugReport(
                    title="A", jira_search_keywords=["login", "auth"]
                ),
            ),
        )
        f2 = FailureAnalysis(
            test_name="b",
            error="e",
            analysis=AnalysisDetail(
                classification="PRODUCT BUG",
                product_bug_report=ProductBugReport(
                    title="B", jira_search_keywords=["auth", "login"]
                ),
            ),
        )
        mock_inst = _mock_jira_client(
            search_return=[
                {
                    "key": "PROJ-200",
                    "summary": "Bug",
                    "description": "d",
                    "status": "Open",
                    "priority": "Medium",
                    "url": "https://jira.example.com/browse/PROJ-200",
                }
            ]
        )
        with patch("rootcoz.jira.JiraClient", return_value=mock_inst):
            record = await enrich_with_jira_matches([f1, f2], jira_settings)
        assert mock_inst.search.call_count == 1
        assert record == {
            "searched": True,
            "reason": "",
            "scope": ["PROJ"],
            "keyword_sets": 1,
            "candidates": 1,
            "matches": 1,
        }
        assert f1.analysis.product_bug_report.jira_matches[0].key == "PROJ-200"
        assert f1.analysis.product_bug_report.jira_matches[0].score == 0.0
        assert f2.analysis.product_bug_report.jira_matches[0].key == "PROJ-200"

    async def test_search_error_never_raises_and_marks_unsearched(
        self, product_bug_failure: FailureAnalysis, jira_settings: Settings
    ) -> None:
        mock_inst = _mock_jira_client(
            search_side_effect=httpx.ConnectError("Connection refused")
        )
        with patch("rootcoz.jira.JiraClient", return_value=mock_inst):
            record = await enrich_with_jira_matches(
                [product_bug_failure], jira_settings
            )
        assert record["searched"] is False and "failed" in record["reason"]
        assert product_bug_failure.analysis.product_bug_report.jira_matches == []


class TestJiraConnectionResolverAndAuthModes:
    """Explicit auth modes, cloud ID completion, and ATST/OAuth client behavior."""

    @pytest.fixture(autouse=True)
    def _clear_caches(self):
        jira_module._cloud_id_cache.clear()
        jira_module._sa_token_cache.clear()
        yield
        jira_module._cloud_id_cache.clear()
        jira_module._sa_token_cache.clear()

    @pytest.mark.parametrize(
        (
            "env",
            "mode",
            "api_base",
            "browse_base",
            "auth",
            "bearer",
            "api_path",
            "ssl_verify",
        ),
        [
            (
                {
                    **_OAUTH_CREDS,
                    "JIRA_AUTH_MODE": "oauth",
                    "JIRA_URL": "https://myorg.atlassian.net",
                    "ATLASSIAN_OAUTH_CLOUD_ID": _CLOUD_ID,
                    "JIRA_SITE_URL": "https://myorg.atlassian.net",
                    "JIRA_EMAIL": "u@e.com",
                    "JIRA_API_TOKEN": "t",
                    "JIRA_OAUTH_SSL_VERIFY": "false",
                },
                "sa",
                _GATEWAY,
                "https://myorg.atlassian.net",
                None,
                None,
                "/rest/api/3",
                False,
            ),
            (
                {
                    **_OAUTH_CREDS,
                    "JIRA_AUTH_MODE": "oauth",
                    "JIRA_SITE_URL": "https://myorg.atlassian.net",
                },
                "sa",
                "",
                "https://myorg.atlassian.net",
                None,
                None,
                "/rest/api/3",
                True,
            ),
            (
                {
                    "JIRA_AUTH_MODE": "basic",
                    "JIRA_EMAIL": "user@example.com",
                    "JIRA_API_TOKEN": "regular-token",
                    "JIRA_PAT": "unused-pat",
                    "JIRA_CLOUD_URL": "https://myorg.atlassian.net",
                    "JIRA_CLOUD_SSL_VERIFY": "false",
                    "JIRA_SERVER_URL": "https://jira-server.example.com",
                    "JIRA_SERVER_SSL_VERIFY": "true",
                },
                "cloud",
                "https://myorg.atlassian.net",
                "https://myorg.atlassian.net",
                ("user@example.com", "regular-token"),
                None,
                "/rest/api/3",
                False,
            ),
            (
                {
                    **_OAUTH_CREDS,
                    "JIRA_AUTH_MODE": "pat",
                    "JIRA_PAT": "server-pat-token",
                    "JIRA_CLOUD_URL": "https://myorg.atlassian.net",
                    "JIRA_CLOUD_SSL_VERIFY": "true",
                    "JIRA_SERVER_URL": "https://jira-server.example.com",
                    "JIRA_SERVER_SSL_VERIFY": "false",
                },
                "server",
                "https://jira-server.example.com",
                "https://jira-server.example.com",
                None,
                "Bearer server-pat-token",
                "/rest/api/2",
                False,
            ),
            (
                {
                    "JIRA_AUTH_MODE": "atst",
                    "JIRA_ATST_TOKEN": "ATST-test-token",
                    "ATLASSIAN_OAUTH_CLOUD_ID": _CLOUD_ID,
                    "JIRA_SITE_URL": "https://myorg.atlassian.net",
                    "JIRA_OAUTH_SSL_VERIFY": "false",
                    "JIRA_EMAIL": "u@e.com",
                    "JIRA_API_TOKEN": "t",
                    "JIRA_PAT": "p",
                },
                "atst",
                _GATEWAY,
                "https://myorg.atlassian.net",
                None,
                "Bearer ATST-test-token",
                "/rest/api/3",
                False,
            ),  # pragma: allowlist secret
            (
                {
                    "JIRA_AUTH_MODE": "atst",
                    "JIRA_ATST_TOKEN": "ATST-test-token",
                    "JIRA_SITE_URL": "https://myorg.atlassian.net",
                },
                "atst",
                "",
                "https://myorg.atlassian.net",
                None,
                "Bearer ATST-test-token",
                "/rest/api/3",
                True,
            ),  # pragma: allowlist secret
        ],
    )
    def test_resolve_explicit_auth_modes(
        self,
        env: dict[str, str],
        mode: str,
        api_base: str,
        browse_base: str,
        auth: tuple[str, str] | None,
        bearer: str | None,
        api_path: str,
        ssl_verify: bool,
    ) -> None:
        conn = resolve_jira_connection(_jira_settings(env))
        assert (
            conn.mode,
            conn.api_base,
            conn.browse_base,
            conn.auth,
            conn.headers.get("Authorization"),
            conn.api_path,
            conn.ssl_verify,
        ) == (mode, api_base, browse_base, auth, bearer, api_path, ssl_verify)

    @pytest.mark.parametrize(
        "env",
        [
            {
                "JIRA_URL": "https://jira.example.com",
                "JIRA_EMAIL": "u@e.com",
                "JIRA_API_TOKEN": "t",
                "JIRA_OAUTH_CLIENT_SECRET": "ATOA-test-secret",  # pragma: allowlist secret
                "JIRA_PAT": "p",
            },
            {
                "JIRA_AUTH_MODE": "oauth",
                "JIRA_OAUTH_CLIENT_SECRET": "ATOA-test-secret",  # pragma: allowlist secret
                "JIRA_SITE_URL": "https://myorg.atlassian.net",
            },
            {"JIRA_AUTH_MODE": "oauth", "ATLASSIAN_OAUTH_CLIENT_ID": "test-client-id"},
            {
                "JIRA_AUTH_MODE": "basic",
                "JIRA_URL": "https://myorg.atlassian.net",
                "JIRA_API_TOKEN": "t",
            },
            {
                **_OAUTH_CREDS,
                "JIRA_AUTH_MODE": "pat",
                "JIRA_URL": "https://jira-server.example.com",
            },
            {"JIRA_AUTH_MODE": "atst", "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-id"},
        ],
    )
    def test_incomplete_or_unset_mode_resolves_to_none(
        self, env: dict[str, str]
    ) -> None:
        conn = resolve_jira_connection(_jira_settings(env))
        assert conn.mode == "none" and conn.auth is None and conn.headers == {}

    @pytest.mark.parametrize(
        ("mode", "site_url"),
        [
            ("oauth", _GATEWAY),
            ("atst", _GATEWAY),
            ("atst", "myorg.atlassian.net"),
            ("atst", f"https://api.atlassian.com./ex/jira/{_CLOUD_ID}"),
            ("atst", "https://[::1"),
        ],
    )
    def test_unusable_site_url_yields_empty_browse_base(
        self, mode: str, site_url: str
    ) -> None:
        """Unusable or gateway JIRA_SITE_URL yields empty browse_base, never raises (#496)."""
        creds = (
            _OAUTH_CREDS if mode == "oauth" else {"JIRA_ATST_TOKEN": "ATST-test-token"}
        )  # pragma: allowlist secret
        conn = resolve_jira_connection(
            _jira_settings(
                {
                    "JIRA_AUTH_MODE": mode,
                    "ATLASSIAN_OAUTH_CLOUD_ID": _CLOUD_ID,
                    "JIRA_SITE_URL": site_url,
                    **creds,
                }
            )
        )
        assert conn.api_base == _GATEWAY and conn.browse_base == ""

    @pytest.mark.parametrize(
        ("mode", "connect_fails"), [("oauth", False), ("oauth", True), ("atst", False)]
    )
    async def test_complete_jira_connection(
        self, mode: str, connect_fails: bool
    ) -> None:
        creds = (
            _OAUTH_CREDS if mode == "oauth" else {"JIRA_ATST_TOKEN": "ATST-test-token"}
        )  # pragma: allowlist secret
        settings = _jira_settings(
            {
                "JIRA_AUTH_MODE": mode,
                "JIRA_SITE_URL": "https://myorg.atlassian.net",
                **creds,
            }
        )
        conn = resolve_jira_connection(settings)
        assert conn.api_base == ""

        tenant_resp = httpx.Response(
            200,
            json={"cloudId": "resolved-cloud-id"},
            request=httpx.Request(
                "GET", "https://myorg.atlassian.net/_edge/tenant_info"
            ),
        )
        mock_inst = _mock_async_client(
            get_return=None if connect_fails else tenant_resp,
            get_side_effect=httpx.ConnectError("refused") if connect_fails else None,
            post_return=_mint_response("minted-token"),
        )
        with patch("rootcoz.jira.httpx.AsyncClient", return_value=mock_inst):
            completed = await complete_jira_connection(conn)
            if connect_fails:
                assert completed is conn and mock_inst.post.await_count == 0
            else:
                assert (
                    completed.api_base
                    == "https://api.atlassian.com/ex/jira/resolved-cloud-id"
                )
                if mode == "oauth":
                    assert completed.headers["Authorization"] == "Bearer minted-token"
                    assert "ATOA-test-secret" not in str(completed.headers)
                    cached = await complete_jira_connection(
                        resolve_jira_connection(settings)
                    )
                    assert cached.api_base == completed.api_base
                    assert (
                        mock_inst.get.await_count == 1
                        and mock_inst.post.await_count == 1
                    )
                else:
                    assert (
                        completed.headers["Authorization"] == "Bearer ATST-test-token"
                    )
                    assert mock_inst.post.await_count == 0

    @pytest.mark.parametrize(
        ("args", "kwargs", "expected_mode", "expected_auth", "expected_bearer"),
        [
            (
                (),
                {
                    "jira_cloud_url": "https://jira.example.com",
                    "jira_email": "user@example.com",
                    "jira_token": "param-token",
                },
                "cloud",
                ("user@example.com", "param-token"),
                None,
            ),
            (
                ("https://myorg.atlassian.net",),
                {
                    "jira_oauth_client_secret": "ATOA-test-secret",  # pragma: allowlist secret
                    "atlassian_oauth_cloud_id": "c",
                },
                "none",
                None,
                None,
            ),
            (
                ("https://myorg.atlassian.net",),
                {
                    "jira_oauth_client_secret": "ATOA-test-secret",  # pragma: allowlist secret
                    "atlassian_oauth_client_id": "id",
                    "atlassian_oauth_cloud_id": "c",
                },
                "sa",
                None,
                None,
            ),
            (
                ("https://myorg.atlassian.net",),
                {
                    "jira_atst_token": "ATST-test-token",  # pragma: allowlist secret
                    "atlassian_oauth_cloud_id": "c",
                },
                "atst",
                None,
                "Bearer ATST-test-token",
            ),
        ],
    )
    def test_resolve_from_params(
        self,
        args: tuple[str, ...],
        kwargs: dict[str, Any],
        expected_mode: str,
        expected_auth: tuple[str, str] | None,
        expected_bearer: str | None,
    ) -> None:
        with patch.dict(
            os.environ, {"JIRA_PAT": "env-secret-pat", "JIRA_EMAIL": "env@example.com"}
        ):
            conn = resolve_jira_connection_from_params(*args, **kwargs)
        assert (conn.mode, conn.auth, conn.headers.get("Authorization")) == (
            expected_mode,
            expected_auth,
            expected_bearer,
        )
        assert "env-secret-pat" not in str(conn.headers)

    @pytest.mark.parametrize(
        "scenario", ["atst_ok", "sa_ok", "sa_mint_401", "sa_unresolvable"]
    )
    async def test_jira_client_atst_and_sa_entry(self, scenario: str) -> None:
        if scenario == "atst_ok":
            settings = _jira_settings(
                {
                    "ATLASSIAN_OAUTH_CLOUD_ID": _CLOUD_ID,
                    "JIRA_SITE_URL": "https://myorg.atlassian.net",
                    "JIRA_AUTH_MODE": "atst",
                    "JIRA_ATST_TOKEN": "ATST-test-token",
                    "JIRA_PROJECT_KEY": "PROJ",
                }
            )  # pragma: allowlist secret
            mock_inst = _mock_async_client()
            with patch("rootcoz.jira.httpx.AsyncClient", return_value=mock_inst):
                async with JiraClient(settings) as client:
                    assert (
                        client._base_url == _GATEWAY
                        and client._browse_base == "https://myorg.atlassian.net"
                    )
                    assert client._headers["Authorization"] == "Bearer ATST-test-token"
                    assert mock_inst.post.await_count == 0
            search_client = JiraClient(settings)
            resp = httpx.Response(
                200,
                json={"issues": []},
                request=httpx.Request("GET", "https://api.atlassian.com"),
            )
            with patch.object(
                search_client._client, "get", new_callable=AsyncMock, return_value=resp
            ) as mock_get:
                await search_client.search(["login"])
            assert mock_get.call_args.args[0] == "/rest/api/3/search/jql"
            await search_client.close()
        elif scenario == "sa_ok":
            settings = _jira_settings(
                {
                    **_OAUTH_CREDS,
                    "ATLASSIAN_OAUTH_CLOUD_ID": _CLOUD_ID,
                    "JIRA_SITE_URL": "https://myorg.atlassian.net",
                    "JIRA_AUTH_MODE": "oauth",
                }
            )
            with patch(
                "rootcoz.jira.httpx.AsyncClient",
                return_value=_mock_async_client(
                    post_return=_mint_response("minted-tok")
                ),
            ):
                async with JiraClient(settings) as client:
                    assert client._headers["Authorization"] == "Bearer minted-tok"
                    assert (
                        client._base_url == _GATEWAY
                        and client._browse_base == "https://myorg.atlassian.net"
                    )
        elif scenario == "sa_mint_401":
            settings = _jira_settings(
                {
                    **_OAUTH_CREDS,
                    "ATLASSIAN_OAUTH_CLOUD_ID": _CLOUD_ID,
                    "JIRA_AUTH_MODE": "oauth",
                }
            )
            err_resp = httpx.Response(
                401,
                json={"error": "invalid_client"},
                request=httpx.Request("POST", ATLASSIAN_TOKEN_URL),
            )
            with patch(
                "rootcoz.jira.httpx.AsyncClient",
                return_value=_mock_async_client(post_return=err_resp),
            ):
                client = JiraClient(settings)
                with pytest.raises(JiraOAuthMintError, match="HTTP 401"):
                    await client.__aenter__()
                await client.close()
        else:
            settings = _jira_settings(
                {
                    **_OAUTH_CREDS,
                    "JIRA_SITE_URL": "https://myorg.atlassian.net",
                    "JIRA_AUTH_MODE": "oauth",
                }
            )
            with patch(
                "rootcoz.jira.httpx.AsyncClient",
                return_value=_mock_async_client(
                    get_side_effect=httpx.ConnectError("refused")
                ),
            ):
                client = JiraClient(settings)
                with pytest.raises(ValueError, match="administrator"):
                    await client.__aenter__()


class TestAtlassianTokenMinting:
    """mint_atlassian_access_token: body, cache TTL, and secret non-leakage."""

    @pytest.fixture(autouse=True)
    def _clear_sa_token_cache(self):
        jira_module._sa_token_cache.clear()
        yield
        jira_module._sa_token_cache.clear()

    async def test_mint_body_cache_reuse_and_expiry_remint(self) -> None:
        mock_inst = _mock_async_client(post_return=_mint_response("minted-token"))
        with patch("rootcoz.jira.httpx.AsyncClient", return_value=mock_inst):
            first = await mint_atlassian_access_token(
                "test-client-id", "ATOA-test-secret"
            )  # pragma: allowlist secret
            second = await mint_atlassian_access_token(
                "test-client-id", "ATOA-test-secret"
            )  # pragma: allowlist secret
        assert first == second == "minted-token" and mock_inst.post.await_count == 1
        assert mock_inst.post.call_args.args[0] == ATLASSIAN_TOKEN_URL
        assert mock_inst.post.call_args.kwargs["json"] == {
            "grant_type": "client_credentials",
            "client_id": "test-client-id",
            "client_secret": "ATOA-test-secret",  # pragma: allowlist secret
        }

        jira_module._sa_token_cache[("test-client-id", "ATOA-test-secret")] = (
            "stale-token",
            time.monotonic() - 1,
        )  # pragma: allowlist secret
        fresh_inst = _mock_async_client(post_return=_mint_response("fresh-token"))
        with patch("rootcoz.jira.httpx.AsyncClient", return_value=fresh_inst):
            assert (
                await mint_atlassian_access_token("test-client-id", "ATOA-test-secret")
                == "fresh-token"
            )  # pragma: allowlist secret
        assert fresh_inst.post.await_count == 1

    @pytest.mark.parametrize(
        ("status", "body", "match", "extra_sub"),
        [
            (
                401,
                {"error": "invalid_client"},
                "HTTP 401",
                "check client ID and secret",
            ),
            (200, {}, "unexpected", None),
        ],
    )
    async def test_mint_errors_never_leak_secret(
        self, status: int, body: dict[str, Any], match: str, extra_sub: str | None
    ) -> None:
        mock_inst = _mock_async_client(
            post_return=httpx.Response(
                status, json=body, request=httpx.Request("POST", ATLASSIAN_TOKEN_URL)
            )
        )
        with (
            patch("rootcoz.jira.httpx.AsyncClient", return_value=mock_inst),
            pytest.raises(JiraOAuthMintError, match=match) as exc_info,
        ):
            await mint_atlassian_access_token(
                "test-client-id", "ATOA-test-secret"
            )  # pragma: allowlist secret
        if extra_sub:
            assert extra_sub in str(exc_info.value)
        assert "ATOA-test-secret" not in str(exc_info.value)

    def test_secret_not_in_connection_repr(self) -> None:
        """The dataclass repr never exposes the OAuth client secret."""
        conn = resolve_jira_connection(
            _jira_settings(
                {
                    **_OAUTH_CREDS,
                    "JIRA_URL": "https://myorg.atlassian.net",
                    "JIRA_AUTH_MODE": "oauth",
                }
            )
        )
        assert "ATOA-test-secret" not in repr(conn)


class TestJiraAvailability:
    """One availability answer, derived from the connection (#536)."""

    MANDATED_SENTENCE = (
        "Jira is not configured on this server — an administrator has to set it "
        "up in Server Settings."
    )

    @pytest.mark.parametrize(
        ("mode", "env"),
        [
            (
                "basic",
                {
                    "JIRA_CLOUD_URL": "https://myorg.atlassian.net",
                    "JIRA_EMAIL": "me@example.com",
                    "JIRA_API_TOKEN": "api-token",
                },
            ),  # pragma: allowlist secret
            (
                "pat",
                {
                    "JIRA_SERVER_URL": "https://jira.example.com",
                    "JIRA_PAT": "pat-token",
                },
            ),  # pragma: allowlist secret
            (
                "oauth",
                {
                    "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-1",
                    "ATLASSIAN_OAUTH_CLIENT_ID": "client-1",
                    "JIRA_OAUTH_CLIENT_SECRET": "ATOA-secret",  # pragma: allowlist secret
                },
            ),
            (
                "atst",
                {
                    "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-1",
                    "JIRA_ATST_TOKEN": "ATST-token",
                },
            ),  # pragma: allowlist secret
        ],
    )
    def test_a_fully_configured_method_is_available(
        self, mode: str, env: dict[str, str]
    ) -> None:
        assert jira_availability(_jira_settings({**env, "JIRA_AUTH_MODE": mode})) == (
            True,
            "",
        )

    @pytest.mark.parametrize(
        ("mode", "env", "expected_sub", "check_user_sentence"),
        [
            (
                "basic",
                {
                    "JIRA_EMAIL": "me@example.com",
                    "JIRA_CLOUD_URL": "https://myorg.atlassian.net",
                },
                "jira_api_token",
                True,
            ),
            ("pat", {"JIRA_SERVER_URL": "https://jira.example.com"}, "jira_pat", True),
            (
                "oauth",
                {
                    "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-1",
                    "ATLASSIAN_OAUTH_CLIENT_ID": "client-1",
                },
                "jira_oauth_client_secret",
                True,
            ),
            ("atst", {"ATLASSIAN_OAUTH_CLOUD_ID": "cloud-1"}, "jira_atst_token", True),
            (
                "basic",
                {
                    "JIRA_EMAIL": "me@example.com",
                    "JIRA_API_TOKEN": "t",
                    "JIRA_SITE_URL": "https://myorg.atlassian.net",
                },
                "jira_cloud_url is unset",
                False,
            ),
            (
                "pat",
                {"JIRA_PAT": "t", "JIRA_SITE_URL": "https://myorg.atlassian.net"},
                "jira_server_url is unset",
                False,
            ),
            (
                "",
                {
                    "JIRA_CLOUD_URL": "https://myorg.atlassian.net",
                    "JIRA_EMAIL": "me@example.com",
                    "JIRA_API_TOKEN": "t",
                    "JIRA_PAT": "p",
                },
                "no Jira auth method is configured",
                False,
            ),
        ],
    )
    def test_missing_credential_or_locator_and_mandated_user_sentence(
        self,
        mode: str,
        env: dict[str, str],
        expected_sub: str,
        check_user_sentence: bool,
    ) -> None:
        settings = _jira_settings({**env, **({"JIRA_AUTH_MODE": mode} if mode else {})})
        available, detail = jira_availability(settings)
        assert available is False and expected_sub in detail
        if check_user_sentence:
            assert f"'{mode}'" in detail and "Settings" not in detail
            sentence = unavailable_sentence("jira", "server_unconfigured")
            assert sentence == self.MANDATED_SENTENCE
            assert mode not in sentence and expected_sub not in sentence

    @pytest.mark.parametrize("mode", ["oauth", "atst"])
    def test_the_gateway_cloud_id_is_required_and_a_site_url_cannot_replace_it(
        self, mode: str
    ) -> None:
        """r12 security case: per-request jira_site_url cannot substitute for cloud ID."""
        env = {
            "JIRA_AUTH_MODE": mode,
            "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-1",
            "ATLASSIAN_OAUTH_CLIENT_ID": "client-1",
            "JIRA_OAUTH_CLIENT_SECRET": "ATOA-secret",  # pragma: allowlist secret
            "JIRA_ATST_TOKEN": "ATST-token",  # pragma: allowlist secret
            "JIRA_PROJECT_KEY": "TEST",
        }
        settings = _jira_settings(env)
        assert jira_availability(settings) == (True, "")
        assert jira_unavailable_reason(settings) == "" and settings.jira_enabled is True

        without = {k: v for k, v in env.items() if k != "ATLASSIAN_OAUTH_CLOUD_ID"}
        without["JIRA_SITE_URL"] = "https://myorg.atlassian.net"
        unavail = _jira_settings(without)
        available, detail = jira_availability(unavail)
        assert available is False and "atlassian_oauth_cloud_id is unset" in detail
        assert jira_unavailable_reason(unavail)

    def test_the_feature_switch_is_not_a_connection_fact(self) -> None:
        settings = _jira_settings(
            {
                "JIRA_AUTH_MODE": "pat",
                "JIRA_SERVER_URL": "https://jira.example.com",
                "JIRA_PAT": "p",
                "JIRA_PROJECT_KEY": "TEST",
                "ENABLE_JIRA": "false",
            }
        )
        assert jira_availability(settings) == (
            True,
            "",
        ) and "ENABLE_JIRA" in jira_unavailable_reason(settings)

    def test_site_warnings_fire_once_per_distinct_bad_value(self, monkeypatch) -> None:
        monkeypatch.setattr(jira_module, "_site_warned_for", "")
        settings = _jira_settings(
            {
                **_OAUTH_CREDS,
                "JIRA_AUTH_MODE": "oauth",
                "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-1",
            }
        )
        bad = settings.model_copy(update={"jira_site_url": "not-a-url"})
        other_bad = settings.model_copy(update={"jira_site_url": "also-not-a-url"})
        good = bad.model_copy(update={"jira_site_url": "https://myorg.atlassian.net"})
        with patch.object(jira_module.logger, "warning") as warn:
            for _ in range(5):
                assert jira_availability(settings) == (True, "")
            assert warn.call_count == 1
            for _ in range(2):
                assert jira_availability(bad) == (True, "")
            assert warn.call_count == 2
            assert jira_availability(other_bad) == (True, "")
            assert warn.call_count == 3
            assert jira_availability(good) == (True, "")
            assert jira_availability(bad) == (True, "")
            assert warn.call_count == 4
