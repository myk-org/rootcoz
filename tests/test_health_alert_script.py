"""Tests for chart/files/health-alert.sh — the script behind the chart alert CronJob.

Runs the real script with `sh` and a fixture body in METRICS_FILE (empty
SLACK_WEBHOOK_URL prints the message to stdout). Silence requires rc==0 and stdout=="".
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "chart" / "files" / "health-alert.sh"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "health-alert"


def run_script(
    *, metrics_file: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "METRICS_FILE": metrics_file,
        "METRICS_URL": "",
        "ENV_LABEL": "test",
        "SLACK_WEBHOOK_URL": "",
        **(extra_env or {}),
    }
    return subprocess.run(
        ["/bin/sh", str(SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def fixture(name: str) -> str:
    return str(FIXTURES / name)


def webhook_shim(tmp_path: Path) -> dict[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "curl"
    shim.write_text(
        '#!/bin/sh\nwhile [ $# -gt 0 ]; do\n  if [ "$1" = "--data" ]; then\n'
        '    shift\n    printf "%s" "$1" > "$CURL_DUMP"\n  fi\n  shift\ndone\n'
    )
    shim.chmod(0o755)
    return {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "SLACK_WEBHOOK_URL": "http://webhook.invalid/hook",
        "CURL_DUMP": str(tmp_path / "payload.json"),
    }


def test_unhealthy_and_all_checks_in_one_message():
    res = run_script(metrics_file=fixture("unhealthy.metrics"))
    assert res.returncode == 0
    assert res.stdout.strip().splitlines() == [
        "🔴 health: unhealthy",
        "🔴 server errors 5xx 2/20 (10.00%) above 5% threshold",
        "🔴 disk 5.4G / 6.0G (90%)",
    ]


@pytest.mark.parametrize(
    "name",
    [
        "healthy.metrics",
        "no-data-gauges.metrics",
        "server-at-threshold.metrics",
        "quiet-client-error.metrics",
        "empty-window.metrics",
        "no-class-samples.metrics",
        "client-error-only.metrics",
        "storm-below-floor.metrics",
    ],
)
def test_quiet_fixtures_stay_silent(name: str):
    res = run_script(metrics_file=fixture(name))
    assert res.returncode == 0
    assert res.stdout == ""


@pytest.mark.parametrize(
    ("name", "expected", "forbidden"),
    [
        ("disk-warn.metrics", ("⚠️", "4.5G / 6.0G (75%)"), ()),
        ("disk-crit.metrics", ("🔴", "5.4G / 6.0G (90%)"), ("4.5G",)),
    ],
)
def test_disk_thresholds(
    name: str, expected: tuple[str, ...], forbidden: tuple[str, ...]
):
    res = run_script(metrics_file=fixture(name))
    assert res.returncode == 0
    assert all(s in res.stdout for s in expected)
    assert all(s not in res.stdout for s in forbidden)


def test_unreachable_and_non_metrics_bodies_are_loud(tmp_path: Path):
    missing = run_script(metrics_file=str(tmp_path / "missing.metrics"))
    assert missing.returncode == 0 and "/metrics unreachable" in missing.stdout
    bad = run_script(metrics_file=fixture("not-metrics.metrics"))
    assert bad.returncode == 0
    assert bad.stdout.strip() == "🔴 test: metrics endpoint returned no rootcoz metrics"


@pytest.mark.parametrize(
    ("label", "chars"), [("Root\tCoz", ("\t",)), ("Root\bCoz\fX", ("\b", "\f"))]
)
def test_payload_escapes_control_characters(
    tmp_path: Path, label: str, chars: tuple[str, ...]
):
    env = {**webhook_shim(tmp_path), "ENV_LABEL": label}
    res = run_script(metrics_file=str(tmp_path / "missing.metrics"), extra_env=env)
    assert res.returncode == 0
    payload = (tmp_path / "payload.json").read_text()
    assert all(ch not in payload for ch in chars)
    assert json.loads(payload)["text"] == f"🔴 {label}: /metrics unreachable"


@pytest.mark.parametrize(
    ("name", "expected", "forbidden"),
    [
        (
            "server-error-only.metrics",
            ("server errors 5xx 3/20 (15.00%)", "above 5% threshold"),
            (),
        ),
        ("quiet-server-error.metrics", ("server errors 5xx 1/4 (25.00%)",), ()),
        (
            "no-help-comments.metrics",
            ("server errors 5xx 3/20 (15.00%)",),
            ("configuration",),
        ),
    ],
)
def test_server_error_signals(
    name: str, expected: tuple[str, ...], forbidden: tuple[str, ...]
):
    res = run_script(metrics_file=fixture(name))
    assert res.returncode == 0
    assert all(s in res.stdout for s in expected)
    assert all(s not in res.stdout for s in forbidden)


@pytest.mark.parametrize(
    ("name", "extra_env"),
    [
        ("server-error-only.metrics", {"SERVER_ERROR_PERCENT": "20"}),
        ("client-storm.metrics", {"CLIENT_ERROR_MIN_REQUESTS": "1000"}),
        ("client-storm.metrics", {"CLIENT_ERROR_PERCENT": "100"}),
        ("full-client-errors.metrics", {"CLIENT_ERROR_PERCENT": "100"}),
    ],
)
def test_thresholds_are_configurable_and_100_disables_storm(
    name: str, extra_env: dict[str, str]
):
    res = run_script(metrics_file=fixture(name), extra_env=extra_env)
    assert res.returncode == 0 and res.stdout == ""


@pytest.mark.parametrize(
    ("name", "expected", "forbidden"),
    [
        (
            "client-storm.metrics",
            ("client error storm 4xx 30/40 (75.00%)", "not an outage"),
            (),
        ),
        ("storm-at-floor.metrics", ("client error storm 4xx 3/10 (30.00%)",), ()),
        (
            "both-classes.metrics",
            ("server errors 5xx 4/20 (20.00%)", "client error storm 4xx 6/20 (30.00%)"),
            ("ℹ️",),
        ),
        (
            "storm-at-threshold.metrics",
            (
                "🔴 health: unhealthy",
                "ℹ️ client errors 4xx 10/40",
                "at or below the 25% storm threshold",
            ),
            (),
        ),
        (
            "unhealthy-client.metrics",
            ("🔴 health: unhealthy", "ℹ️ client errors 4xx 2/20", "at or below"),
            (),
        ),
        ("unhealthy-quiet-client.metrics", ("🔴 health: unhealthy",), ("ℹ️",)),
    ],
)
def test_client_error_signals(
    name: str, expected: tuple[str, ...], forbidden: tuple[str, ...]
):
    res = run_script(metrics_file=fixture(name))
    assert res.returncode == 0
    assert all(s in res.stdout for s in expected)
    assert all(s not in res.stdout for s in forbidden)


@pytest.mark.parametrize(
    ("name", "expected", "forbidden", "line_count"),
    [
        ("no-errors-total.metrics", ("🔴", "no rootcoz_errors_total"), (), 1),
        ("only-error-rate.metrics", ("🔴", "no rootcoz_errors_total"), (), 1),
        (
            "no-class-family.metrics",
            (
                "🔴 health: unhealthy",
                "🔴 disk 5.7G / 6.0G (95%)",
                "rootcoz_errors_by_class does not add up to rootcoz_errors_total",
            ),
            (),
            3,
        ),
        (
            "label-drift.metrics",
            ("rootcoz_errors_by_class does not add up to rootcoz_errors_total",),
            ("server errors 5xx", "ℹ️"),
            1,
        ),
        ("drifted-5xx-readable-4xx.metrics", ("🔴",), ("ℹ️", "client error storm"), 1),
        (
            "no-requests-total.metrics",
            ("🔴", "no usable rootcoz_requests_total"),
            ("rootcoz_errors_by_class does not add up",),
            1,
        ),
        (
            "no-requests-total-zero-errors.metrics",
            ("no usable rootcoz_requests_total",),
            (),
            1,
        ),
        (
            "nonnumeric-requests-total-zero-errors.metrics",
            ("no usable rootcoz_requests_total",),
            (),
            1,
        ),
        (
            "negative-requests-total-zero-errors.metrics",
            ("no usable rootcoz_requests_total",),
            (),
            1,
        ),
        (
            "nonnumeric-count.metrics",
            ("non-numeric rootcoz_errors_by_class",),
            ("server errors 5xx", "ℹ️"),
            1,
        ),
    ],
)
def test_an_unreadable_body_is_loud_and_keeps_the_other_checks(
    name: str, expected: tuple[str, ...], forbidden: tuple[str, ...], line_count: int
):
    res = run_script(metrics_file=fixture(name))
    assert res.returncode == 0
    assert len(res.stdout.strip().splitlines()) == line_count
    assert all(s in res.stdout for s in expected)
    assert all(s not in res.stdout for s in forbidden)


def test_hostile_count_text_never_reaches_the_message(tmp_path: Path):
    res = run_script(metrics_file=fixture("hostile-count.metrics"))
    assert (
        res.returncode == 0
        and "server errors 5xx 3/20" in res.stdout
        and "evil.example" not in res.stdout
    )
    dumped = run_script(
        metrics_file=fixture("hostile-count.metrics"), extra_env=webhook_shim(tmp_path)
    )
    assert dumped.returncode == 0
    payload = (tmp_path / "payload.json").read_text()
    assert (
        "server errors 5xx 3/20" in json.loads(payload)["text"]
        and "evil.example" not in payload
    )
