"""Tests for admin and user token usage API endpoints."""

import asyncio
import os
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import storage
from rootcoz.config import clear_settings_cache


@pytest.fixture
def _init_db(temp_db_path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield


@pytest.fixture
def client(_init_db, temp_db_path):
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
    resp = client.post(
        "/api/auth/login", json={"username": username, "api_key": api_key}
    )
    assert resp.status_code == 200
    return resp.cookies


def _register_and_login(client, username: str, role: str = "viewer"):
    reg = client.post("/api/auth/register", json={"username": username})
    assert reg.status_code == 200
    if role != "reviewer":
        asyncio.run(storage.change_user_role(username, role))
    login = client.post(
        "/api/auth/login", json={"username": username, "api_key": reg.json()["api_key"]}
    )
    assert login.status_code == 200
    cookies = dict(login.cookies)
    client.cookies.clear()
    return cookies


def _u(
    job_id: str,
    *,
    ai_provider: str = "claude",
    ai_model: str = "sonnet",
    call_type: str = "primary",
    input_tokens: int = 100,
    output_tokens: int = 50,
    cost_usd: float | None = 0.10,
    credential_source: str = "server",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "ai_provider": ai_provider,
        "ai_model": ai_model,
        "call_type": call_type,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
        "credential_source": credential_source,
        **extra,
    }


def _seed(*rows: dict[str, Any], results: tuple[dict[str, Any], ...] = ()) -> None:
    async def _run():
        for res in results:
            await storage.save_result(
                job_id=res["job_id"],
                status="completed",
                result={
                    "job_name": res["job_name"],
                    "build_number": res.get("build_number", 0),
                    "build_id": res.get("build_id", ""),
                    "failures": [],
                },
            )
        for row in rows:
            await storage.record_token_usage(**row)

    asyncio.run(_run())


_BASIC_ROWS = (
    _u(
        "job-1",
        ai_model="opus-4",
        call_type="analysis",
        cost_usd=0.05,
        duration_ms=1000,
    ),
    _u(
        "job-2",
        ai_provider="gemini",
        ai_model="2.5-pro",
        call_type="peer_review",
        input_tokens=200,
        output_tokens=80,
        cost_usd=0.03,
        duration_ms=800,
    ),
)


class TestAdminTokenUsageCore:
    @pytest.mark.parametrize(
        "path",
        [
            "/api/admin/token-usage",
            "/api/admin/token-usage/summary",
            "/api/admin/token-usage/job-1",
        ],
    )
    def test_403_for_non_admin(self, client, path: str) -> None:
        assert client.get(path).status_code == 403

    def test_usage_totals_empty_filters_grouping_and_invalid_group(
        self, client
    ) -> None:
        cookies = _admin_login(client)
        assert (
            client.get("/api/admin/token-usage", cookies=cookies).json()["total_calls"]
            == 0
        )

        bad = client.get(
            "/api/admin/token-usage",
            params={"group_by": "invalid_field"},
            cookies=cookies,
        )
        assert bad.status_code == 422 and "Invalid group_by" in bad.json()["detail"]

        _seed(*_BASIC_ROWS)
        data = client.get("/api/admin/token-usage", cookies=cookies).json()
        assert data["total_calls"] == 2 and data["total_input_tokens"] == 300

        filtered = client.get(
            "/api/admin/token-usage", params={"ai_provider": "claude"}, cookies=cookies
        ).json()
        assert filtered["total_calls"] == 1

        grouped = client.get(
            "/api/admin/token-usage", params={"group_by": "provider"}, cookies=cookies
        ).json()
        assert len(grouped["breakdown"]) == 2

    def test_summary_returns_dashboard_data_for_admin(self, client) -> None:
        cookies = _admin_login(client)
        _seed(*_BASIC_ROWS)
        resp = client.get("/api/admin/token-usage/summary", cookies=cookies)
        assert resp.status_code == 200
        data = resp.json()
        assert {"today", "this_week", "this_month", "top_models", "top_jobs"} <= set(
            data
        )

    def test_job_endpoint_returns_records_and_404_when_missing(self, client) -> None:
        cookies = _admin_login(client)
        missing = client.get("/api/admin/token-usage/nonexistent", cookies=cookies)
        assert (
            missing.status_code == 404
            and "No token usage records" in missing.json()["detail"]
        )

        _seed(*_BASIC_ROWS)
        resp = client.get("/api/admin/token-usage/job-1", cookies=cookies)
        assert resp.status_code == 200
        data = resp.json()
        assert data["job_id"] == "job-1" and len(data["records"]) == 1
        assert data["records"][0]["ai_provider"] == "claude"


class TestTokenUsageEnhancements:
    def test_admin_filter_and_group_by_credential_source_and_user_drilldown(
        self, client
    ) -> None:
        cookies = _admin_login(client)
        _seed(
            _u("j-srv", cost_usd=0.40, credential_source="server", username="alice"),
            _u(
                "j-alice",
                call_type="chat",
                input_tokens=200,
                output_tokens=100,
                cost_usd=0.30,
                credential_source="user",
                username="Alice",
            ),
            _u(
                "j-bob",
                ai_provider="gemini",
                ai_model="2.5-pro",
                input_tokens=150,
                cost_usd=0.20,
                credential_source="user",
                username="bob",
            ),
            _u(
                "j-legacy",
                ai_provider="gemini",
                ai_model="2.5-pro",
                input_tokens=50,
                cost_usd=0.10,
                credential_source="user",
                username="",
            ),
            _u(
                "j-unk",
                ai_provider="openai",
                ai_model="gpt-4o",
                input_tokens=50,
                output_tokens=20,
                cost_usd=0.05,
                credential_source="unknown",
                username="",
            ),
        )

        groups = {
            r["group_key"]: r
            for r in client.get(
                "/api/admin/token-usage",
                params={"group_by": "credential_source"},
                cookies=cookies,
            ).json()["breakdown"]
        }
        assert set(groups) == {"server", "user", "unknown"}
        assert (
            groups["server"]["call_count"],
            groups["user"]["call_count"],
            groups["unknown"]["call_count"],
        ) == (1, 3, 1)

        srv = client.get(
            "/api/admin/token-usage",
            params={"credential_source": "server"},
            cookies=cookies,
        ).json()
        assert srv["total_calls"] == 1 and srv["total_cost_usd"] == pytest.approx(0.40)

        user_groups = {
            r["group_key"]: r
            for r in client.get(
                "/api/admin/token-usage",
                params={"credential_source": "user", "group_by": "user"},
                cookies=cookies,
            ).json()["breakdown"]
        }
        assert (
            set(user_groups) == {"alice", "bob", "(unattributed)"}
            and user_groups["alice"]["call_count"] == 1
        )

        drill = client.get(
            "/api/admin/token-usage",
            params={"credential_source": "user", "username": "ALICE"},
            cookies=cookies,
        ).json()
        assert drill["total_calls"] == 1 and drill["total_cost_usd"] == pytest.approx(
            0.30
        )

        assert (
            client.get(
                "/api/admin/token-usage",
                params={"credential_source": "   "},
                cookies=cookies,
            ).json()["total_calls"]
            == 5
        )
        assert (
            client.get(
                "/api/admin/token-usage",
                params={"credential_source": "bogus"},
                cookies=cookies,
            ).status_code
            == 422
        )

        summary = client.get(
            "/api/admin/token-usage/summary",
            params={"credential_source": "server"},
            cookies=cookies,
        )
        assert summary.status_code == 200 and summary.json()["today"]["calls"] == 1
        assert "cache_hit_pct" in summary.json()["today"]
        assert (
            client.get(
                "/api/admin/token-usage/summary",
                params={"credential_source": "bogus"},
                cookies=cookies,
            ).status_code
            == 422
        )

    def test_search_with_date_and_group_by_day_and_job_no_ambiguous_columns(
        self, client
    ) -> None:
        cookies = _admin_login(client)
        _seed(
            _u("job-alpha", cost_usd=0.10),
            _u("job-other", ai_provider="gemini", ai_model="2.5-pro", cost_usd=0.20),
            _u(
                "job-deleted",
                ai_model="opus",
                input_tokens=50,
                output_tokens=20,
                cost_usd=0.05,
            ),
            results=(
                {
                    "job_id": "job-alpha",
                    "job_name": "team_alpha_e2e",
                    "build_number": 42,
                },
                {
                    "job_id": "job-other",
                    "job_name": "teamXalpha_e2e",
                    "build_id": "192837465",
                },
            ),
        )

        # LIKE-escaped '_' matches team_alpha_e2e ONLY, not teamXalpha_e2e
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
        assert (
            resp.status_code == 200
            and resp.json()["total_calls"] == 1
            and len(resp.json()["breakdown"]) == 1
        )
        assert (
            client.get(
                "/api/admin/token-usage", params={"search": "%"}, cookies=cookies
            ).json()["total_calls"]
            == 0
        )

        by_job = {
            r["group_key"]: r
            for r in client.get(
                "/api/admin/token-usage", params={"group_by": "job"}, cookies=cookies
            ).json()["breakdown"]
        }
        assert (
            by_job["job-alpha"]["job_name"],
            by_job["job-alpha"]["build_number"],
            by_job["job-alpha"]["build_id"],
        ) == ("team_alpha_e2e", 42, "")
        assert (by_job["job-other"]["job_name"], by_job["job-other"]["build_id"]) == (
            "teamXalpha_e2e",
            "192837465",
        )
        assert (
            by_job["job-deleted"]["job_name"],
            by_job["job-deleted"]["build_number"],
            by_job["job-deleted"]["build_id"],
        ) == ("", 0, "")

        top_by_id = {
            j["job_id"]: j
            for j in client.get(
                "/api/admin/token-usage/summary", cookies=cookies
            ).json()["top_jobs"]
        }
        assert (
            top_by_id["job-alpha"]["job_name"] == "team_alpha_e2e"
            and top_by_id["job-alpha"]["build_number"] == 42
        )
        assert "cache_hit_pct" in top_by_id["job-alpha"]
        assert top_by_id["job-other"]["share_pct"] == pytest.approx(57.1)

    def test_high_spend_partially_priced_job_ranks_in_top_5(self, client) -> None:
        cookies = _admin_login(client)
        _seed(
            *[_u(f"cheap-{i}") for i in range(5)],
            _u(
                "expensive-partial",
                ai_model="opus",
                input_tokens=500,
                output_tokens=200,
                cost_usd=5.00,
            ),
            _u(
                "expensive-partial",
                ai_provider="custom",
                ai_model="unpriced",
                call_type="peer",
                cost_usd=None,
            ),
        )
        resp = client.get(
            "/api/admin/token-usage",
            params={"group_by": "job", "limit": 5, "credential_source": "server"},
            cookies=cookies,
        )
        assert (
            resp.status_code == 200
            and resp.json()["breakdown"][0]["group_key"] == "expensive-partial"
        )

    def test_job_detail_endpoints_honor_search_and_date_filters(self, client) -> None:
        admin_cookies = _admin_login(client)
        alice_cookies = _register_and_login(client, "alice", role="viewer")
        _seed(
            _u("job-multi", credential_source="user", username="alice"),
            _u(
                "job-multi",
                ai_provider="gemini",
                ai_model="2.5-pro",
                call_type="peer",
                input_tokens=200,
                output_tokens=80,
                cost_usd=0.20,
                credential_source="user",
                username="alice",
            ),
        )
        admin_res = client.get(
            "/api/admin/token-usage/job-multi",
            params={"search": "claude", "start_date": "2000-01-01"},
            cookies=admin_cookies,
        )
        assert admin_res.status_code == 200 and [
            r["ai_provider"] for r in admin_res.json()["records"]
        ] == ["claude"]

        user_res = client.get(
            "/api/user/token-usage/job-multi",
            params={"search": "gemini", "end_date": "2099-12-31"},
            cookies=alice_cookies,
        )
        assert user_res.status_code == 200 and [
            r["ai_provider"] for r in user_res.json()["records"]
        ] == ["gemini"]

    def test_limit_caps_breakdown_while_totals_and_share_reflect_full_window(
        self, client
    ) -> None:
        cookies = _admin_login(client)
        _seed(*[_u(f"job-{i}", cost_usd=0.10 * (i + 1)) for i in range(8)])
        data = client.get(
            "/api/admin/token-usage",
            params={"group_by": "job", "limit": 5},
            cookies=cookies,
        ).json()
        assert data["total_calls"] == 8 and len(data["breakdown"]) == 5
        assert sum(row["share_pct"] for row in data["breakdown"]) < 100.0

    def test_cache_hit_pct_and_share_pct_cost_and_zero_cost_fallback(
        self, client
    ) -> None:
        cookies = _admin_login(client)
        _seed(
            _u(
                "j1",
                input_tokens=200,
                output_tokens=100,
                cache_read_tokens=800,
                cache_write_tokens=50,
                cost_usd=0.75,
            ),
            _u(
                "j2",
                ai_provider="gemini",
                ai_model="2.5-pro",
                input_tokens=500,
                output_tokens=100,
                cache_read_tokens=0,
                cache_write_tokens=0,
                cost_usd=0.25,
            ),
            _u(
                "j3",
                ai_provider="free-a",
                ai_model="m1",
                input_tokens=300,
                output_tokens=100,
                cache_read_tokens=200,
                cache_write_tokens=150,
                cost_usd=0.0,
                credential_source="user",
                username="alice",
            ),
            _u(
                "j4",
                ai_provider="free-b",
                ai_model="m2",
                input_tokens=150,
                output_tokens=50,
                cache_read_tokens=50,
                cache_write_tokens=0,
                cost_usd=None,
                credential_source="user",
                username="alice",
            ),
        )
        priced = client.get(
            "/api/admin/token-usage",
            params={"group_by": "provider", "credential_source": "server"},
            cookies=cookies,
        ).json()
        assert priced["total_cache_hit_pct"] == pytest.approx(53.3)
        by_prov = {r["group_key"]: r for r in priced["breakdown"]}
        assert by_prov["claude"]["cache_hit_pct"] == pytest.approx(80.0) and by_prov[
            "claude"
        ]["share_pct"] == pytest.approx(75.0)
        assert by_prov["gemini"]["cache_hit_pct"] == pytest.approx(0.0) and by_prov[
            "gemini"
        ]["share_pct"] == pytest.approx(25.0)

        by_free = {
            r["group_key"]: r
            for r in client.get(
                "/api/admin/token-usage",
                params={"group_by": "provider", "credential_source": "user"},
                cookies=cookies,
            ).json()["breakdown"]
        }
        assert by_free["free-a"]["share_pct"] == pytest.approx(75.0) and by_free[
            "free-b"
        ]["share_pct"] == pytest.approx(25.0)

    def test_user_token_usage_scoped_to_caller_non_server_only(self, client) -> None:
        alice_cookies = _register_and_login(client, "alice", role="viewer")
        _register_and_login(client, "bob", role="viewer")
        _seed(
            _u(
                "job-alice-user",
                call_type="chat",
                cache_read_tokens=100,
                cost_usd=0.12,
                credential_source="user",
                username="alice",
            ),
            _u(
                "job-alice-server",
                input_tokens=500,
                output_tokens=200,
                cost_usd=0.80,
                credential_source="server",
                username="alice",
            ),
            _u(
                "job-bob-user",
                ai_provider="gemini",
                ai_model="2.5-pro",
                input_tokens=300,
                output_tokens=100,
                cost_usd=0.50,
                credential_source="user",
                username="bob",
            ),
            _u(
                "job-anon-user",
                ai_provider="openai",
                ai_model="gpt-4o",
                cost_usd=0.25,
                credential_source="user",
                username="",
            ),
        )
        assert client.get("/api/user/token-usage").status_code == 401
        assert client.get("/api/user/token-usage/job-alice-user").status_code == 401

        data = client.get(
            "/api/user/token-usage", params={"group_by": "model"}, cookies=alice_cookies
        ).json()
        assert data["total_calls"] == 1 and data["total_cost_usd"] == pytest.approx(
            0.12
        )
        assert data["total_cache_hit_pct"] == pytest.approx(50.0)

        for forbidden_group in ("credential_source", "user"):
            assert (
                client.get(
                    "/api/user/token-usage",
                    params={"group_by": forbidden_group},
                    cookies=alice_cookies,
                ).status_code
                == 422
            )

        ok_job = client.get(
            "/api/user/token-usage/job-alice-user", cookies=alice_cookies
        )
        assert ok_job.status_code == 200 and len(ok_job.json()["records"]) == 1
        for other_job in ("job-alice-server", "job-bob-user"):
            assert (
                client.get(
                    f"/api/user/token-usage/{other_job}", cookies=alice_cookies
                ).status_code
                == 404
            )

    def test_delete_user_clears_token_usage_username_preserves_admin_totals(
        self, client
    ) -> None:
        admin_cookies = _admin_login(client)
        _register_and_login(client, "alice", role="viewer")
        _seed(
            _u(
                "job-mixed",
                call_type="chat",
                cost_usd=0.25,
                credential_source="user",
                username="Alice",
            ),
            _u(
                "job-mixed",
                input_tokens=200,
                output_tokens=100,
                cost_usd=0.50,
                credential_source="server",
                username="Alice",
            ),
        )

        scoped = client.get(
            "/api/admin/token-usage/job-mixed",
            params={"credential_source": "user", "username": "alice"},
            cookies=admin_cookies,
        )
        assert scoped.status_code == 200 and len(scoped.json()["records"]) == 1
        assert (
            scoped.json()["records"][0]["credential_source"] == "user"
            and scoped.json()["records"][0]["username"] == "alice"
        )
        assert (
            client.get(
                "/api/admin/token-usage/job-mixed",
                params={"credential_source": "invalid"},
                cookies=admin_cookies,
            ).status_code
            == 422
        )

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

        old_alice_row = asyncio.run(storage.get_user_by_username("alice"))
        assert old_alice_row is not None
        old_alice_id = int(old_alice_row["id"])
        assert asyncio.run(storage.delete_user("alice")) is True

        admin_totals = client.get(
            "/api/admin/token-usage", cookies=admin_cookies
        ).json()
        assert admin_totals["total_calls"] == 2 and admin_totals[
            "total_cost_usd"
        ] == pytest.approx(0.75)

        # Re-registered alice does NOT inherit deleted alice's usage — even for late in-flight writes
        new_alice_cookies = _register_and_login(client, "alice", role="viewer")
        _seed(
            _u(
                "job-late-inflight",
                input_tokens=150,
                cost_usd=0.35,
                credential_source="user",
                username="alice",
                user_id=old_alice_id,
            )
        )
        assert (
            client.get("/api/user/token-usage", cookies=new_alice_cookies).json()[
                "total_calls"
            ]
            == 0
        )
        assert (
            client.get(
                "/api/user/token-usage/job-late-inflight", cookies=new_alice_cookies
            ).status_code
            == 404
        )
        admin_after = client.get("/api/admin/token-usage", cookies=admin_cookies).json()
        assert admin_after["total_calls"] == 3 and admin_after[
            "total_cost_usd"
        ] == pytest.approx(1.10)

    def test_mismatched_username_and_user_id_drops_attribution(self, client) -> None:
        alice_cookies = _register_and_login(client, "alice", role="viewer")
        bob_cookies = _register_and_login(client, "bob", role="viewer")
        bob_row = asyncio.run(storage.get_user_by_username("bob"))
        assert bob_row is not None
        _seed(
            _u(
                "job-mismatch",
                cost_usd=0.20,
                credential_source="user",
                username="alice",
                user_id=int(bob_row["id"]),
            )
        )
        for cookies in (alice_cookies, bob_cookies):
            assert (
                client.get("/api/user/token-usage", cookies=cookies).json()[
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
        alice_id, bob_id = int(alice_row["id"]), int(bob_row["id"])

        async def _run():
            from rootcoz import main as main_mod
            from rootcoz.config import get_settings
            from rootcoz.models import UnifiedAnalyzeRequest

            body = UnifiedAnalyzeRequest(
                type="raw",
                name="claim-job",
                failures=[{"test_name": "t1", "error": "boom"}],
            )
            merged = get_settings()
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
            assert (
                params["submitted_by"] == "alice"
                and params["submitted_by_user_id"] == alice_id
            )
            assert (
                result["analyzed_by"] == "bob"
                and params["analyzed_by_user_id"] == bob_id
            )

        asyncio.run(_run())
