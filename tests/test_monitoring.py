"""Tests for the monitoring module (health, error tracking, alerting, metrics)."""

import asyncio
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import httpx
import pytest

from rootcoz import monitoring
from rootcoz.config import clear_settings_cache
from rootcoz.encryption import strip_sensitive_from_response
from rootcoz.monitoring import (
    ERROR_RATE_MIN_REQUESTS,
    AlertThrottler,
    ErrorRateTracker,
    _RollingCounter,
    build_health_response,
    check_ai_provider,
    check_db,
    check_jenkins,
    check_reportportal,
    clear_health_cache,
    dispatch_alert,
    health_up_from_status,
    read_data_usage,
    render_prometheus_metrics,
    send_email_alert,
    send_slack_alert,
    server_error_share,
    validate_startup_config,
)
from tests.conftest import host_env, make_app_client


@contextmanager
def _mock_httpx_client(*, method: str = "get", return_value=None, side_effect=None):
    """Patch monitoring.httpx.AsyncClient for a single HTTP method call."""
    with patch("rootcoz.monitoring.httpx.AsyncClient") as mock_cls:
        client = AsyncMock()
        mock_method = (
            AsyncMock(side_effect=side_effect)
            if side_effect is not None
            else AsyncMock(return_value=return_value)
        )
        setattr(client, method, mock_method)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        mock_cls.return_value = client
        yield mock_method


def _minimal_health_settings(*, jenkins: bool = False, rp: bool = False) -> MagicMock:
    settings = MagicMock()
    settings.jenkins_url = "https://jenkins.example.com" if jenkins else ""
    settings.jenkins_ssl_verify = False
    settings.reportportal_enabled = rp
    settings.reportportal_url = "https://rp.example.com"
    settings.reportportal_project = "proj"
    settings.reportportal_verify_ssl = False
    settings.ai_provider = "claude"
    settings.ai_model = "test"
    return settings


