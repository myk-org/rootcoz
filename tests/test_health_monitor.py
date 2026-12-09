"""Tests for the in-process health monitor (#464).

Time is data here: every HealthSample carries its own ``now``, and the loop's
cadence is driven by an injected clock/sleep synchronised on an asyncio.Event.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from rootcoz import health_monitor as hm
from rootcoz import storage
from rootcoz.health_monitor import (
    HealthMonitor,
    HealthSample,
    Thresholds,
    collect_health_sample,
)

THRESHOLDS = Thresholds(
    health_down_seconds=300,
    error_rate=0.1,
    error_rate_seconds=600,
    stuck_analysis_seconds=7200,
)


def _settings(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "enable_health_monitor": False,
        "health_monitor_interval_seconds": 60,
        "health_alert_unhealthy_seconds": 300,
        "health_alert_error_rate_percent": 10,
        "health_alert_error_rate_seconds": 600,
        "health_alert_stuck_analysis_seconds": 7200,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _sample(
    now: float,
    *,
    health_up: int = 1,
    failing: tuple[str, ...] = (),
    rate: float = 0.0,
    requests: int = 0,
    age: int | None = None,
    age_known: bool = True,
) -> HealthSample:
    return HealthSample(
        now=now,
        health_up=health_up,
        failing_checks=failing,
        server_error_rate=rate,
        requests_in_window=requests,
        running_analysis_age_seconds=age,
        age_known=age_known,
    )


@pytest.fixture(autouse=True)
def _fresh_monitor(monkeypatch: pytest.MonkeyPatch) -> HealthMonitor:
    monitor = HealthMonitor()
    monkeypatch.setattr(hm, "health_monitor", monitor)
    return monitor


class _FakeLoop:
    """Deterministic loop harness: only the injected ``sleep`` advances time."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        step: float,
        settings: SimpleNamespace | None = None,
    ) -> None:
        self.value = 0.0
        self.step = step
        self.slices = 0
        self.calls: list[float] = []
        self.settings = settings or _settings(enable_health_monitor=True)
        self.dispatched = AsyncMock()
        monkeypatch.setattr(hm, "get_settings", lambda: self.settings)
        monkeypatch.setattr(hm, "dispatch_alert", self.dispatched)

    def now(self) -> float:
        return self.value

    async def run(
        self,
        *,
        sampler: Callable[[float], HealthSample | Awaitable[HealthSample]],
        on_slice: Callable[[], bool],
    ) -> None:
        done = asyncio.Event()

        async def _sampler() -> HealthSample:
            self.calls.append(self.value)
            result = sampler(self.value)
            return await result if asyncio.iscoroutine(result) else result

        async def _sleep(_seconds: float) -> None:
            self.slices += 1
            self.value += self.step
            await asyncio.sleep(0)
            if on_slice():
                done.set()

        task = asyncio.create_task(
            hm.run_health_monitor(sampler=_sampler, sleep=_sleep, clock=self.now)
        )
        await asyncio.wait_for(done.wait(), 2)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert task.cancelled()


def _row(status: dict[str, Any], key: str) -> dict[str, Any]:
    return next(row for row in status["conditions"] if row["key"] == key)


def test_health_down_hold_fire_recovery_and_degraded_handling(
    _fresh_monitor: HealthMonitor,
) -> None:
    """Holds for 300 s before firing once, recovers once with its own subject, ignores degraded."""
    for now in (0.0, 600.0):
        assert (
            _fresh_monitor.evaluate(
                _sample(now, health_up=1, failing=("jenkins",)), THRESHOLDS
            )
            == []
        )

    for now in (0.0, 60.0, 240.0, 299.0):
        assert (
            _fresh_monitor.evaluate(
                _sample(now, health_up=0, failing=("database",)), THRESHOLDS
            )
            == []
        )

    fired = _fresh_monitor.evaluate(
        _sample(300.0, health_up=0, failing=("database",)), THRESHOLDS
    )
    assert [(e.key, e.firing, e.held_seconds) for e in fired] == [
        ("health_down", True, 300)
    ]
    assert fired[0].subject == "[rootcoz Alert] health_down"
    assert "unhealthy for 5m" in fired[0].message()

    for now in (301.0, 360.0):
        assert (
            _fresh_monitor.evaluate(
                _sample(now, health_up=0, failing=("database",)), THRESHOLDS
            )
            == []
        )

    recovered = _fresh_monitor.evaluate(_sample(420.0), THRESHOLDS)
    assert [(e.key, e.firing, e.held_seconds) for e in recovered] == [
        ("health_down", False, 420)
    ]
    assert recovered[0].subject == "[rootcoz Recovery] health_down"
    assert "recovered after 7m" in recovered[0].message()
    assert _fresh_monitor.evaluate(_sample(480.0), THRESHOLDS) == []


