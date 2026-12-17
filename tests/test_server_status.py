"""Tests for the admin server-status probes, endpoint and CLI command.

Every probe is exercised against a fake cgroup/``/proc`` tree so no test reads
the host's real ``/proc`` or cgroup files, and no test touches the network.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import server_status, storage
from rootcoz.config import clear_settings_cache
from tests.conftest import AdvancingClock

# ---------------------------------------------------------------------------
# Fake cgroup / proc trees
# ---------------------------------------------------------------------------


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _fake_roots(
    tmp_path: Path,
    *,
    cpu_max: str | None = "200000 100000",
    memory_current: str | None = "50000000",
    memory_max: str | None = "100000000",
    memory_stat: str | None = "inactive_file 0\nactive_file 0\n",
    rss_kb: str | None = "1234",
    cpu_ticks: tuple[int, int] | None = (100, 50),
) -> tuple[Path, Path]:
    """Build a cgroup root and a proc root holding the files the probes read."""
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir(exist_ok=True)
    if cpu_max is not None:
        _write(cgroup / "cpu.max", cpu_max + "\n")
    if memory_current is not None:
        _write(cgroup / "memory.current", memory_current + "\n")
    if memory_max is not None:
        _write(cgroup / "memory.max", memory_max + "\n")
    if memory_stat is not None:
        _write(cgroup / "memory.stat", memory_stat)

    proc = tmp_path / "proc"
    proc.mkdir(exist_ok=True)
    if rss_kb is not None:
        _write(proc / "status", f"Name:\tpython3\nVmRSS:\t{rss_kb} kB\n")
    if cpu_ticks is not None:
        # comm carries spaces/parens on purpose: parser must count from last ')'.
        fields = ["S", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10"]
        fields += [str(cpu_ticks[0]), str(cpu_ticks[1])] + ["0"] * 20
        _write(proc / "stat", "1234 (my python3) " + " ".join(fields) + "\n")
    return cgroup, proc


# ---------------------------------------------------------------------------
# CPU
# ---------------------------------------------------------------------------


class TestCpu:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("200000 100000", (2.0, 100000)),
            ("max 100000", (None, 100000)),
            ("", (None, None)),
            ("garbage", (None, None)),
            ("1000 notanint", (None, None)),
        ],
    )
    def test_parse_cpu_max(
        self, raw: str, expected: tuple[float | None, int | None]
    ) -> None:
        assert server_status._parse_cpu_max(raw) == expected

    @pytest.mark.parametrize(
        ("cpu_max", "step", "samples", "expected_subset"),
        [
            pytest.param(
                "200000 100000",
                0.1,
                [10.0, 10.05],
                {
                    "available": True,
                    "process_percent": 50.0,
                    "quota_cores": 2.0,
                    "quota_state": "set",
                    "period_us": 100000,
                },
                id="quota-set",
            ),
            pytest.param(
                "200000 100000",
                0.2,
                [10.0, 10.1],
                {"available": True, "process_percent": 50.0},
                id="late-sample-uses-measured-window",
            ),
            pytest.param(
                None,
                0.1,
                [1.0, 1.1],
                {
                    "available": True,
                    "quota_cores": None,
                    "quota_state": "unknown",
                    "period_us": None,
                },
                id="missing-cpu-max-is-unknown",
            ),
            pytest.param(
                "max 100000",
                0.1,
                [1.0, 1.1],
                {"available": True, "quota_cores": None, "quota_state": "unlimited"},
                id="unlimited-cpu-max",
            ),
        ],
    )
    def test_read_cpu_samples_and_quota_states(
        self, tmp_path, monkeypatch, cpu_max, step, samples, expected_subset
    ) -> None:
        cgroup, proc = _fake_roots(tmp_path, cpu_max=cpu_max)
        sample_iter = iter(samples)
        monkeypatch.setattr(server_status, "time", AdvancingClock(step=step))

        with patch.object(
            server_status, "_parse_proc_stat_cpu", lambda _text: next(sample_iter)
        ):
            block = server_status.read_cpu(cgroup, proc, sample_seconds=0.1)

        for key, value in expected_subset.items():
            assert block[key] == value

    def test_parses_proc_stat_with_parentheses_in_comm(self, tmp_path) -> None:
        _cgroup, proc = _fake_roots(tmp_path, cpu_ticks=(100, 50))
        ticks = (100 + 50) / os.sysconf("SC_CLK_TCK")
        assert server_status._parse_proc_stat_cpu((proc / "stat").read_text()) == ticks

    def test_unreadable_proc_stat_degrades(self, tmp_path) -> None:
        cgroup, proc = _fake_roots(tmp_path, cpu_ticks=None)
        block = server_status.read_cpu(cgroup, proc)
        assert block["available"] is False
        assert "not readable" in block["reason"]


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------


class TestMemory:
    @pytest.mark.parametrize(
        ("root_kwargs", "expected_subset"),
        [
            pytest.param(
                {"memory_current": "90000000", "memory_max": "100000000"},
                {
                    "available": True,
                    "current_bytes": 90000000,
                    "working_set_bytes": 90000000,
                    "limit_bytes": 100000000,
                    "limit_state": "set",
                    "percent_of_limit": 90.0,
                    "rss_bytes": 1234 * 1024,
                },
                id="against-limit",
            ),
            pytest.param(
                {
                    "memory_current": "95000000",
                    "memory_max": "100000000",
                    "memory_stat": "inactive_file 50000000\n",
                },
                {
                    "current_bytes": 95000000,
                    "working_set_bytes": 45000000,
                    "percent_of_limit": 45.0,
                },
                id="excludes-page-cache",
            ),
            pytest.param(
                {"memory_max": "max"},
                {
                    "available": True,
                    "limit_bytes": None,
                    "limit_state": "unlimited",
                    "percent_of_limit": None,
                },
                id="unlimited",
            ),
            pytest.param(
                {"memory_max": None},
                {
                    "available": True,
                    "limit_bytes": None,
                    "limit_state": "unknown",
                    "percent_of_limit": None,
                },
                id="unreadable-limit-is-unknown",
            ),
            pytest.param(
                {"rss_kb": None},
                {"available": True, "rss_bytes": None},
                id="missing-proc-status-rss-unknown",
            ),
        ],
    )
    def test_read_memory_accounting(
        self, tmp_path, root_kwargs, expected_subset
    ) -> None:
        cgroup, proc = _fake_roots(tmp_path, **root_kwargs)
        block = server_status.read_memory(cgroup, proc)
        for key, value in expected_subset.items():
            assert block[key] == value

    def test_missing_memory_current_degrades(self, tmp_path) -> None:
        cgroup, proc = _fake_roots(tmp_path, memory_current=None)
        block = server_status.read_memory(cgroup, proc)
        assert block["available"] is False
        assert "memory accounting not readable" in block["reason"]


# ---------------------------------------------------------------------------
# Disk
# ---------------------------------------------------------------------------


class TestDisk:
    def test_breakdown_of_data_directory_and_wal(self, tmp_path) -> None:
        data_dir = tmp_path / "data"
        db_path = _write(data_dir / "results.db", "x" * 100)
        _write(Path(f"{db_path}-wal"), "w" * 40)
        _write(Path(f"{db_path}-shm"), "s" * 10)
        transcripts = data_dir / "pi-sidecar" / "transcripts"
        _write(transcripts / "a.jsonl", "y" * 40)
        _write(transcripts / "nested" / "b.jsonl", "z" * 10)
        logs = data_dir / "logs"
        _write(logs / "rootcoz.log", "w" * 30)

        block = server_status.read_disk(db_path, transcripts, logs)

        assert block["available"] is True
        assert block["database_bytes"] == 150
        assert block["transcripts_bytes"] == 50
        assert block["logs_bytes"] == 30
        assert 0 < block["used_ratio"] <= 1
        assert block["used_bytes"] <= block["capacity_bytes"]
        assert "/data" not in block["filesystem_note"]

    def test_absent_and_empty_directories(self, tmp_path) -> None:
        block = server_status.read_disk(
            tmp_path / "results.db", tmp_path / "no-transcripts", None
        )
        assert block["available"] is True
        assert block["database_bytes"] is None
        assert block["transcripts_bytes"] is None
        assert block["transcripts_files"] is None
        assert block["transcripts_oldest_age_seconds"] is None
        assert block["logs_bytes"] is None

        empty = tmp_path / "empty-transcripts"
        empty.mkdir()
        assert server_status._walk_tree_stats(empty, count_top_jsonl=True) == (
            0,
            0,
            None,
        )

    @pytest.mark.parametrize("failure_mode", ["filesystem", "getsize", "walk"])
    def test_unreadable_filesystem_or_subtree_degrades(
        self, tmp_path, monkeypatch, failure_mode: str
    ) -> None:
        transcripts = tmp_path / "transcripts"
        _write(transcripts / "a.jsonl", "y" * 40)
        _write(transcripts / "b.jsonl", "y" * 10)

        if failure_mode == "filesystem":
            monkeypatch.setattr(
                "rootcoz.server_status.read_data_usage", lambda _path: None
            )
            block = server_status.read_disk(tmp_path / "results.db", transcripts, None)
            assert block["available"] is False
            assert "not readable" in block["reason"]
            return

        if failure_mode == "getsize":
            real_getsize = os.path.getsize

            def _getsize(path):
                if str(path).endswith("b.jsonl"):
                    raise OSError("permission denied")
                return real_getsize(path)

            monkeypatch.setattr(server_status.os.path, "getsize", _getsize)
        else:

            def _walk(_path, onerror=None):
                if onerror is not None:
                    onerror(OSError("permission denied"))
                return []

            monkeypatch.setattr(server_status.os, "walk", _walk)

        block = server_status.read_disk(tmp_path / "results.db", transcripts, None)
        assert block["transcripts_bytes"] is None
        assert block["transcripts_files"] is None
        assert block["transcripts_oldest_age_seconds"] is None

    @pytest.mark.parametrize("stat_fn", ["getsize", "getmtime"])
    def test_file_removed_mid_scan_is_skipped(
        self, tmp_path, monkeypatch, stat_fn: str
    ) -> None:
        """A file pruned during the walk contributes neither bytes nor count."""
        transcripts = tmp_path / "transcripts"
        _write(transcripts / "a.jsonl", "y" * 40)
        _write(transcripts / "b.jsonl", "y" * 10)
        real_fn = getattr(os.path, stat_fn)

        def _flaky(path):
            if str(path).endswith("b.jsonl"):
                raise FileNotFoundError(str(path))
            return real_fn(path)

        monkeypatch.setattr(server_status.os.path, stat_fn, _flaky)
        block = server_status.read_disk(tmp_path / "results.db", transcripts, None)
        assert block["transcripts_bytes"] == 40
        assert block["transcripts_files"] == 1

    def test_transcript_telemetry_counts_top_level_jsonl_only_and_ignores_symlinks(
        self, tmp_path
    ) -> None:
        """File count and oldest age mirror pruning scope without following symlinks."""
        transcripts = tmp_path / "transcripts"
        _write(transcripts / "a.jsonl", "y" * 40)
        _write(transcripts / "b.jsonl", "y" * 10)
        _write(transcripts / "nested" / "c.jsonl", "z" * 5)
        _write(transcripts / "notes.txt", "n" * 3)
        now = time.time()
        os.utime(transcripts / "a.jsonl", (now - 7200, now - 7200))
        os.utime(transcripts / "b.jsonl", (now - 60, now - 60))
        outside = _write(tmp_path / "outside.jsonl", "o" * 9000)
        os.utime(outside, (now - 999_999, now - 999_999))
        (transcripts / "link.jsonl").symlink_to(outside)

        block = server_status.read_disk(tmp_path / "results.db", transcripts, None)

        assert block["transcripts_bytes"] == 40 + 10 + 5 + 3
        assert block["transcripts_files"] == 2
        assert 7195 <= block["transcripts_oldest_age_seconds"] <= 7205


# ---------------------------------------------------------------------------
# Warnings
# ---------------------------------------------------------------------------


def _warnings(disk_ratio=None, memory_percent=None, lag=None, reachable=True):
    return server_status.build_warnings(
        disk={"used_ratio": disk_ratio},
        memory={"percent_of_limit": memory_percent},
        process={"loop_lag_ms": lag},
        sidecar={"reachable": reachable},
    )


def _codes(warnings: list[dict[str, str]]) -> list[str]:
    return [warning["code"] for warning in warnings]


class TestWarnings:
    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"disk_ratio": 0.7499}, []),
            ({"disk_ratio": 0.75}, ["disk_high"]),
            ({"disk_ratio": 0.8999}, ["disk_high"]),
            ({"disk_ratio": 0.90}, ["disk_critical"]),
            ({"memory_percent": 89.9}, []),
            ({"memory_percent": 90.0}, ["memory_critical"]),
            ({"lag": 5000.0}, []),
            ({"lag": 5000.1}, ["loop_lag_high"]),
            ({"reachable": False}, ["sidecar_unreachable"]),
        ],
    )
    def test_warning_thresholds(self, kwargs: dict, expected: list[str]) -> None:
        assert _codes(_warnings(**kwargs)) == expected

    def test_unavailable_numbers_and_warning_levels(self) -> None:
        unavailable = server_status.build_warnings(
            disk={"available": False, "reason": "nope"},
            memory={"available": False, "reason": "nope"},
            process={"loop_lag_ms": None},
            sidecar={"reachable": False},
        )
        assert _codes(unavailable) == ["sidecar_unreachable"]

        all_warnings = _warnings(
            disk_ratio=0.95, memory_percent=95.0, lag=9000.0, reachable=False
        )
        assert [w["level"] for w in all_warnings] == [
            "critical",
            "critical",
            "warn",
            "warn",
        ]
        for warning in all_warnings:
            assert warning["code"]
            assert 0 < len(warning["message"]) <= 100


# ---------------------------------------------------------------------------
# Database / sidecar / process / build info / loop lag
# ---------------------------------------------------------------------------


class TestDatabaseProbe:
    def test_counts_object_tables_and_recorded_failures(self, temp_db_path) -> None:
        async def _seed() -> None:
            async with storage._connect_db() as db:
                for test_name in ("t1", "t2"):
                    await db.execute(
                        "INSERT INTO failure_history "
                        "(job_id, job_name, build_number, test_name) "
                        "VALUES ('j1', 'job', 1, ?)",
                        (test_name,),
                    )
                await db.execute(
                    "INSERT INTO failure_reviews (job_id, test_name) VALUES ('j1', 't1')"
                )
                await db.commit()

        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(storage.init_db())
            asyncio.run(_seed())
            block = asyncio.run(server_status.read_database(temp_db_path))
        assert block["available"] is True
        assert (block["results"], block["failures"], block["test_entries"]) == (
            0,
            2,
            0,
        )
        assert block["size_bytes"] >= temp_db_path.stat().st_size

    def test_missing_database_degrades(self, tmp_path) -> None:
        block = asyncio.run(server_status.read_database(tmp_path / "nope.db"))
        assert block["available"] is False
        assert block["reason"]


class TestSidecarProbe:
    @pytest.mark.parametrize("reachable", [False, True])
    def test_read_sidecar(self, monkeypatch, reachable: bool) -> None:
        async def _check(_url, **_kwargs):
            return (
                {"status": "ok"}
                if reachable
                else {"status": "error", "detail": "connection refused"}
            )

        async def _models(_provider=""):
            return [{"provider": "vertex"}, {"provider": "cursor"}]

        async def _free():
            return [{"provider": "vertex", "model": "flash"}]

        monkeypatch.setattr("rootcoz.server_status._check_http_service", _check)
        monkeypatch.setattr("rootcoz.ai_client.list_models", _models)
        monkeypatch.setattr(storage, "list_free_ai_models", _free)

        block = asyncio.run(server_status.read_sidecar())
        assert block["reachable"] is reachable
        assert block["available"] is reachable
        if reachable:
            assert (block["models"], block["free_models"]) == (2, 1)
        else:
            assert block["reason"] == "connection refused"


class TestProcessProbe:
    def test_uptime_and_loop_lag(self, monkeypatch) -> None:
        server_status.reset_loop_lag()
        block = server_status.read_process()
        assert block["pid"] == os.getpid()
        assert block["uptime_seconds"] >= 0
        assert block["loop_lag_ms"] is None
        assert block["restart_count"] is None
        assert block["git_sha"] == ""

        monkeypatch.setattr(server_status, "_loop_lag_peak", 42.0)
        assert server_status.read_process()["loop_lag_ms"] == 42.0
        server_status.reset_loop_lag()


class TestBuildInfo:
    """#520: build identity carried by the image, read from environment."""

    COMMIT = "d6a1f3c9e8b7a6f5d4c3b2a1f0e9d8c7b6a5f4e3"  # pragma: allowlist secret

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch) -> None:
        for name in (
            "ROOTCOZ_BUILD_COMMIT",
            "ROOTCOZ_BUILD_REF",
            "ROOTCOZ_BUILD_BUILT_AT",
        ):
            monkeypatch.delenv(name, raising=False)

    @pytest.mark.parametrize(
        ("env", "app_version", "expected"),
        [
            pytest.param({}, None, None, id="empty"),
            pytest.param(
                {
                    "ROOTCOZ_BUILD_COMMIT": "  ",
                    "ROOTCOZ_BUILD_REF": "\t",
                    "ROOTCOZ_BUILD_BUILT_AT": " ",
                },
                None,
                None,
                id="whitespace-only",
            ),
            pytest.param(
                {"ROOTCOZ_BUILD_COMMIT": COMMIT},
                None,
                {"commit": COMMIT, "label": "d6a1f3c"},
                id="commit-only",
            ),
            pytest.param(
                {
                    "ROOTCOZ_BUILD_COMMIT": COMMIT,
                    "ROOTCOZ_BUILD_REF": "latest",
                    "ROOTCOZ_BUILD_BUILT_AT": "2026-01-02T03:04:05Z",
                },
                None,
                {
                    "commit": COMMIT,
                    "ref": "latest",
                    "built_at": "2026-01-02T03:04:05Z",
                    "label": "latest@d6a1f3c",
                },
                id="all-three",
            ),
            pytest.param(
                {"ROOTCOZ_BUILD_COMMIT": COMMIT, "ROOTCOZ_BUILD_REF": "v4.15.0"},
                "4.15.0",
                {"commit": COMMIT, "ref": "v4.15.0"},
                id="release-ref-omits-label",
            ),
        ],
    )
    def test_read_build_info(self, monkeypatch, env, app_version, expected) -> None:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        if app_version is not None:
            monkeypatch.setattr(server_status, "_get_app_version", lambda: app_version)
        assert server_status.read_build_info() == expected

    def test_process_card_commit_comes_from_the_same_reader(self, monkeypatch) -> None:
        monkeypatch.setenv("ROOTCOZ_BUILD_COMMIT", self.COMMIT)
        assert (
            server_status.read_process()["git_sha"]
            == (server_status.read_build_info() or {})["commit"]
        )