# ---------------------------------------------------------------------------
# Rolling counter & error rate tracker
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _hermetic_audit_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the process-global audit counters before every test.

    ``monitoring._audit_write_failures`` is module state, and any earlier
    test whose audit insert failed leaves it non-zero — which silently
    flips a healthy response to ``degraded``.  The failing test then
    depends on how pytest-xdist distributed the suite, not on the code
    under test.
    """
    monkeypatch.setattr(monitoring, "_audit_write_failures", 0)
    monkeypatch.setattr(monitoring, "_audit_suppressed_auth_events", 0)


class TestRollingCounter:
    def test_count_eviction_and_window_boundary(self):
        counter = _RollingCounter(window_seconds=5.0)
        assert counter.count(now=100.0) == 0

        counter.record(ts=100.0)
        counter.record(ts=101.0)
        assert counter.count(now=105.0) == 2  # inclusive boundary at 100.0
        assert counter.count(now=105.1) == 1  # 100.0 evicted, 101.0 survives
        counter.record(ts=107.0)
        assert counter.count(now=107.0) == 1


class TestErrorRateTracker:
    @pytest.mark.parametrize(
        ("requests", "expected_total", "expected_errors", "expected_rate", "by_class"),
        [
            ([(200, "GET"), (201, "POST")], 2, 0, 0.0, {}),
            ([(200, "GET"), (404, "GET")], 2, 1, 0.5, {"4xx": 1}),
            ([(500, "POST"), (502, "POST")], 2, 2, 1.0, {"5xx": 2}),
            ([(200, "GET")] * 8 + [(500, "POST")] * 2, 10, 2, 0.2, {"5xx": 2}),
            ([(200, "OPTIONS"), (404, "OPTIONS")], 0, 0, 0.0, {}),
        ],
    )
    def test_records_requests_and_excludes_options(
        self, requests, expected_total, expected_errors, expected_rate, by_class
    ):
        tracker = ErrorRateTracker(window_seconds=120.0)
        for status, method in requests:
            tracker.record_request(status, method=method)
        snap = tracker.snapshot()
        assert snap["window_seconds"] == 120.0
        assert snap["total_requests"] == expected_total
        assert snap["total_errors"] == expected_errors
        assert snap["error_rate"] == pytest.approx(expected_rate)
        for cls, count in by_class.items():
            assert snap["error_counts"].get(cls, 0) == count


# ---------------------------------------------------------------------------
# Health checks & coalescing cache
# ---------------------------------------------------------------------------


class TestHealthChecks:
    async def test_check_db_ok_missing_and_corrupt(self, temp_db_path, tmp_path):
        async with aiosqlite.connect(str(temp_db_path)) as db:
            await db.execute("CREATE TABLE IF NOT EXISTS test (id INTEGER)")
        assert (await check_db(str(temp_db_path)))["status"] == "ok"

        missing = await check_db("/nonexistent/path/db.sqlite")
        assert missing["status"] == "error" and "detail" in missing

        corrupt = tmp_path / "corrupt.db"
        corrupt.write_bytes(b"not a valid sqlite database header")
        res = await check_db(str(corrupt))
        assert res["status"] == "error" and "detail" in res

    @pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
    async def test_check_db_succeeds_during_active_write_transaction(
        self, temp_db_path, journal_mode
    ):
        """Read-only health probe must not contend on SQLite's write lock."""
        async with aiosqlite.connect(str(temp_db_path)) as writer:
            cur = await writer.execute(f"PRAGMA journal_mode={journal_mode}")
            await cur.fetchone()
            await writer.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER)")
            await writer.commit()

            await writer.execute("BEGIN IMMEDIATE")
            await writer.execute("INSERT INTO items VALUES (1)")
            try:
                result = await asyncio.wait_for(
                    check_db(str(temp_db_path)), timeout=1.5
                )
            finally:
                await writer.execute("ROLLBACK")
        assert result == {"status": "ok"}

    @pytest.mark.parametrize(
        ("jenkins_url", "side_effect", "expected_status"),
        [
            ("", None, "not_configured"),
            ("https://jenkins.example.com", None, "ok"),
            ("https://jenkins.example.com", httpx.ConnectError("fail"), "error"),
        ],
    )
    async def test_check_jenkins(self, jenkins_url, side_effect, expected_status):
        settings = MagicMock(jenkins_url=jenkins_url, jenkins_ssl_verify=False)
        with _mock_httpx_client(
            return_value=httpx.Response(200), side_effect=side_effect
        ):
            result = await check_jenkins(settings)
        assert result["status"] == expected_status

    @pytest.mark.parametrize(
        ("env", "side_effect", "expected_status", "detail_snippets"),
        [
            ({"AI_PROVIDER": "claude", "AI_MODEL": "test"}, None, "ok", ()),
            (None, None, "not_configured", ("AI_PROVIDER", "AI_MODEL")),
            (
                None,
                OSError("Connection refused"),
                "error",
                ("AI_PROVIDER", "AI_MODEL", "Sidecar unreachable"),
            ),
        ],
    )
    async def test_check_ai_provider(
        self, env, side_effect, expected_status, detail_snippets
    ):
        target_env = host_env() if env is None else env
        with patch.dict(os.environ, target_env, clear=env is None):
            clear_settings_cache()
            try:
                with _mock_httpx_client(
                    return_value=MagicMock(status_code=200), side_effect=side_effect
                ):
                    result = await check_ai_provider()
            finally:
                clear_settings_cache()
        assert result["status"] == expected_status
        for snippet in detail_snippets:
            assert snippet in result["detail"]

    async def test_check_ai_provider_probes_effective_sidecar_url(self):
        cases = [
            (
                {"SIDECAR_URL": "http://127.0.0.1:9200", "SIDECAR_PORT": "9100"},
                "http://127.0.0.1:9200/health",
            ),
            (
                {"SIDECAR_URL": "", "SIDECAR_PORT": "9200"},
                "http://127.0.0.1:9200/health",
            ),
            ({"SIDECAR_URL": "", "SIDECAR_PORT": ""}, "http://127.0.0.1:9100/health"),
        ]
        for env, expected_url in cases:
            with (
                patch.dict(os.environ, env),
                patch(
                    "rootcoz.monitoring._check_http_service",
                    new_callable=AsyncMock,
                    return_value={"status": "ok"},
                ) as probe,
            ):
                await check_ai_provider()
            probe.assert_awaited_once_with(expected_url, ok_below=300)

    @pytest.mark.parametrize("case", ["not_configured", "missing_project", "ok"])
    async def test_check_reportportal(self, case: str):
        settings = MagicMock(
            reportportal_enabled=(case != "not_configured"),
            reportportal_url="https://rp.example.com",
            reportportal_project=None if case == "missing_project" else "my_project",
            reportportal_verify_ssl=False,
        )
        settings.reportportal_api_token.get_secret_value.return_value = "tok"

        with _mock_httpx_client(return_value=httpx.Response(200)) as mock_get:
            result = await check_reportportal(settings)

        if case == "not_configured":
            assert result["status"] == "not_configured"
        elif case == "missing_project":
            assert result["status"] == "error"
            assert "REPORTPORTAL_PROJECT" in result["detail"]
        else:
            assert result["status"] == "ok"
            called_url = mock_get.await_args.args[0]
            assert "/api/v1/my_project/launch" in called_url
            assert "page.size=1" in called_url

    @pytest.mark.parametrize(
        ("db_ok", "ai_result", "undecodable", "expected_status"),
        [
            (
                True,
                {"status": "ok", "provider": "claude", "model": "test"},
                set(),
                "healthy",
            ),
            (
                True,
                {"status": "ok", "provider": "claude", "model": "test"},
                {"job-a", "job-b"},
                "degraded",
            ),
            (
                False,
                {"status": "ok", "provider": "claude", "model": "test"},
                set(),
                "unhealthy",
            ),
            (
                True,
                {"status": "error", "detail": "Sidecar unreachable: refused"},
                set(),
                "unhealthy",
            ),
        ],
    )
    async def test_build_health_response_statuses(
        self, temp_db_path, monkeypatch, db_ok, ai_result, undecodable, expected_status
    ):
        from rootcoz import storage

        monkeypatch.setattr(monitoring, "_audit_write_failures", 0)
        monkeypatch.setattr(storage, "_undecodable_result_ids", undecodable)
        if db_ok:
            async with aiosqlite.connect(str(temp_db_path)) as db:
                await db.execute("CREATE TABLE IF NOT EXISTS test (id INTEGER)")
            db_arg = str(temp_db_path)
        else:
            db_arg = "/nonexistent/db.sqlite"

        clear_health_cache()
        with (
            patch.dict(os.environ, {"AI_PROVIDER": "claude", "AI_MODEL": "test"}),
            patch(
                "rootcoz.monitoring.check_ai_provider",
                new_callable=AsyncMock,
                return_value=ai_result,
            ),
        ):
            result = await build_health_response(_minimal_health_settings(), db_arg)

        assert result["status"] == expected_status
        assert result["checks"]["result_json"] == {
            "status": "degraded" if undecodable else "ok",
            "undecodable_rows": len(undecodable),
        }

    async def test_build_health_response_coalesces_concurrent_and_ttl_calls(
        self, temp_db_path
    ):
        """Burst calls coalesce via single-flight lock and reuse the short-TTL cache."""
        settings = _minimal_health_settings(jenkins=True, rp=True)
        probe_started, release_probe = asyncio.Event(), asyncio.Event()

        async def _slow_db(_path: str) -> dict[str, str]:
            probe_started.set()
            await release_probe.wait()
            return {"status": "ok"}

        db_mock = AsyncMock(side_effect=_slow_db)
        jenkins_mock = AsyncMock(return_value={"status": "ok"})
        ai_mock = AsyncMock(
            return_value={"status": "ok", "provider": "claude", "model": "test"}
        )
        rp_mock = AsyncMock(return_value={"status": "ok"})

        clear_health_cache()
        with (
            patch("rootcoz.monitoring.check_db", db_mock),
            patch("rootcoz.monitoring.check_jenkins", jenkins_mock),
            patch("rootcoz.monitoring.check_ai_provider", ai_mock),
            patch("rootcoz.monitoring.check_reportportal", rp_mock),
        ):
            tasks = [
                asyncio.create_task(build_health_response(settings, str(temp_db_path)))
                for _ in range(5)
            ]
            await probe_started.wait()
            await asyncio.sleep(0.02)
            release_probe.set()
            results = await asyncio.gather(*tasks)

            results[0]["checks"]["database"]["status"] = "mutated"
            cached = await build_health_response(settings, str(temp_db_path))

        assert len(results) == 5 and all(r["status"] == "healthy" for r in results)
        assert cached["checks"]["database"]["status"] == "ok"
        assert (
            db_mock.await_count,
            jenkins_mock.await_count,
            ai_mock.await_count,
            rp_mock.await_count,
        ) == (1, 1, 1, 1)

    async def test_build_health_response_refreshes_on_ttl_and_invalidation(
        self, temp_db_path, monkeypatch
    ):
        """Fresh probes run after clear_health_cache(), clear_settings_cache(), TTL, or inflight clear."""
        now = 1000.0
        monkeypatch.setattr(monitoring.time, "monotonic", lambda: now)
        settings = _minimal_health_settings()

        ai_state = {"status": "ok", "provider": "claude", "model": "test"}
        db_mock = AsyncMock(return_value={"status": "ok"})
        ai_mock = AsyncMock(side_effect=lambda: dict(ai_state))

        clear_health_cache()
        with (
            patch("rootcoz.monitoring.check_db", db_mock),
            patch("rootcoz.monitoring.check_ai_provider", ai_mock),
        ):
            assert (await build_health_response(settings, str(temp_db_path)))[
                "status"
            ] == "healthy"

            ai_state = {"status": "error", "detail": "Sidecar unreachable"}
            now += monitoring._HEALTH_CACHE_TTL_SECONDS / 2
            assert (await build_health_response(settings, str(temp_db_path)))[
                "status"
            ] == "healthy"
            assert db_mock.await_count == 1

            clear_health_cache()
            assert (await build_health_response(settings, str(temp_db_path)))[
                "status"
            ] == "unhealthy"
            assert db_mock.await_count == 2

            ai_state = {"status": "ok", "provider": "claude", "model": "test"}
            clear_settings_cache()
            assert (await build_health_response(settings, str(temp_db_path)))[
                "status"
            ] == "healthy"
            assert db_mock.await_count == 3

            ai_state = {"status": "error", "detail": "Sidecar unreachable"}
            now += monitoring._HEALTH_CACHE_TTL_SECONDS + 0.1
            assert (await build_health_response(settings, str(temp_db_path)))[
                "status"
            ] == "unhealthy"
            assert db_mock.await_count == 4

        # Invalidating while a probe is in flight prevents stale cache publication.
        probe_started, release_probe = asyncio.Event(), asyncio.Event()
        call_num = 0

        async def _inflight_ai() -> dict[str, str]:
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                probe_started.set()
                await release_probe.wait()
                return {"status": "error", "detail": "stale"}
            return {"status": "ok", "provider": "claude", "model": "test"}

        clear_health_cache()
        with (
            patch(
                "rootcoz.monitoring.check_db", AsyncMock(return_value={"status": "ok"})
            ),
            patch(
                "rootcoz.monitoring.check_ai_provider",
                AsyncMock(side_effect=_inflight_ai),
            ),
        ):
            first_task = asyncio.create_task(
                build_health_response(settings, str(temp_db_path))
            )
            await probe_started.wait()
            clear_health_cache()
            release_probe.set()
            assert (await first_task)["status"] == "unhealthy"
            assert (await build_health_response(settings, str(temp_db_path)))[
                "status"
            ] == "healthy"
            assert call_num == 2