def test_a_condition_that_clears_before_the_duration_never_fires(
    _fresh_monitor: HealthMonitor,
) -> None:
    """Clearing drops the arm: the next true sample starts a fresh hold."""
    assert _fresh_monitor.evaluate(_sample(0.0, health_up=0), THRESHOLDS) == []
    assert _fresh_monitor.evaluate(_sample(200.0), THRESHOLDS) == []
    assert _fresh_monitor.evaluate(_sample(210.0, health_up=0), THRESHOLDS) == []
    assert _fresh_monitor.evaluate(_sample(300.0, health_up=0), THRESHOLDS) == []
    fired = _fresh_monitor.evaluate(_sample(510.0, health_up=0), THRESHOLDS)
    assert [(e.key, e.held_seconds) for e in fired] == [("health_down", 300)]


def test_stuck_analysis_fires_on_age_threshold_and_ignores_waiting(
    _fresh_monitor: HealthMonitor,
) -> None:
    """Waiting/pending (age=None) never fires; age crossing threshold fires immediately."""
    for now in (0.0, 7200.0, 14400.0):
        assert _fresh_monitor.evaluate(_sample(now, age=None), THRESHOLDS) == []
    assert _fresh_monitor.evaluate(_sample(14460.0, age=7100), THRESHOLDS) == []

    fired = _fresh_monitor.evaluate(_sample(14520.0, age=7300), THRESHOLDS)
    assert [(e.key, e.firing) for e in fired] == [("stuck_analysis", True)]
    assert (
        fired[0].message() == "🔴 an analysis has been running for 2h 1m (threshold 2h)"
    )
    assert _fresh_monitor.evaluate(_sample(14580.0, age=7360), THRESHOLDS) == []

    recovered = _fresh_monitor.evaluate(_sample(14640.0, age=None), THRESHOLDS)
    assert [(e.key, e.firing) for e in recovered] == [("stuck_analysis", False)]
    assert (
        recovered[0].message()
        == "✅ no analysis has been running longer than the 2h threshold any more"
    )


def test_an_unknown_age_does_not_clear_a_firing_stuck_alert(
    _fresh_monitor: HealthMonitor,
) -> None:
    _fresh_monitor.evaluate(_sample(0.0, age=7300), THRESHOLDS)
    assert _fresh_monitor.state("stuck_analysis").firing
    assert _fresh_monitor.evaluate(_sample(60.0, age_known=False), THRESHOLDS) == []
    assert _fresh_monitor.state("stuck_analysis").firing
    recovered = _fresh_monitor.evaluate(_sample(120.0, age=None), THRESHOLDS)
    assert [(e.key, e.firing) for e in recovered] == [("stuck_analysis", False)]


def test_a_flapping_condition_cannot_pace_notifications(
    _fresh_monitor: HealthMonitor,
) -> None:
    firings: list[float] = []
    recoveries: list[float] = []
    for step in range(43):
        now = float(step * 60)
        up = 1 if (now % 420) >= 360 else 0
        for event in _fresh_monitor.evaluate(_sample(now, health_up=up), THRESHOLDS):
            (firings if event.firing else recoveries).append(now)
    assert firings == [float(c * 420 + 300) for c in range(6)]
    assert recoveries == [float(c * 420 + 360) for c in range(6)]