class TestLoopLagWatchdog:
    def test_samples_then_stops(self, monkeypatch) -> None:
        server_status.reset_loop_lag()
        monkeypatch.setattr(server_status, "_LOOP_LAG_INTERVAL_SECONDS", 0.01)

        async def _run() -> None:
            server_status.start_loop_lag_watchdog()
            await asyncio.sleep(0.05)
            server_status.stop_loop_lag_watchdog()

        asyncio.run(_run())
        assert server_status.loop_lag_ms() is not None
        assert server_status.loop_lag_ms() >= 0
        server_status.reset_loop_lag()

    def test_a_blocked_loop_is_reported_as_lag(self) -> None:
        server_status.reset_loop_lag()

        class _Loop:
            def __init__(self) -> None:
                self.calls: list[tuple[float, object]] = []
                self.now = 0.0

            def time(self) -> float:
                return self.now

            def call_later(self, delay: float, callback) -> object:
                self.calls.append((delay, callback))
                return "handle"

        loop = _Loop()
        server_status._schedule_loop_lag_sample(loop, expected=0.0)
        loop.now = 1.5
        loop.calls[0][1]()
        assert server_status.loop_lag_ms() == 1500.0
        loop.now = 2.5
        loop.calls[1][1]()
        assert server_status.loop_lag_ms() == 1500.0
        assert len(loop.calls) == 3
        server_status.reset_loop_lag()