# ---------------------------------------------------------------------------
# Startup config validation
# ---------------------------------------------------------------------------


class TestStartupConfigValidation:
    def test_no_warnings_with_good_config(self, tmp_path):
        env = {
            "AI_PROVIDER": "claude",
            "AI_MODEL": "test-model",
            "ROOTCOZ_ENCRYPTION_KEY": "test-key",
            "DB_PATH": str(tmp_path / "test.db"),
            "JENKINS_URL": "https://jenkins.example.com",
            "JIRA_URL": "https://jira.example.com",
            "REPORTPORTAL_URL": "https://rp.example.com",
            "PEER_AI_CONFIGS": "claude:model1",
            "ADMIN_KEY": "test-admin-key",
        }
        with patch.dict(os.environ, env, clear=True):
            result = validate_startup_config()
        assert not [w for w in result.warnings if "AI_PROVIDER" in w or "AI_MODEL" in w]
        assert result.errors == []

    @pytest.mark.parametrize(
        ("env", "attr", "needle"),
        [
            ({}, "warnings", "AI_PROVIDER"),
            (
                {"AI_PROVIDER": "claude", "AI_MODEL": "test"},
                "warnings",
                "ROOTCOZ_ENCRYPTION_KEY",
            ),
            (
                {
                    "AI_PROVIDER": "claude",
                    "AI_MODEL": "test",
                    "SLACK_WEBHOOK_URL": "http://not-https",
                },
                "warnings",
                "SLACK_WEBHOOK_URL",
            ),
            (
                {
                    "AI_PROVIDER": "claude",
                    "AI_MODEL": "test",
                    "SMTP_HOST": "smtp.example.com",
                },
                "warnings",
                "ALERT_EMAIL_TO",
            ),
            (
                {
                    "AI_PROVIDER": "claude",
                    "AI_MODEL": "test",
                    "DB_PATH": "/nonexistent/path/test.db",
                },
                "errors",
                "DB_PATH",
            ),
        ],
    )
    def test_invalid_or_missing_config_reports_warning_or_error(
        self, env: dict[str, str], attr: str, needle: str
    ):
        with patch.dict(os.environ, env, clear=True):
            clear_settings_cache()
            try:
                result = validate_startup_config()
            finally:
                clear_settings_cache()
        assert any(needle in msg for msg in getattr(result, attr))