def test_thresholds_from_settings_converts_percent_to_fraction() -> None:
    """Percent is a setting, a fraction is the predicate: converted once, here."""
    thresholds = Thresholds.from_settings(_settings(health_alert_error_rate_percent=10))
    assert thresholds.error_rate == pytest.approx(0.1)
    assert thresholds.health_down_seconds == float(300)
    assert thresholds.error_rate_seconds == float(600)
    assert thresholds.stuck_analysis_seconds == float(7200)


def test_error_rate_needs_the_minimum_request_volume_and_names_its_threshold(
    _fresh_monitor: HealthMonitor,
) -> None:
    for now in range(0, 3601, 60):
        assert (
            _fresh_monitor.evaluate(
                _sample(float(now), rate=1.0, requests=1), THRESHOLDS
            )
            == []
        )

    monitor = HealthMonitor()
    for now in range(0, 540, 60):
        assert (
            monitor.evaluate(_sample(float(now), rate=0.14, requests=10), THRESHOLDS)
            == []
        )
    events = monitor.evaluate(_sample(600.0, rate=0.14, requests=10), THRESHOLDS)
    assert [(e.key, e.firing) for e in events] == [("error_rate", True)]
    assert (
        events[0].message()
        == "🔴 rootcoz server error rate 14% above the 10% threshold for 10m"
    )

    recovered = monitor.evaluate(_sample(720.0, rate=0.05, requests=10), THRESHOLDS)
    assert [(e.key, e.firing) for e in recovered] == [("error_rate", False)]
    assert (
        recovered[0].message()
        == "✅ rootcoz server error rate back below the 10% threshold after 12m"
    )

    # Below the floor no share judges either way: draining never clears a firing alert.
    monitor = HealthMonitor()
    for now in range(0, 601, 60):
        monitor.evaluate(_sample(float(now), rate=0.14, requests=10), THRESHOLDS)
    for now, rate, reqs in ((660.0, 1.0, 9), (720.0, 0.0, 0), (780.0, 0.0, 1)):
        assert (
            monitor.evaluate(_sample(now, rate=rate, requests=reqs), THRESHOLDS) == []
        )
        assert monitor.state("error_rate").firing
    assert [
        (e.key, e.firing)
        for e in monitor.evaluate(_sample(840.0, rate=0.0, requests=10), THRESHOLDS)
    ] == [("error_rate", False)]

    # An unjudgeable stretch neither starts, accrues nor clears a hold.
    monitor = HealthMonitor()
    assert monitor.evaluate(_sample(0.0, rate=0.14, requests=10), THRESHOLDS) == []
    for now in range(60, 601, 60):
        assert (
            monitor.evaluate(_sample(float(now), rate=0.0, requests=0), THRESHOLDS)
            == []
        )
    assert monitor.evaluate(_sample(660.0, rate=0.14, requests=10), THRESHOLDS) == []
    fired = monitor.evaluate(_sample(1260.0, rate=0.14, requests=10), THRESHOLDS)
    assert [(e.key, e.held_seconds) for e in fired] == [("error_rate", 600)]


async def test_a_disabled_monitor_neither_samples_nor_dispatches_and_resets_state(
    monkeypatch: pytest.MonkeyPatch, _fresh_monitor: HealthMonitor
) -> None:
    _fresh_monitor.evaluate(
        _sample(0.0, health_up=0, failing=("database",)), THRESHOLDS
    )
    assert [
        e.key
        for e in _fresh_monitor.evaluate(
            _sample(300.0, health_up=0, failing=("database",)), THRESHOLDS
        )
    ] == ["health_down"]

    loop = _FakeLoop(
        monkeypatch,
        step=5.0,
        settings=_settings(
            enable_health_monitor=False, health_monitor_interval_seconds=3600
        ),
    )
    observed: dict[str, Any] = {}

    def _on_slice() -> bool:
        if loop.slices == 3:
            observed["status"] = hm.monitor_status(now=loop.now())
            observed["calls_while_disabled"] = len(loop.calls)
            observed["dispatched_while_disabled"] = loop.dispatched.await_count
            loop.settings.enable_health_monitor = True
        return loop.slices == 6

    await loop.run(
        sampler=lambda now: _sample(now, health_up=0, failing=("database",)),
        on_slice=_on_slice,
    )

    assert (
        observed["calls_while_disabled"] == 0
        and observed["dispatched_while_disabled"] == 0
    )
    assert observed["status"]["enabled"] is False
    assert [
        (c["state"], c["held_seconds"]) for c in observed["status"]["conditions"]
    ] == [
        ("ok", None),
        ("ok", None),
        ("ok", None),
    ]
    assert len(loop.calls) == 1 and loop.dispatched.await_count == 0