# ---------------------------------------------------------------------------
# Snapshot assembly
# ---------------------------------------------------------------------------


def _running_rows() -> list[dict]:
    return [
        {
            "job_id": "job-1",
            "job_name": "nightly",
            "build_number": 7,
            "status": "running",
            "created_at": "2020-01-01 00:00:00",
            "analysis_started_at": "2020-01-01 00:00:00",
        },
        {
            "job_id": "job-2",
            "job_name": "gating",
            "build_number": 8,
            "status": "pending",
            "created_at": "not a timestamp",
            "analysis_started_at": None,
        },
    ]


def _async(value):
    async def _inner(*_args, **_kwargs):
        return value() if callable(value) else value

    return _inner


async def _sidecar_up() -> dict:
    return {"reachable": True, "models": 1, "free_models": 0}


def _slow_disk(*_args, **_kwargs) -> dict:
    time.sleep(0.3)
    return {"available": True}


class TestCollectServerStatus:
    def _status(self, tmp_path, **kwargs):
        async def _snapshot():
            return await asyncio.wait_for(
                server_status.collect_server_status(
                    db_path=tmp_path / "results.db",
                    transcripts_dir=tmp_path / "transcripts",
                    log_dir=tmp_path / "logs",
                    **kwargs,
                ),
                timeout=60,
            )

        return asyncio.run(_snapshot())

    def test_shape_and_running_backlog_count(self, tmp_path, monkeypatch) -> None:
        cgroup, proc = _fake_roots(tmp_path)
        monkeypatch.setattr("rootcoz.server_status.read_data_usage", lambda _p: (1, 4))
        monkeypatch.setattr(storage, "list_active_analyses", _async(_running_rows))
        monkeypatch.setattr(storage, "count_active_analyses", _async(37))
        monkeypatch.setattr(server_status, "read_sidecar", _sidecar_up)

        status = self._status(
            tmp_path, sse_clients=2, chat_turns=1, cgroup_root=cgroup, proc_self=proc
        )

        assert set(status) == {
            "disk",
            "cpu",
            "memory",
            "process",
            "database",
            "sidecar",
            "activity",
            "health_monitor",
            "db_backup",
            "warnings",
        }
        assert status["disk"]["used_ratio"] == 0.25
        activity = status["activity"]
        assert activity["analyses_running"] == 37
        assert activity["sse_clients"] == 2
        assert activity["chat_turns_in_flight"] == 1
        assert [run["job_id"] for run in activity["analyses"]] == ["job-1", "job-2"]
        assert activity["analyses"][0]["elapsed_seconds"] >= 3600
        assert activity["analyses"][1]["elapsed_seconds"] is None
        assert status["warnings"] == []
        dumped = json.dumps(status).lower()
        for needle in ("api_key", "token", "password", "secret"):
            assert needle not in dumped

    def test_health_monitor_block_reports_state_and_degrades_independently(
        self, tmp_path, monkeypatch
    ) -> None:
        from rootcoz import health_monitor as hm

        monitor = hm.HealthMonitor()
        monitor.evaluate(
            hm.HealthSample(
                now=time.monotonic(),
                health_up=1,
                failing_checks=(),
                server_error_rate=0.0,
                requests_in_window=0,
                running_analysis_age_seconds=7500,
            ),
            hm.Thresholds(
                health_down_seconds=300,
                error_rate=0.1,
                error_rate_seconds=600,
                stuck_analysis_seconds=7200,
            ),
        )
        monkeypatch.setattr(hm, "health_monitor", monitor)
        monkeypatch.setattr(
            hm,
            "get_settings",
            lambda: SimpleNamespace(
                enable_health_monitor=True,
                health_monitor_interval_seconds=60,
                health_alert_unhealthy_seconds=300,
                health_alert_error_rate_percent=10,
                health_alert_error_rate_seconds=600,
                health_alert_stuck_analysis_seconds=7200,
            ),
        )
        monkeypatch.setattr(server_status, "read_sidecar", _sidecar_up)
        cgroup, proc = _fake_roots(tmp_path)

        status = self._status(tmp_path, cgroup_root=cgroup, proc_self=proc)
        block = status["health_monitor"]
        assert block["enabled"] is True
        assert block["interval_seconds"] == 60
        assert block["last_sample_ago_seconds"] is not None
        rows = {row["key"]: row for row in block["conditions"]}
        assert rows["stuck_analysis"]["state"] == "firing"
        assert rows["stuck_analysis"]["age_seconds"] == 7500
        assert rows["stuck_analysis"]["age_known"] is True
        assert rows["health_down"]["state"] == "ok"

        async def _boom():
            raise RuntimeError("settings store is locked")

        monkeypatch.setattr(server_status, "monitor_block", _boom)
        failed = self._status(tmp_path, cgroup_root=cgroup, proc_self=proc)
        assert failed["health_monitor"]["available"] is False
        assert "settings store is locked" in failed["health_monitor"]["reason"]
        assert failed["disk"]["available"] is True

    @pytest.mark.parametrize("failing_probe", ["sidecar", "cpu", "activity"])
    def test_crashing_probe_degrades_only_its_block(
        self, tmp_path, monkeypatch, failing_probe: str
    ) -> None:
        cgroup, proc = _fake_roots(tmp_path)
        monkeypatch.setattr("rootcoz.server_status.read_data_usage", lambda _p: (1, 4))
        monkeypatch.setattr(server_status, "read_sidecar", _sidecar_up)

        async def _async_boom(*_a, **_k):
            raise RuntimeError(f"{failing_probe} exploded")

        def _sync_boom(*_a, **_k):
            raise RuntimeError(f"{failing_probe} exploded")

        async def _os_boom(*_a, **_k):
            raise OSError("db gone")

        if failing_probe == "sidecar":
            monkeypatch.setattr(server_status, "read_sidecar", _async_boom)
        elif failing_probe == "cpu":
            monkeypatch.setattr(server_status, "read_cpu", _sync_boom)
        else:
            monkeypatch.setattr(storage, "count_active_analyses", _os_boom)
            monkeypatch.setattr(storage, "list_active_analyses", _os_boom)

        status = self._status(tmp_path, cgroup_root=cgroup, proc_self=proc)
        if failing_probe == "sidecar":
            assert status["sidecar"]["reachable"] is False
            assert "sidecar_unreachable" in _codes(status["warnings"])
        elif failing_probe == "cpu":
            assert status["cpu"]["available"] is False
            assert "cpu exploded" in status["cpu"]["reason"]
            assert status["memory"]["available"] is True
            assert status["sidecar"]["reachable"] is True
        else:
            assert status["activity"] == {}

    @pytest.mark.parametrize("probe_name", ["database", "disk"])
    def test_a_hanging_probe_times_out_without_breaking_siblings(
        self, tmp_path, monkeypatch, probe_name: str
    ) -> None:
        """Both async (database) and threaded (disk) probes time out independently."""
        cgroup, proc = _fake_roots(tmp_path)
        monkeypatch.setitem(server_status._PROBE_DEADLINE_OVERRIDES, probe_name, 0.01)
        monkeypatch.setattr("rootcoz.server_status.read_data_usage", lambda _p: (1, 4))
        monkeypatch.setattr(server_status, "read_sidecar", _sidecar_up)

        if probe_name == "database":
            never = asyncio.Event()

            async def stalled_database(*_args, **_kwargs) -> dict:
                await never.wait()
                return {}

            monkeypatch.setattr(server_status, "read_database", stalled_database)
        else:
            monkeypatch.setattr(server_status, "read_disk", _slow_disk)

        status = self._status(tmp_path, cgroup_root=cgroup, proc_self=proc)

        assert status[probe_name]["available"] is False
        assert "timed out" in status[probe_name]["reason"]
        assert status["cpu"]["available"] is True
        assert status["memory"]["available"] is True