# ---------------------------------------------------------------------------
# Alert throttling & notification channels
# ---------------------------------------------------------------------------


class TestAlertThrottler:
    def test_cooldown_distinct_events_and_reset(self):
        throttler = AlertThrottler(cooldown_seconds=60.0)
        assert throttler.should_alert("event_a") is True
        assert throttler.should_alert("event_a") is False
        assert throttler.should_alert("event_b") is True

        throttler.reset("event_a")
        assert throttler.should_alert("event_a") is True
        assert throttler.should_alert("event_b") is False

        throttler.reset()
        assert throttler.should_alert("event_a") is True
        assert throttler.should_alert("event_b") is True


class TestAlertChannels:
    @pytest.mark.parametrize(
        ("webhook_url", "side_effect", "expected"),
        [
            (None, None, False),
            ("https://hooks.slack.com/test", None, True),
            ("https://hooks.slack.com/test", Exception("network error"), False),
        ],
    )
    async def test_send_slack_alert(self, webhook_url, side_effect, expected):
        with (
            patch.dict(os.environ, {}, clear=True),
            _mock_httpx_client(
                method="post",
                return_value=MagicMock(status_code=200),
                side_effect=side_effect,
            ),
        ):
            kwargs = {"webhook_url": webhook_url} if webhook_url else {}
            assert await send_slack_alert("test", **kwargs) is expected

    @pytest.mark.parametrize(
        ("kwargs", "smtp_error"),
        [
            ({}, False),
            ({"smtp_host": "smtp.example.com", "alert_email_to": ""}, False),
            (
                {
                    "smtp_host": "smtp.example.com",
                    "alert_email_to": "admin@example.com",
                },
                True,
            ),
        ],
    )
    def test_send_email_alert_failure_cases(self, kwargs, smtp_error):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("rootcoz.monitoring.smtplib.SMTP") as mock_smtp,
        ):
            if smtp_error:
                mock_smtp.side_effect = Exception("SMTP error")
            assert send_email_alert("subject", "body", **kwargs) is False