@pytest.mark.parametrize("failure_mode", ["sampler", "settings"])
async def test_a_raising_sample_or_settings_read_does_not_kill_the_loop(
    monkeypatch: pytest.MonkeyPatch, _fresh_monitor: HealthMonitor, failure_mode: str
) -> None:
    loop = _FakeLoop(monkeypatch, step=60.0)
    reads = 0

    if failure_mode == "settings":

        def _flaky_settings() -> SimpleNamespace:
            nonlocal reads
            reads += 1
            if reads == 1:
                raise RuntimeError("settings store is locked")
            return loop.settings

        monkeypatch.setattr(hm, "get_settings", _flaky_settings)

    def _sampler(now: float) -> HealthSample:
        if failure_mode == "sampler" and len(loop.calls) == 1:
            raise aiosqlite.Error("database went away")
        return _sample(now, health_up=0, failing=("database",))

    await loop.run(sampler=_sampler, on_slice=lambda: bool(loop.dispatched.await_count))

    assert len(loop.calls) > 1 and _fresh_monitor.last_sample is not None
    assert loop.dispatched.await_count == 1
    assert loop.dispatched.await_args.kwargs == {
        "subject": "[rootcoz Alert] health_down",
        "bypass_throttle": True,
    }


async def test_run_loop_dispatches_transitions_and_stops_on_cancel(
    monkeypatch: pytest.MonkeyPatch, _fresh_monitor: HealthMonitor
) -> None:
    loop = _FakeLoop(monkeypatch, step=60.0)
    await loop.run(
        sampler=lambda now: _sample(now, health_up=0, failing=("database",)),
        on_slice=lambda: bool(loop.calls and loop.calls[-1] == 300.0),
    )
    assert loop.calls[:6] == [0.0, 60.0, 120.0, 180.0, 240.0, 300.0]
    assert loop.dispatched.await_count == 1
    assert loop.dispatched.await_args.args[0] == "health_monitor_health_down"
    assert loop.dispatched.await_args.kwargs == {
        "subject": "[rootcoz Alert] health_down",
        "bypass_throttle": True,
    }
    assert "unhealthy" in loop.dispatched.await_args.args[1]

    after = loop.dispatched.await_count
    await asyncio.sleep(0)
    assert loop.dispatched.await_count == after


async def test_the_sampling_cadence_is_the_interval_not_the_slice(
    monkeypatch: pytest.MonkeyPatch, _fresh_monitor: HealthMonitor
) -> None:
    loop = _FakeLoop(monkeypatch, step=5.0)
    await loop.run(sampler=_sample, on_slice=lambda: loop.slices >= 37)
    assert loop.slices >= 37 and loop.calls == [0.0, 60.0, 120.0, 180.0]


async def test_shortening_the_interval_samples_at_the_new_one(
    monkeypatch: pytest.MonkeyPatch, _fresh_monitor: HealthMonitor
) -> None:
    loop = _FakeLoop(
        monkeypatch,
        step=5.0,
        settings=_settings(
            enable_health_monitor=True, health_monitor_interval_seconds=3600
        ),
    )

    def _on_slice() -> bool:
        if loop.slices == 2:
            loop.settings.health_monitor_interval_seconds = 5
        return loop.slices >= 6

    await loop.run(sampler=_sample, on_slice=_on_slice)
    assert loop.calls[:2] == [0.0, 15.0]