# ---------------------------------------------------------------------------
# HTTP endpoint
# ---------------------------------------------------------------------------


@pytest.fixture
def client(temp_db_path):
    """Test client with an admin key, a temp database and no real probes."""
    with (
        patch.dict(
            os.environ,
            {
                "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
                "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
                "SECURE_COOKIES": "false",
                "DB_PATH": str(temp_db_path),
                "REQUIRE_APPROVAL": "false",
            },
        ),
        patch.object(storage, "DB_PATH", temp_db_path),
    ):
        clear_settings_cache()
        asyncio.run(storage.init_db())
        from rootcoz.main import app

        with TestClient(app) as test_client:
            yield test_client
        clear_settings_cache()


@pytest.fixture
def stub_probes(monkeypatch):
    """Keep the HTTP tests off /proc, cgroup and the network."""
    monkeypatch.setattr(
        server_status,
        "read_cpu",
        lambda *_a, **_k: {
            "available": True,
            "process_percent": 1.0,
            "quota_cores": 2.0,
            "period_us": 100000,
        },
    )
    monkeypatch.setattr(
        server_status,
        "read_memory",
        lambda *_a, **_k: {
            "available": True,
            "rss_bytes": 10,
            "current_bytes": 10,
            "limit_bytes": 100,
            "percent_of_limit": 10.0,
        },
    )
    monkeypatch.setattr(
        server_status,
        "read_disk",
        lambda *_a, **_k: {
            "available": True,
            "used_bytes": 75,
            "capacity_bytes": 100,
            "used_ratio": 0.75,
            "filesystem_note": "note",
            "database_bytes": 1,
            "transcripts_bytes": 1,
            "logs_bytes": 1,
        },
    )
    monkeypatch.setattr(server_status, "read_sidecar", _sidecar_up)