class TestDispatchAlert:
    async def test_dispatch_sends_throttles_and_supports_bypass(self, monkeypatch):
        monitoring.alert_throttler.reset()
        monkeypatch.setattr(monitoring.alert_throttler, "cooldown_seconds", 9999.0)
        mock_slack = AsyncMock(return_value=True)
        mock_email = AsyncMock(return_value=True)
        monkeypatch.setattr(monitoring, "send_slack_alert", mock_slack)
        monkeypatch.setattr(monitoring, "send_email_alert_async", mock_email)
        try:
            await dispatch_alert("test_event", "first")
            await dispatch_alert("test_event", "second")
            mock_slack.assert_called_once_with("first")
            mock_email.assert_called_once()

            await dispatch_alert(
                "health_monitor_health_down", "firing", bypass_throttle=True
            )
            await dispatch_alert(
                "health_monitor_health_down", "recovered", bypass_throttle=True
            )
            assert mock_slack.call_count == 3
        finally:
            monitoring.alert_throttler.reset()


class TestServerErrorShare:
    def test_server_error_share(self):
        assert server_error_share(
            {"total_requests": 20, "error_counts": {"4xx": 20}}
        ) == (
            0.0,
            0,
            20,
        )
        assert server_error_share(
            {"total_requests": 20, "error_counts": {"5xx": 4}}
        ) == (
            pytest.approx(0.2),
            4,
            20,
        )
        assert server_error_share({"total_requests": 0, "error_counts": {}}) == (
            0.0,
            0,
            0,
        )
        assert ERROR_RATE_MIN_REQUESTS == 10


# ---------------------------------------------------------------------------
# Prometheus metrics & statvfs probe
# ---------------------------------------------------------------------------


class TestPrometheusMetrics:
    def test_core_and_error_class_output(self):
        tracker = ErrorRateTracker(window_seconds=60.0)
        tracker.record_request(200)
        tracker.record_request(500)
        with patch("rootcoz.monitoring.error_tracker", tracker):
            text = render_prometheus_metrics()
        for metric in (
            "rootcoz_requests_total",
            "rootcoz_errors_total",
            "rootcoz_error_rate",
            "rootcoz_errors_by_class",
            "5xx",
        ):
            assert metric in text

    def test_data_and_age_gauges_render_and_omit(self):
        text = render_prometheus_metrics(
            data_used_bytes=2_400_000_000,
            data_capacity_bytes=6_442_450_944,
            oldest_analysis_age_seconds=7500,
        )
        assert "\nrootcoz_data_used_bytes 2400000000\n" in text
        assert "\nrootcoz_data_capacity_bytes 6442450944\n" in text
        assert "\nrootcoz_data_used_ratio 0.3725\n" in text
        assert "\nrootcoz_oldest_analysis_age_seconds 7500\n" in text
        data_lines = [ln for ln in text.splitlines() if ln.startswith("rootcoz_data_")]
        assert len(data_lines) == 3 and not any("{" in ln for ln in data_lines)

        zero_cap = render_prometheus_metrics(data_used_bytes=10, data_capacity_bytes=0)
        assert "rootcoz_data_capacity_bytes 0" in zero_cap
        assert "rootcoz_data_used_ratio" not in zero_cap

        omitted = render_prometheus_metrics(
            health_up=1,
            active_analyses=0,
            audit_write_failures=0,
            data_used_bytes=None,
            data_capacity_bytes=None,
            oldest_analysis_age_seconds=None,
        )
        assert "rootcoz_data_" not in omitted
        assert "rootcoz_oldest_analysis_age_seconds" not in omitted
        for family in (
            "rootcoz_requests_total",
            "rootcoz_error_rate",
            "rootcoz_health_up",
            "rootcoz_active_analyses",
            "rootcoz_audit_write_failures",
        ):
            assert family in omitted


def test_read_data_usage_reads_db_dir_and_handles_failure():
    stub = MagicMock(used=1000, total=4000)
    with patch("rootcoz.monitoring.shutil.disk_usage", return_value=stub) as disk_usage:
        assert read_data_usage("/data/results.db") == (1000, 4000)
    disk_usage.assert_called_once_with(Path("/data"))

    with patch("rootcoz.monitoring.shutil.disk_usage", side_effect=OSError("boom")):
        assert read_data_usage("/data/results.db") is None