def test_monitor_status_reports_holding_progress_and_stuck_age(
    _fresh_monitor: HealthMonitor,
) -> None:
    _fresh_monitor.evaluate(
        _sample(0.0, health_up=0, failing=("database",), age=7500), THRESHOLDS
    )
    status = hm.monitor_status(now=120.0)

    health_row = _row(status, "health_down")
    assert (
        health_row["state"],
        health_row["held_seconds"],
        health_row["threshold_seconds"],
    ) == ("ok", 120, 300)

    stuck_row = _row(status, "stuck_analysis")
    assert (
        stuck_row["state"],
        stuck_row["age_seconds"],
        stuck_row["age_known"],
        stuck_row["threshold_seconds"],
    ) == (
        "firing",
        7500,
        True,
        7200,
    )


async def _healthy(_settings: Any, _db_path: str) -> dict[str, Any]:
    return {"status": "healthy", "checks": {"database": {"status": "ok"}}}


async def test_collect_sample_degrades_each_source_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(_settings: Any, _db_path: str) -> dict[str, Any]:
        raise RuntimeError("health exploded")

    async def _age_err() -> str | None:
        raise aiosqlite.Error("database went away")

    monkeypatch.setattr(hm, "build_health_response", _boom)
    monkeypatch.setattr(storage, "oldest_running_analysis_started_at", _age_err)
    sample = await collect_health_sample()
    assert (
        sample.health_up,
        sample.failing_checks,
        sample.age_known,
        sample.running_analysis_age_seconds,
    ) == (
        0,
        ("health_probe",),
        False,
        None,
    )

    async def _unhealthy(_settings: Any, _db_path: str) -> dict[str, Any]:
        return {
            "status": "unhealthy",
            "checks": {"database": {"status": "error"}, "jenkins": {"status": "ok"}},
        }

    monkeypatch.setattr(hm, "build_health_response", _unhealthy)
    sample = await collect_health_sample()
    assert sample.health_up == 0 and sample.age_known is False

    async def _garbage() -> str:
        return "not-a-timestamp"

    monkeypatch.setattr(storage, "oldest_running_analysis_started_at", _garbage)
    monkeypatch.setattr(hm, "build_health_response", _healthy)
    sample = await collect_health_sample()
    assert (
        sample.health_up,
        sample.age_known,
        sample.running_analysis_age_seconds,
    ) == (1, False, None)


async def test_collect_sample_uses_the_shared_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    three_hours_ago = (
        datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=10900)
    ).strftime("%Y-%m-%d %H:%M:%S")

    async def _unhealthy(_settings: Any, _db_path: str) -> dict[str, Any]:
        return {
            "status": "unhealthy",
            "checks": {
                "database": {"status": "error", "detail": "locked"},
                "jenkins": {"status": "ok"},
            },
            "version": "9.9.9",
        }

    async def _age() -> str:
        return three_hours_ago

    monkeypatch.setattr(hm, "build_health_response", _unhealthy)
    monkeypatch.setattr(storage, "oldest_running_analysis_started_at", _age)
    sample = await collect_health_sample()

    assert sample.health_up == 0 and sample.failing_checks == ("database",)
    assert sample.running_analysis_age_seconds == pytest.approx(10900, abs=5)
    assert sample.age_known is True
    assert "9.9.9" not in repr(sample) and "version" not in repr(sample)


def test_alert_messages_never_contain_a_version_or_a_url(
    _fresh_monitor: HealthMonitor,
) -> None:
    monitor = HealthMonitor()
    runs = [
        [
            _sample(0.0, health_up=0, failing=("database", "ai_provider")),
            _sample(300.0, health_up=0, failing=("database", "ai_provider")),
        ],
        [_sample(0.0, rate=0.14, requests=10), _sample(600.0, rate=0.14, requests=10)],
        [_sample(0.0, age=7500)],
    ]
    messages: list[str] = []
    for samples in runs:
        events: list[Any] = []
        for sample in samples:
            events = monitor.evaluate(sample, THRESHOLDS)
        assert [e.firing for e in events] == [True]
        messages.append(events[0].message())

    for message in messages:
        assert "http" not in message.lower() and not re.search(r"\d+\.\d+", message)
    assert "(checks: database, ai_provider)" in messages[0]
