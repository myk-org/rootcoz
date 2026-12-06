"""Tests for admin token usage API endpoints."""

import asyncio
import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import storage
from rootcoz.config import clear_settings_cache


@pytest.fixture
def _init_db(temp_db_path):
    """Initialize database with test path."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield


@pytest.fixture
def client(_init_db, temp_db_path):
    """Create a test client with admin key configured."""
    with patch.dict(
        os.environ,
        {
            "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
            "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
            "SECURE_COOKIES": "false",
            "DB_PATH": str(temp_db_path),
            "REQUIRE_APPROVAL": "false",
        },
    ):
        clear_settings_cache()
        with patch.object(storage, "DB_PATH", temp_db_path):
            from rootcoz.main import app

            with TestClient(app) as c:
                yield c
        clear_settings_cache()


def _admin_login(
    client,
    username="admin",
    api_key="test-admin-key-16chars",  # pragma: allowlist secret
):
    """Helper to login as admin and return cookies."""
    resp = client.post(
        "/api/auth/login", json={"username": username, "api_key": api_key}
    )
    assert resp.status_code == 200
    return resp.cookies


def _insert_test_records(client):
    """Insert token usage records via storage layer."""

    async def _insert():
        await storage.record_token_usage(
            job_id="job-1",
            ai_provider="claude",
            ai_model="opus-4",
            call_type="analysis",
            input_tokens=100,
            output_tokens=50,
            cost_usd=0.05,
            duration_ms=1000,
        )
        await storage.record_token_usage(
            job_id="job-2",
            ai_provider="gemini",
            ai_model="2.5-pro",
            call_type="peer_review",
            input_tokens=200,
            output_tokens=80,
            cost_usd=0.03,
            duration_ms=800,
        )

    asyncio.run(_insert())


class TestGetTokenUsageEndpoint:
    def test_returns_data_for_admin(self, client) -> None:
        """Admin users can access token usage."""
        cookies = _admin_login(client)
        _insert_test_records(client)
        resp = client.get("/api/admin/token-usage", cookies=cookies)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_calls"] == 2
        assert data["total_input_tokens"] == 300

    def test_403_for_non_admin(self, client) -> None:
        """Non-admin users get 403."""
        # Make a request without admin cookies
        resp = client.get("/api/admin/token-usage")
        assert resp.status_code == 403

    def test_filter_by_provider(self, client) -> None:
        """Provider filter works."""
        cookies = _admin_login(client)
        _insert_test_records(client)
        resp = client.get(
            "/api/admin/token-usage",
            params={"ai_provider": "claude"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_calls"] == 1

    def test_group_by_provider(self, client) -> None:
        """Group by parameter works."""
        cookies = _admin_login(client)
        _insert_test_records(client)
        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "provider"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["breakdown"]) == 2

    def test_empty_db_returns_zeros(self, client) -> None:
        """Empty database returns zero totals."""
        cookies = _admin_login(client)
        resp = client.get("/api/admin/token-usage", cookies=cookies)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_calls"] == 0

    def test_invalid_group_by_returns_422(self, client) -> None:
        """Invalid group_by value returns 422."""
        cookies = _admin_login(client)
        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "invalid_field"},
            cookies=cookies,
        )
        assert resp.status_code == 422
        assert "Invalid group_by" in resp.json()["detail"]


class TestGetTokenUsageSummaryEndpoint:
    def test_returns_dashboard_data_for_admin(self, client) -> None:
        """Admin users can access dashboard summary."""
        cookies = _admin_login(client)
        _insert_test_records(client)
        resp = client.get("/api/admin/token-usage/summary", cookies=cookies)
        assert resp.status_code == 200
        data = resp.json()
        assert "today" in data
        assert "this_week" in data
        assert "this_month" in data
        assert "top_models" in data
        assert "top_jobs" in data

    def test_403_for_non_admin(self, client) -> None:
        """Non-admin users get 403."""
        resp = client.get("/api/admin/token-usage/summary")
        assert resp.status_code == 403


class TestGetTokenUsageForJobEndpoint:
    def test_returns_records_for_job(self, client) -> None:
        """Returns records for a specific job."""
        cookies = _admin_login(client)
        _insert_test_records(client)
        resp = client.get("/api/admin/token-usage/job-1", cookies=cookies)
        assert resp.status_code == 200
        data = resp.json()
        assert data["job_id"] == "job-1"
        assert len(data["records"]) == 1
        assert data["records"][0]["ai_provider"] == "claude"

    def test_404_for_no_records(self, client) -> None:
        """Returns 404 when no records exist for job."""
        cookies = _admin_login(client)
        resp = client.get("/api/admin/token-usage/nonexistent", cookies=cookies)
        assert resp.status_code == 404
        assert "No token usage records" in resp.json()["detail"]

    def test_403_for_non_admin(self, client) -> None:
        """Non-admin users get 403."""
        resp = client.get("/api/admin/token-usage/job-1")
        assert resp.status_code == 403


def _register_and_login(client, username: str, role: str = "viewer"):
    """Register a user, set their role via storage, and return login cookies."""
    reg = client.post("/api/auth/register", json={"username": username})
    assert reg.status_code == 200
    api_key = reg.json()["api_key"]
    if role != "reviewer":
        asyncio.run(storage.change_user_role(username, role))
    login = client.post(
        "/api/auth/login", json={"username": username, "api_key": api_key}
    )
    assert login.status_code == 200
    cookies = dict(login.cookies)
    client.cookies.clear()
    return cookies


async def _seed_result(
    job_id: str, job_name: str, build_number: int = 0, build_id: str = ""
) -> None:
    """Insert a minimal results row so LEFT JOIN results metadata is testable."""
    await storage.save_result(
        job_id=job_id,
        status="completed",
        result={
            "job_name": job_name,
            "build_number": build_number,
            "build_id": build_id,
            "failures": [],
        },
    )


class TestTokenUsageEnhancements:
    def test_admin_filter_and_group_by_credential_source_and_user_drilldown(
        self, client
    ) -> None:
        cookies = _admin_login(client)

        async def _seed():
            await storage.record_token_usage(
                job_id="j-srv",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="primary",
                input_tokens=100,
                output_tokens=50,
                cost_usd=0.40,
                credential_source="server",
                username="alice",
            )
            await storage.record_token_usage(
                job_id="j-alice",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="chat",
                input_tokens=200,
                output_tokens=100,
                cost_usd=0.30,
                credential_source="user",
                username="Alice",
            )
            await storage.record_token_usage(
                job_id="j-bob",
                ai_provider="gemini",
                ai_model="2.5-pro",
                call_type="primary",
                input_tokens=150,
                output_tokens=50,
                cost_usd=0.20,
                credential_source="user",
                username="bob",
            )
            await storage.record_token_usage(
                job_id="j-legacy",
                ai_provider="gemini",
                ai_model="2.5-pro",
                call_type="primary",
                input_tokens=50,
                output_tokens=50,
                cost_usd=0.10,
                credential_source="user",
                username="",
            )
            await storage.record_token_usage(
                job_id="j-unk",
                ai_provider="openai",
                ai_model="gpt-4o",
                call_type="primary",
                input_tokens=50,
                output_tokens=20,
                cost_usd=0.05,
                credential_source="unknown",
                username="",
            )

        asyncio.run(_seed())

        # group_by=credential_source
        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "credential_source"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        groups = {row["group_key"]: row for row in resp.json()["breakdown"]}
        assert set(groups.keys()) == {"server", "user", "unknown"}
        assert groups["server"]["call_count"] == 1
        assert groups["user"]["call_count"] == 3
        assert groups["unknown"]["call_count"] == 1

        # credential_source=server
        resp = client.get(
            "/api/admin/token-usage",
            params={"credential_source": "server"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.json()["total_calls"] == 1
        assert resp.json()["total_cost_usd"] == pytest.approx(0.40)

        # credential_source=user + group_by=user
        resp = client.get(
            "/api/admin/token-usage",
            params={"credential_source": "user", "group_by": "user"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        user_groups = {row["group_key"]: row for row in resp.json()["breakdown"]}
        assert set(user_groups.keys()) == {"alice", "bob", "(unattributed)"}
        assert user_groups["alice"]["call_count"] == 1

        # per-user drill-down (case-insensitive username normalized)
        resp = client.get(
            "/api/admin/token-usage",
            params={"credential_source": "user", "username": "ALICE"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.json()["total_calls"] == 1
        assert resp.json()["total_cost_usd"] == pytest.approx(0.30)

        # blank credential_source normalizes to unfiltered at FastAPI boundary
        resp = client.get(
            "/api/admin/token-usage",
            params={"credential_source": "   "},
            cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.json()["total_calls"] == 5

        # invalid credential_source -> 422
        resp = client.get(
            "/api/admin/token-usage",
            params={"credential_source": "bogus"},
            cookies=cookies,
        )
        assert resp.status_code == 422

        # summary endpoint respects credential_source and validates invalid values
        resp = client.get(
            "/api/admin/token-usage/summary",
            params={"credential_source": "server"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.json()["today"]["calls"] == 1
        assert "cache_hit_pct" in resp.json()["today"]

        resp = client.get(
            "/api/admin/token-usage/summary",
            params={"credential_source": "bogus"},
            cookies=cookies,
        )
        assert resp.status_code == 422

    def test_search_with_date_and_group_by_day_and_job_no_ambiguous_columns(
        self, client
    ) -> None:
        cookies = _admin_login(client)

        async def _seed():
            await _seed_result("job-alpha", "team_alpha_e2e", build_number=42)
            await _seed_result("job-other", "teamXalpha_e2e", build_id="192837465")
            await storage.record_token_usage(
                job_id="job-alpha",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="primary",
                input_tokens=100,
                output_tokens=50,
                cost_usd=0.10,
                credential_source="server",
            )
            await storage.record_token_usage(
                job_id="job-other",
                ai_provider="gemini",
                ai_model="2.5-pro",
                call_type="primary",
                input_tokens=100,
                output_tokens=50,
                cost_usd=0.20,
                credential_source="server",
            )
            await storage.record_token_usage(
                job_id="job-deleted",
                ai_provider="claude",
                ai_model="opus",
                call_type="primary",
                input_tokens=50,
                output_tokens=20,
                cost_usd=0.05,
                credential_source="server",
            )

        asyncio.run(_seed())

        # Combine search + start_date + end_date + group_by=day (no ambiguous column error)
        resp = client.get(
            "/api/admin/token-usage",
            params={
                "search": "team_alpha",
                "start_date": "2000-01-01",
                "end_date": "2099-12-31",
                "group_by": "day",
            },
            cookies=cookies,
        )
        assert resp.status_code == 200
        # LIKE-escaped '_' matches team_alpha_e2e ONLY, not teamXalpha_e2e
        assert resp.json()["total_calls"] == 1
        assert len(resp.json()["breakdown"]) == 1

        # LIKE-escaped '%' matches nothing
        resp = client.get(
            "/api/admin/token-usage",
            params={"search": "%"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.json()["total_calls"] == 0

        # group_by=job returns joined job metadata & safe defaults for deleted job
        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "job"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        by_job = {row["group_key"]: row for row in resp.json()["breakdown"]}
        assert by_job["job-alpha"]["job_name"] == "team_alpha_e2e"
        assert by_job["job-alpha"]["build_number"] == 42
        assert by_job["job-alpha"]["build_id"] == ""
        assert by_job["job-other"]["job_name"] == "teamXalpha_e2e"
        assert by_job["job-other"]["build_id"] == "192837465"
        assert by_job["job-deleted"]["job_name"] == ""
        assert by_job["job-deleted"]["build_number"] == 0
        assert by_job["job-deleted"]["build_id"] == ""

        # dashboard summary top_jobs also carries joined metadata, cache_hit_pct, share_pct
        summary_resp = client.get("/api/admin/token-usage/summary", cookies=cookies)
        assert summary_resp.status_code == 200
        top_by_id = {j["job_id"]: j for j in summary_resp.json()["top_jobs"]}
        assert top_by_id["job-alpha"]["job_name"] == "team_alpha_e2e"
        assert top_by_id["job-alpha"]["build_number"] == 42
        assert "cache_hit_pct" in top_by_id["job-alpha"]
        assert "share_pct" in top_by_id["job-alpha"]
        assert top_by_id["job-other"]["share_pct"] == pytest.approx(57.1)

    def test_high_spend_partially_priced_job_ranks_in_top_5(self, client) -> None:
        """Partially priced jobs with high recorded spend stay in Top 5 Jobs."""
        cookies = _admin_login(client)

        async def _seed():
            for i in range(5):
                await storage.record_token_usage(
                    job_id=f"cheap-{i}",
                    ai_provider="claude",
                    ai_model="sonnet",
                    call_type="primary",
                    input_tokens=100,
                    output_tokens=50,
                    cost_usd=0.10,
                    credential_source="server",
                )
            # High-spend job with 1 priced ($5.00) + 1 unpriced (None) call
            await storage.record_token_usage(
                job_id="expensive-partial",
                ai_provider="claude",
                ai_model="opus",
                call_type="primary",
                input_tokens=500,
                output_tokens=200,
                cost_usd=5.00,
                credential_source="server",
            )
            await storage.record_token_usage(
                job_id="expensive-partial",
                ai_provider="custom",
                ai_model="unpriced",
                call_type="peer",
                input_tokens=100,
                output_tokens=50,
                cost_usd=None,
                credential_source="server",
            )

        asyncio.run(_seed())

        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "job", "limit": 5, "credential_source": "server"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        top_ids = [r["group_key"] for r in resp.json()["breakdown"]]
        assert top_ids[0] == "expensive-partial"

    def test_job_detail_endpoints_honor_search_and_date_filters(self, client) -> None:
        """Per-job admin and user endpoints filter records by search and date window."""
        admin_cookies = _admin_login(client)
        alice_cookies = _register_and_login(client, "alice", role="viewer")

        async def _seed():
            await storage.record_token_usage(
                job_id="job-multi",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="primary",
                input_tokens=100,
                output_tokens=50,
                cost_usd=0.10,
                credential_source="user",
                username="alice",
            )
            await storage.record_token_usage(
                job_id="job-multi",
                ai_provider="gemini",
                ai_model="2.5-pro",
                call_type="peer",
                input_tokens=200,
                output_tokens=80,
                cost_usd=0.20,
                credential_source="user",
                username="alice",
            )

        asyncio.run(_seed())

        admin_res = client.get(
            "/api/admin/token-usage/job-multi",
            params={"search": "claude", "start_date": "2000-01-01"},
            cookies=admin_cookies,
        )
        assert admin_res.status_code == 200
        assert len(admin_res.json()["records"]) == 1
        assert admin_res.json()["records"][0]["ai_provider"] == "claude"

        user_res = client.get(
            "/api/user/token-usage/job-multi",
            params={"search": "gemini", "end_date": "2099-12-31"},
            cookies=alice_cookies,
        )
        assert user_res.status_code == 200
        assert len(user_res.json()["records"]) == 1
        assert user_res.json()["records"][0]["ai_provider"] == "gemini"

    def test_limit_caps_breakdown_while_totals_and_share_reflect_full_window(
        self, client
    ) -> None:
        cookies = _admin_login(client)

        async def _seed():
            for i in range(8):
                await storage.record_token_usage(
                    job_id=f"job-{i}",
                    ai_provider="claude",
                    ai_model="sonnet",
                    call_type="primary",
                    input_tokens=100,
                    output_tokens=50,
                    cost_usd=0.10 * (i + 1),
                    credential_source="server",
                )

        asyncio.run(_seed())

        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "job", "limit": 5},
            cookies=cookies,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_calls"] == 8
        assert len(data["breakdown"]) == 5
        total_share = sum(row["share_pct"] for row in data["breakdown"])
        assert total_share < 100.0

    def test_cache_hit_pct_and_share_pct_cost_and_zero_cost_fallback(
        self, client
    ) -> None:
        cookies = _admin_login(client)

        # Case 1: priced calls (cost-based share_pct) + cache hit %
        async def _seed_priced():
            await storage.record_token_usage(
                job_id="j1",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="primary",
                input_tokens=200,
                output_tokens=100,
                cache_read_tokens=800,
                cache_write_tokens=50,
                cost_usd=0.75,
                credential_source="server",
            )
            await storage.record_token_usage(
                job_id="j2",
                ai_provider="gemini",
                ai_model="2.5-pro",
                call_type="primary",
                input_tokens=500,
                output_tokens=100,
                cache_read_tokens=0,
                cache_write_tokens=0,
                cost_usd=0.25,
                credential_source="server",
            )

        asyncio.run(_seed_priced())

        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "provider", "credential_source": "server"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        data = resp.json()
        # total_cache_hit_pct = 800 / (200 + 500 + 800) = 53.3%
        assert data["total_cache_hit_pct"] == pytest.approx(53.3)
        by_prov = {r["group_key"]: r for r in data["breakdown"]}
        assert by_prov["claude"]["cache_hit_pct"] == pytest.approx(80.0)
        assert by_prov["claude"]["share_pct"] == pytest.approx(75.0)
        assert by_prov["gemini"]["cache_hit_pct"] == pytest.approx(0.0)
        assert by_prov["gemini"]["share_pct"] == pytest.approx(25.0)

        # Case 2: $0.00 / unpriced calls fall back to 4-component token share
        async def _seed_free():
            await storage.record_token_usage(
                job_id="j3",
                ai_provider="free-a",
                ai_model="m1",
                call_type="primary",
                input_tokens=300,
                output_tokens=100,
                cache_read_tokens=200,
                cache_write_tokens=150,
                cost_usd=0.0,
                credential_source="user",
                username="alice",
            )
            await storage.record_token_usage(
                job_id="j4",
                ai_provider="free-b",
                ai_model="m2",
                call_type="primary",
                input_tokens=150,
                output_tokens=50,
                cache_read_tokens=50,
                cache_write_tokens=0,
                cost_usd=None,
                credential_source="user",
                username="alice",
            )

        asyncio.run(_seed_free())

        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "provider", "credential_source": "user"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        by_free = {r["group_key"]: r for r in resp.json()["breakdown"]}
        # free-a = 750 tokens, free-b = 250 tokens -> 75.0% and 25.0%
        assert by_free["free-a"]["share_pct"] == pytest.approx(75.0)
        assert by_free["free-b"]["share_pct"] == pytest.approx(25.0)

    def test_user_token_usage_scoped_to_caller_non_server_only(self, client) -> None:
        alice_cookies = _register_and_login(client, "alice", role="viewer")
        _register_and_login(client, "bob", role="viewer")

        async def _seed():
            await storage.record_token_usage(
                job_id="job-alice-user",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="chat",
                input_tokens=100,
                output_tokens=50,
                cache_read_tokens=100,
                cost_usd=0.12,
                credential_source="user",
                username="alice",
            )
            await storage.record_token_usage(
                job_id="job-alice-server",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="primary",
                input_tokens=500,
                output_tokens=200,
                cost_usd=0.80,
                credential_source="server",
                username="alice",
            )
            await storage.record_token_usage(
                job_id="job-bob-user",
                ai_provider="gemini",
                ai_model="2.5-pro",
                call_type="primary",
                input_tokens=300,
                output_tokens=100,
                cost_usd=0.50,
                credential_source="user",
                username="bob",
            )
            await storage.record_token_usage(
                job_id="job-anon-user",
                ai_provider="openai",
                ai_model="gpt-4o",
                call_type="primary",
                input_tokens=100,
                output_tokens=50,
                cost_usd=0.25,
                credential_source="user",
                username="",
            )

        asyncio.run(_seed())

        # Anonymous -> 401
        assert client.get("/api/user/token-usage").status_code == 401
        assert client.get("/api/user/token-usage/job-alice-user").status_code == 401

        # Alice (viewer) sees ONLY alice's credential_source='user' row
        resp = client.get(
            "/api/user/token-usage",
            params={"group_by": "model"},
            cookies=alice_cookies,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_calls"] == 1
        assert data["total_cost_usd"] == pytest.approx(0.12)
        assert data["total_cache_hit_pct"] == pytest.approx(50.0)

        # User endpoint rejects admin-only group_by values
        for forbidden_group in ("credential_source", "user"):
            bad = client.get(
                "/api/user/token-usage",
                params={"group_by": forbidden_group},
                cookies=alice_cookies,
            )
            assert bad.status_code == 422

        # Per-job endpoint returns 200 for alice's user job, 404 for server-only or bob's job
        ok_job = client.get(
            "/api/user/token-usage/job-alice-user", cookies=alice_cookies
        )
        assert ok_job.status_code == 200
        assert len(ok_job.json()["records"]) == 1
        assert (
            client.get(
                "/api/user/token-usage/job-alice-server", cookies=alice_cookies
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/user/token-usage/job-bob-user", cookies=alice_cookies
            ).status_code
            == 404
        )

    def test_delete_user_clears_token_usage_username_preserves_admin_totals(
        self, client
    ) -> None:
        admin_cookies = _admin_login(client)
        _register_and_login(client, "alice", role="viewer")

        async def _seed():
            await storage.record_token_usage(
                job_id="job-mixed",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="chat",
                input_tokens=100,
                output_tokens=50,
                cost_usd=0.25,
                credential_source="user",
                username="Alice",
            )
            await storage.record_token_usage(
                job_id="job-mixed",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="primary",
                input_tokens=200,
                output_tokens=100,
                cost_usd=0.50,
                credential_source="server",
                username="Alice",
            )

        asyncio.run(_seed())

        # Scoped admin per-job endpoint filters by credential_source + username
        scoped_resp = client.get(
            "/api/admin/token-usage/job-mixed",
            params={"credential_source": "user", "username": "alice"},
            cookies=admin_cookies,
        )
        assert scoped_resp.status_code == 200
        assert len(scoped_resp.json()["records"]) == 1
        assert scoped_resp.json()["records"][0]["credential_source"] == "user"
        assert scoped_resp.json()["records"][0]["username"] == "alice"

        bad_scope = client.get(
            "/api/admin/token-usage/job-mixed",
            params={"credential_source": "invalid"},
            cookies=admin_cookies,
        )
        assert bad_scope.status_code == 422

        # Storage fail-closed checks on empty username / credential_source
        assert (
            asyncio.run(storage.get_token_usage_summary(username=""))["total_calls"]
            == 0
        )
        assert (
            asyncio.run(storage.get_token_usage_summary(credential_source=""))[
                "total_calls"
            ]
            == 0
        )
        assert (
            asyncio.run(storage.get_token_usage_for_job("job-mixed", username="")) == []
        )

        # Delete alice -> scrubs username & user_id while keeping admin totals
        old_alice_row = asyncio.run(storage.get_user_by_username("alice"))
        assert old_alice_row is not None
        old_alice_id = int(old_alice_row["id"])
        assert asyncio.run(storage.delete_user("alice")) is True

        admin_totals = client.get(
            "/api/admin/token-usage", cookies=admin_cookies
        ).json()
        assert admin_totals["total_calls"] == 2
        assert admin_totals["total_cost_usd"] == pytest.approx(0.75)

        # Re-registered alice does NOT inherit deleted alice's usage — even when an
        # in-flight AI task from deleted alice finishes and writes AFTER re-registration!
        new_alice_cookies = _register_and_login(client, "alice", role="viewer")
        asyncio.run(
            storage.record_token_usage(
                job_id="job-late-inflight",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="primary",
                input_tokens=150,
                output_tokens=50,
                cost_usd=0.35,
                credential_source="user",
                username="alice",
                user_id=old_alice_id,
            )
        )
        user_totals = client.get(
            "/api/user/token-usage", cookies=new_alice_cookies
        ).json()
        assert user_totals["total_calls"] == 0
        assert (
            client.get(
                "/api/user/token-usage/job-late-inflight", cookies=new_alice_cookies
            ).status_code
            == 404
        )
        # Admin totals retain the late row (as unattributed, never attributed to new alice)
        admin_after = client.get("/api/admin/token-usage", cookies=admin_cookies).json()
        assert admin_after["total_calls"] == 3
        assert admin_after["total_cost_usd"] == pytest.approx(1.10)

    def test_mismatched_username_and_user_id_drops_attribution(self, client) -> None:
        """record_token_usage never attributes a row when username and user_id disagree."""
        alice_cookies = _register_and_login(client, "alice", role="viewer")
        bob_cookies = _register_and_login(client, "bob", role="viewer")
        bob_row = asyncio.run(storage.get_user_by_username("bob"))
        assert bob_row is not None
        bob_id = int(bob_row["id"])

        asyncio.run(
            storage.record_token_usage(
                job_id="job-mismatch",
                ai_provider="claude",
                ai_model="sonnet",
                call_type="primary",
                input_tokens=100,
                output_tokens=50,
                cost_usd=0.20,
                credential_source="user",
                username="alice",
                user_id=bob_id,
            )
        )

        assert (
            client.get("/api/user/token-usage", cookies=alice_cookies).json()[
                "total_calls"
            ]
            == 0
        )
        assert (
            client.get("/api/user/token-usage", cookies=bob_cookies).json()[
                "total_calls"
            ]
            == 0
        )

    def test_claiming_submitted_job_preserves_submitter_id_and_records_analyzer_id(
        self, client
    ) -> None:
        """Claiming another user's submitted job never overwrites submitted_by_user_id."""
        _register_and_login(client, "alice", role="operator")
        _register_and_login(client, "bob", role="operator")
        alice_row = asyncio.run(storage.get_user_by_username("alice"))
        bob_row = asyncio.run(storage.get_user_by_username("bob"))
        assert alice_row is not None and bob_row is not None
        alice_id = int(alice_row["id"])
        bob_id = int(bob_row["id"])

        async def _run():
            from unittest.mock import AsyncMock

            from rootcoz import main as main_mod
            from rootcoz.config import get_settings
            from rootcoz.models import UnifiedAnalyzeRequest

            body = UnifiedAnalyzeRequest(
                type="raw",
                name="claim-job",
                failures=[{"test_name": "t1", "error": "boom"}],
            )
            merged = get_settings()
            # Alice ingests (submit only)
            with patch.object(
                main_mod, "_process_ci_source_analysis", new_callable=AsyncMock
            ):
                submitted = await main_mod._enqueue_ci_source_analysis(
                    body=body,
                    merged=merged,
                    resolved_peers=None,
                    display_name="claim-job",
                    analysis_type="raw",
                    base_url="http://test",
                    username="alice",
                    ingest_only=True,
                )
            job_id = submitted["job_id"]
            # Bob claims the submitted job for analysis
            with (
                patch.object(
                    main_mod,
                    "_resolve_ai_config_allow_defer",
                    new_callable=AsyncMock,
                    return_value=("claude", "sonnet"),
                ),
                patch.object(
                    main_mod, "_process_ci_source_analysis", new_callable=AsyncMock
                ),
            ):
                await main_mod._enqueue_ci_source_analysis(
                    body=body,
                    merged=merged,
                    resolved_peers=None,
                    display_name="claim-job",
                    analysis_type="raw",
                    base_url="http://test",
                    username="bob",
                    existing_job_id=job_id,
                    ingest_only=False,
                )
            stored = await storage.get_result(job_id, strip_sensitive=False)
            assert stored is not None
            result = stored["result"]
            params = result["request_params"]
            assert params["submitted_by"] == "alice"
            assert params["submitted_by_user_id"] == alice_id
            assert result["analyzed_by"] == "bob"
            assert params["analyzed_by_user_id"] == bob_id

        asyncio.run(_run())