# ---------------------------------------------------------------------------
# Integration: /api/health, /health, /metrics
# ---------------------------------------------------------------------------


class TestHealthEndpointIntegration:
    @pytest.fixture
    def test_client(self, temp_db_path):
        from starlette.testclient import TestClient

        from rootcoz import storage
        from rootcoz.main import app

        env = {
            "JENKINS_USER": "testuser",
            "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
            "GEMINI_API_KEY": "test-key",  # pragma: allowlist secret
            "DB_PATH": str(temp_db_path),
        }
        with patch.dict(os.environ, env, clear=True):
            clear_settings_cache()
            try:
                with (
                    patch.object(storage, "DB_PATH", temp_db_path),
                    patch(
                        "rootcoz.monitoring.check_jenkins",
                        new_callable=AsyncMock,
                        return_value={"status": "not_configured"},
                    ),
                    patch(
                        "rootcoz.monitoring.check_ai_provider",
                        new_callable=AsyncMock,
                        return_value={
                            "status": "ok",
                            "provider": "claude",
                            "model": "test",
                        },
                    ),
                    TestClient(app) as client,
                ):
                    yield client
            finally:
                clear_settings_cache()

    def test_health_and_metrics_basic_contracts(self, test_client):
        resp = test_client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] in ("healthy", "degraded", "unhealthy")
        assert "checks" in data and "error_rates" in data
        assert "database" in data["checks"]
        assert "components" not in data

        legacy = test_client.get("/health")
        assert legacy.status_code == 200
        assert legacy.json()["status"] == "healthy"

        metrics = test_client.get("/metrics")
        assert metrics.status_code == 200
        assert "rootcoz_requests_total" in metrics.text
        assert "text/plain" in metrics.headers["content-type"]

    def test_degraded_health_is_up(self, test_client) -> None:
        from rootcoz import main as main_module

        assert (
            health_up_from_status("degraded"),
            health_up_from_status("healthy"),
            health_up_from_status("unhealthy"),
        ) == (1, 1, 0)

        for status, expected_code, expected_gauge in (
            ("unhealthy", 503, 0),
            ("degraded", 200, 1),
        ):

            async def _fake(_settings, _db_path, s=status):
                return {"status": s, "checks": {}, "error_rates": {}}

            with patch.object(main_module, "build_health_response", _fake):
                assert (
                    f"\nrootcoz_health_up {expected_gauge}\n"
                    in test_client.get("/metrics").text
                )
                assert test_client.get("/api/health").status_code == expected_code

    async def test_health_and_metrics_endpoints_share_coalesced_cache(
        self, temp_db_path
    ):
        from rootcoz import storage
        from rootcoz.main import app

        env = {
            "JENKINS_URL": "https://jenkins.example.com",
            "JENKINS_USER": "testuser",
            "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
            "AI_PROVIDER": "claude",
            "AI_MODEL": "test",
            "DB_PATH": str(temp_db_path),
        }
        probe_started, release_probe = asyncio.Event(), asyncio.Event()
        ai_result = {"status": "ok", "provider": "claude", "model": "test"}

        async def _slow_db(_path: str) -> dict[str, str]:
            probe_started.set()
            await release_probe.wait()
            return {"status": "ok"}

        db_mock = AsyncMock(side_effect=_slow_db)
        jenkins_mock = AsyncMock(return_value={"status": "ok"})
        ai_mock = AsyncMock(side_effect=lambda: dict(ai_result))

        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(storage, "DB_PATH", temp_db_path),
            patch("rootcoz.monitoring.check_db", db_mock),
            patch("rootcoz.monitoring.check_jenkins", jenkins_mock),
            patch("rootcoz.monitoring.check_ai_provider", ai_mock),
        ):
            clear_settings_cache()
            clear_health_cache()
            try:
                await storage.init_db()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as client:
                    req_tasks = [
                        asyncio.create_task(client.get("/api/health")),
                        asyncio.create_task(client.get("/api/health")),
                        asyncio.create_task(client.get("/metrics")),
                        asyncio.create_task(client.get("/metrics")),
                    ]
                    await probe_started.wait()
                    await asyncio.sleep(0.02)
                    release_probe.set()
                    responses = await asyncio.gather(*req_tasks)
                    responses.append(await client.get("/api/health"))
                    responses.append(await client.get("/metrics"))

                    assert all(r.status_code == 200 for r in responses)
                    assert (
                        db_mock.await_count,
                        jenkins_mock.await_count,
                        ai_mock.await_count,
                    ) == (1, 1, 1)

                    ai_result = {"status": "error", "detail": "Sidecar down"}
                    clear_health_cache()
                    assert (await client.get("/api/health")).status_code == 503
                    assert (
                        "\nrootcoz_health_up 0\n" in (await client.get("/metrics")).text
                    )
                    assert db_mock.await_count == 2
            finally:
                clear_settings_cache()
                clear_health_cache()

    @pytest.mark.parametrize("failure_mode", ["age_error", "data_error", "data_none"])
    def test_metrics_optional_probe_failures_keep_scrape_healthy(
        self, test_client, failure_mode: str
    ):
        if failure_mode == "age_error":

            async def _boom() -> str:
                raise OSError("database went away")

            ctx = patch("rootcoz.storage.oldest_running_analysis_started_at", _boom)
            omitted = "rootcoz_oldest_analysis_age_seconds"
        elif failure_mode == "data_error":
            ctx = patch(
                "rootcoz.main.read_data_usage",
                side_effect=OSError("boom"),
            )
            omitted = "rootcoz_data_"
        else:
            ctx = patch("rootcoz.main.read_data_usage", return_value=None)
            omitted = "rootcoz_data_"

        with ctx:
            response = test_client.get("/metrics")

        assert response.status_code == 200
        assert omitted not in response.text
        assert "rootcoz_health_up 1" in response.text
        assert "rootcoz_active_analyses" in response.text

    def test_metrics_probe_runs_outside_the_event_loop(self, test_client):
        observed: dict[str, bool] = {}

        def probe(_db_path):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                observed["off_loop"] = True
            else:
                observed["off_loop"] = False
            return (1000, 4000)

        with patch("rootcoz.main.read_data_usage", probe):
            response = test_client.get("/metrics")

        assert observed.get("off_loop") is True
        assert response.status_code == 200
        assert "rootcoz_data_used_ratio 0.2500" in response.text

    def test_stuck_probe_times_out_and_leaves_the_shared_pool_free(self, test_client):
        release = threading.Event()
        calls: list[str] = []

        def stuck_probe(_db_path):
            calls.append("stuck")
            release.wait(5)
            return (1, 2)

        def healthy_probe(_db_path):
            calls.append("healthy")
            return (1000, 4000)

        async def unrelated_to_thread():
            return await asyncio.to_thread(lambda: 42)

        try:
            with (
                patch("rootcoz.main._DATA_PROBE_TIMEOUT_SECONDS", 0.2),
                patch("rootcoz.main.read_data_usage", stuck_probe),
            ):
                started = time.monotonic()
                response = test_client.get("/metrics")
                elapsed = time.monotonic() - started

                assert response.status_code == 200
                assert "rootcoz_data_" not in response.text
                assert elapsed < 1
                assert test_client.portal.call(unrelated_to_thread) == 42

                for _ in range(2):
                    assert "rootcoz_data_" not in test_client.get("/metrics").text

                calls.clear()
                release.set()
                started = time.monotonic()
                with patch("rootcoz.main.read_data_usage", healthy_probe):
                    response = test_client.get("/metrics")
                elapsed = time.monotonic() - started

            assert "rootcoz_data_used_ratio 0.2500" in response.text
            assert elapsed < 1
            assert calls == ["healthy"]
        finally:
            release.set()

    def test_overlapping_scrapes_answer_the_displaced_one(self, test_client):
        from rootcoz import main as main_module

        release = threading.Event()
        calls: list[str] = []
        results: dict[str, tuple[float, str]] = {}

        def probe(_db_path):
            calls.append("probe")
            if len(calls) == 1:
                release.wait(5)
                return (1, 2)
            return (1000, 4000)

        def scrape(name):
            started = time.monotonic()
            body = test_client.get("/metrics").text
            results[name] = (time.monotonic() - started, body)

        try:
            with (
                patch("rootcoz.main._DATA_PROBE_TIMEOUT_SECONDS", 5.0),
                patch("rootcoz.main.read_data_usage", probe),
            ):
                parked = threading.Thread(target=scrape, args=("parked",))
                parked.start()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and len(calls) < 1:
                    time.sleep(0.01)
                assert len(calls) == 1

                displaced = threading.Thread(target=scrape, args=("displaced",))
                displaced.start()
                deadline = time.monotonic() + 2
                while (
                    time.monotonic() < deadline and not main_module._data_probe_mailbox
                ):
                    time.sleep(0.01)
                assert main_module._data_probe_mailbox

                survivor = threading.Thread(target=scrape, args=("survivor",))
                survivor.start()
                displaced.join(3)
                assert not displaced.is_alive()
                release.set()
                survivor.join(5)
                parked.join(5)

            displaced_elapsed, displaced_body = results["displaced"]
            survivor_elapsed, survivor_body = results["survivor"]
            assert displaced_elapsed < 1
            assert "rootcoz_data_" not in displaced_body
            assert "rootcoz_data_used_ratio 0.2500" in survivor_body
            assert survivor_elapsed < 1
            assert len(calls) == 2
        finally:
            release.set()