def _admin_cookies(client: TestClient):
    return client.post(
        "/api/auth/login",
        json={
            "username": "admin",
            "api_key": "test-admin-key-16chars",  # pragma: allowlist secret
        },
    ).cookies


class TestServerStatusEndpoint:
    def test_admin_gets_snapshot_through_sensitive_filter(
        self, client, stub_probes, monkeypatch
    ) -> None:
        from rootcoz import main as main_module

        seen: list[dict] = []
        monkeypatch.setattr(
            main_module,
            "strip_sensitive_from_response",
            lambda payload: seen.append(payload) or payload,
        )

        resp = client.get("/api/admin/server-status", cookies=_admin_cookies(client))
        assert resp.status_code == 200
        data = resp.json()
        assert data["disk"]["used_ratio"] == 0.75
        assert data["process"]["pid"] > 0
        assert data["database"]["results"] == 0
        assert [w["code"] for w in data["warnings"]] == ["disk_high"]
        assert "sse_clients" in data["activity"]
        assert "chat_turns_in_flight" in data["activity"]
        assert seen and "disk" in seen[0]

    def test_disk_probe_measures_the_resolved_transcripts_dir(
        self, client, stub_probes, monkeypatch, tmp_path
    ) -> None:
        from rootcoz import transcripts as transcripts_module

        seeded = tmp_path / "home" / ".pi" / "sidecar" / "transcripts"
        seeded.mkdir(parents=True)
        (seeded / "a.jsonl").write_text("y" * 40)
        monkeypatch.delenv("PI_SIDECAR_TRANSCRIPTS_DIR", raising=False)
        monkeypatch.setattr(
            transcripts_module, "SIDECAR_DEFAULT_TRANSCRIPTS_DIR", seeded
        )
        probed: list[Path] = []

        def _read_disk(_db_path, transcripts_dir, _log_dir):
            probed.append(transcripts_dir)
            return {
                "available": True,
                "used_ratio": 0.75,
                "transcripts_bytes": server_status._tree_size(transcripts_dir),
            }

        monkeypatch.setattr(server_status, "read_disk", _read_disk)
        resp = client.get("/api/admin/server-status", cookies=_admin_cookies(client))
        assert resp.status_code == 200
        assert probed == [seeded]
        assert resp.json()["disk"]["transcripts_bytes"] == 40

    @pytest.mark.parametrize("role", ["anonymous", "viewer"])
    def test_non_admin_is_rejected(self, client, stub_probes, role: str) -> None:
        if role == "anonymous":
            resp = client.get("/api/admin/server-status")
            assert resp.status_code in (401, 403)
            return

        client.post(
            "/api/auth/register",
            json={
                "username": "viewer1",
                "api_key": "viewer-key-16chars",  # pragma: allowlist secret
            },
        )
        cookies = client.post(
            "/api/auth/login",
            json={
                "username": "viewer1",
                "api_key": "viewer-key-16chars",  # pragma: allowlist secret
            },
        ).cookies
        resp = client.get("/api/admin/server-status", cookies=cookies)
        assert resp.status_code == 403

    def test_a_raising_probe_still_answers_200(
        self, client, stub_probes, monkeypatch
    ) -> None:
        def _boom(*_args, **_kwargs):
            raise RuntimeError("probe exploded")

        monkeypatch.setattr(server_status, "read_disk", _boom)
        resp = client.get("/api/admin/server-status", cookies=_admin_cookies(client))
        assert resp.status_code == 200
        assert resp.json()["disk"]["available"] is False