# ---------------------------------------------------------------------------
# Admin component-versions endpoint & manifest parsing
# ---------------------------------------------------------------------------


class TestComponentVersionsEndpoint:
    @pytest.fixture
    def client(self, temp_db_path):
        from starlette.testclient import TestClient

        from rootcoz import storage
        from rootcoz.main import app

        env = {
            "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
            "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
            "SECURE_COOKIES": "false",
            "DB_PATH": str(temp_db_path),
            "REQUIRE_APPROVAL": "false",
        }
        with patch.dict(os.environ, env, clear=True):
            clear_settings_cache()
            try:
                with (
                    patch.object(storage, "DB_PATH", temp_db_path),
                    TestClient(app) as test_client,
                ):
                    yield test_client
            finally:
                clear_settings_cache()

    def test_admin_gets_component_versions_through_response_stripping(self, client):
        login = client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "api_key": "test-admin-key-16chars",  # pragma: allowlist secret
            },
        )
        assert login.status_code == 200
        with (
            patch(
                "rootcoz.main.get_component_versions",
                new_callable=AsyncMock,
                return_value={"pi": "1.2.3", "node": None},
            ),
            patch(
                "rootcoz.main.strip_sensitive_from_response",
                wraps=strip_sensitive_from_response,
            ) as strip_fn,
        ):
            resp = client.get("/api/admin/component-versions", cookies=login.cookies)
        assert resp.status_code == 200
        strip_fn.assert_called_once_with({"components": {"pi": "1.2.3", "node": None}})
        assert resp.json() == {"components": {"pi": "1.2.3", "node": None}}

    @pytest.mark.parametrize("role", ["anonymous", "viewer"])
    def test_forbidden_for_non_admin(self, client, role: str):
        cookies = None
        if role == "viewer":
            reg = client.post("/api/auth/register", json={"username": "viewer1"})
            assert reg.status_code == 200
            cookies = {"rootcoz_session": reg.cookies["rootcoz_session"]}
        resp = client.get("/api/admin/component-versions", cookies=cookies)
        assert resp.status_code == 403


def test_compute_component_versions_handles_non_object_manifests(tmp_path, monkeypatch):
    """A valid-but-non-object package.json reports None instead of raising."""
    node_modules = tmp_path / "node_modules"
    broken = node_modules / "@myk-org" / "pi-sidecar"
    broken.mkdir(parents=True)
    (broken / "package.json").write_text("null")
    good = node_modules / "@earendil-works" / "pi-coding-agent"
    good.mkdir(parents=True)
    (good / "package.json").write_text('{"version": "1.2.3"}')

    monkeypatch.setattr(monitoring, "_SIDECAR_DIR_CANDIDATES", (tmp_path,))
    monkeypatch.setattr(monitoring, "_component_versions_cache", None)

    versions = monitoring._compute_component_versions()
    assert versions["pi_sidecar"] is None
    assert versions["pi"] == "1.2.3"


# ---------------------------------------------------------------------------
# High error-rate trigger & auth refusal counting
# ---------------------------------------------------------------------------


async def test_the_instantaneous_trigger_is_untouched(monkeypatch) -> None:
    """The 50 %-instant 5xx trigger keeps dispatching while the health monitor is enabled."""
    from rootcoz import main as main_module
    from rootcoz.config import get_settings

    async def _noop_app(scope, receive, send) -> None:  # pragma: no cover
        return None

    tracker = ErrorRateTracker(window_seconds=300.0)
    for _ in range(6):
        tracker.record_request(200)
    for _ in range(18):
        tracker.record_request(500)
    monkeypatch.setattr(main_module, "error_tracker", tracker)
    dispatched = AsyncMock()
    monkeypatch.setattr(main_module, "dispatch_alert", dispatched)

    env = {
        "ENABLE_HEALTH_MONITOR": "true",
        "JENKINS_USER": "u",
        "JENKINS_PASSWORD": "p",
    }
    with patch.dict(os.environ, env, clear=True):
        clear_settings_cache()
        try:
            assert get_settings().enable_health_monitor is True
            middleware = main_module.ErrorTrackingMiddleware(_noop_app)
            middleware._schedule_high_error_rate_alert()
            await asyncio.gather(*list(main_module._background_tasks))
        finally:
            clear_settings_cache()

    dispatched.assert_awaited_once()
    event_type, message = dispatched.await_args.args
    assert event_type == "high_error_rate"
    assert "75%" in message
    assert "(18/24 requests" in message


def test_auth_refusals_are_counted_by_the_error_tracker(temp_db_path, monkeypatch):
    """Error tracking stays outermost: 401 and 403 refusals count as 4xx traffic."""
    from rootcoz import main as main_module
    from rootcoz import storage

    tracker = ErrorRateTracker(window_seconds=300.0)
    monkeypatch.setattr(main_module, "error_tracker", tracker)

    for client in make_app_client(temp_db_path):
        assert client.get("/api/results").status_code == 401
        _, viewer_key = asyncio.run(storage.create_user("mon-viewer", role="viewer"))
        assert (
            client.get(
                "/api/admin/component-versions",
                headers={"Authorization": f"Bearer {viewer_key}"},
            ).status_code
            == 403
        )
        assert tracker.snapshot()["error_counts"].get("4xx", 0) == 2
