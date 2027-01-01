"""Tests for the structured audit trail (#379).

Two layers: the storage helpers, and ``main.record_audit`` — the single
emission point that writes the row, emits the ``[AUDIT]`` log line and keeps
secrets out of both.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import hashlib
import io
import json
import logging
import sqlite3
from compression import zstd
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from rootcoz import ai_client, main, monitoring, storage
from rootcoz.config import update_db_settings_cache
from rootcoz.encryption import encrypt_sensitive_fields
from tests.conftest import (
    admin_login,
    capture_main_logs,
    make_app_client,
    principal_state,
)

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret  # gitleaks:allow
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN_KEY}"}
_SECRET = "sk-live-0a1b2c3d0a1b2c3d"  # pragma: allowlist secret  # gitleaks:allow


@pytest.fixture
def audit_db(tmp_path, monkeypatch) -> Path:
    """Isolated, schema-initialized DB for the audit tests."""
    db_path = tmp_path / "results.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    asyncio.run(storage.init_db())
    return db_path


def _events(**filters: Any) -> list[dict[str, Any]]:
    """Synchronous read of the recorded events (endpoint tests are sync)."""
    return asyncio.run(storage.list_audit_events(**filters))["events"]


def _fake_request(
    *,
    role: str = "admin",
    is_admin: bool = False,
    headers: dict[str, str] | None = None,
    client_host: str | None = "10.0.0.7",
) -> Any:
    """Minimal stand-in for a Starlette Request on the audit code paths."""
    return SimpleNamespace(
        state=principal_state(role=role, is_admin=is_admin, authenticated=True),
        headers=headers or {},
        client=SimpleNamespace(host=client_host) if client_host else None,
    )


# --- storage round-trip ----------------------------------------------------


async def test_insert_and_list_round_trip(audit_db: Path) -> None:
    await storage.insert_audit_event(
        action="user.job_delete",
        actor="alice",
        actor_role="operator",
        target_type="job",
        target_id="job-1",
        details={"reason": "cleanup"},
    )
    await storage.insert_audit_event(
        action="auth.login",
        actor="bob",
        is_admin=True,
        actor_role="admin",
        outcome="success",
        request_ip="203.0.113.9",
    )

    result = await storage.list_audit_events()
    assert result["total"] == 2
    events = result["events"]
    # Newest first.
    assert [e["action"] for e in events] == ["auth.login", "user.job_delete"]
    login = events[0]
    assert login["actor"] == "bob"
    assert login["is_admin"] is True
    assert login["request_ip"] == "203.0.113.9"
    assert login["details"] == {}
    assert events[1]["details"] == {"reason": "cleanup"}
    assert events[1]["target_type"] == "job"
    assert events[1]["target_id"] == "job-1"


async def test_details_stored_compact_and_non_ascii_unescaped(audit_db: Path) -> None:
    """Both storage.insert_audit_event and main.record_audit store compact unescaped JSON."""
    await storage.insert_audit_event(
        action="admin.setting_persist",
        actor="alice",
        details={"key": "value", "note": "naïve"},
    )
    await main.record_audit(
        action="admin.setting_persist",
        actor="admin",
        message="Admin 'admin' stored a setting",
        details={"key": "value", "note": "naïve"},
    )
    with sqlite3.connect(audit_db) as conn:
        raws = [
            r[0]
            for r in conn.execute(
                "SELECT details FROM audit_events WHERE action = 'admin.setting_persist'"
            ).fetchall()
        ]
    assert raws == ['{"key":"value","note":"naïve"}'] * 2


async def test_details_search_covers_compact_and_legacy_rows(audit_db: Path) -> None:
    await storage.insert_audit_event(
        action="action.compact", actor="alice", details={"key": "value"}
    )
    # Pre-compact rows kept json.dumps' spaced defaults.
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "INSERT INTO audit_events (actor, action, details) VALUES ('alice', ?, ?)",
            ("action.legacy", json.dumps({"key": "value"})),
        )

    compact = await storage.list_audit_events(q='"key":"value"')
    assert sorted(event["action"] for event in compact["events"]) == [
        "action.compact",
        "action.legacy",
    ]

    # A spaced fragment matches the legacy row (and only it).
    spaced = await storage.list_audit_events(q='"key": "')
    assert [event["action"] for event in spaced["events"]] == ["action.legacy"]


@pytest.mark.parametrize(
    ("filters", "expected_action"),
    [
        ({"actor": "alice"}, "user.job_delete"),
        ({"action": "admin.setting_persist"}, "admin.setting_persist"),
        ({"target_type": "setting"}, "admin.setting_persist"),
        ({"target_id": "job-1"}, "user.job_delete"),
        ({"outcome": "denied"}, "auth.login_blocked"),
    ],
)
async def test_list_filters(
    audit_db: Path, filters: dict[str, str], expected_action: str
) -> None:
    await storage.insert_audit_event(
        action="user.job_delete", actor="alice", target_type="job", target_id="job-1"
    )
    await storage.insert_audit_event(
        action="admin.setting_persist",
        actor="admin",
        target_type="setting",
        target_id="ai_model",
    )
    await storage.insert_audit_event(
        action="auth.login_blocked",
        actor="mallory",
        outcome="denied",
    )

    result = await storage.list_audit_events(**filters)
    assert result["total"] == 1
    assert result["events"][0]["action"] == expected_action


async def test_list_pagination_date_range_and_distinct_actions(audit_db: Path) -> None:
    for index in range(5):
        await storage.insert_audit_event(
            action=f"action.{index}", actor="alice", target_id=str(index)
        )

    page = await storage.list_audit_events(limit=2, offset=1)
    assert page["total"] == 5
    assert [e["action"] for e in page["events"]] == ["action.3", "action.2"]

    oldest_id = (await storage.list_audit_events())["events"][-1]["id"]
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "UPDATE audit_events SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
            (oldest_id,),
        )
    recent = await storage.list_audit_events(date_from="2021-01-01T00:00:00")
    assert recent["total"] == 4
    assert "action.0" not in [e["action"] for e in recent["events"]]

    for _ in range(2):
        await storage.insert_audit_event(action="action.4", actor="bob")
    actions = {
        entry["action"]: entry for entry in await storage.distinct_audit_actions()
    }
    assert actions["action.4"]["count"] == 3
    assert actions["action.1"]["count"] == 1
    assert all(entry["last_seen"] for entry in actions.values())


async def test_prune_audit_events_by_cutoff(audit_db: Path) -> None:
    old = await storage.insert_audit_event(action="action.old", actor="alice")
    await storage.insert_audit_event(action="action.new", actor="alice")
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "UPDATE audit_events SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
            (old["id"],),
        )

    deleted = await storage.prune_audit_events("2021-01-01 00:00:00")
    assert deleted == 1
    remaining = await storage.list_audit_events()
    assert [e["action"] for e in remaining["events"]] == ["action.new"]


# --- record_audit ----------------------------------------------------------


async def test_record_audit_writes_row_and_log_line(
    audit_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    with capture_main_logs(caplog, logging.INFO):
        await main.record_audit(
            action="admin.user_create",
            actor="admin",
            message="Admin 'admin' created reviewer user 'carol'",
            target_type="user",
            target_id="carol",
            details={"role": "reviewer"},
            request=_fake_request(),
        )

    assert "[AUDIT] Admin 'admin' created reviewer user 'carol'" in caplog.text

    result = await storage.list_audit_events(action="admin.user_create")
    assert result["total"] == 1
    event = result["events"][0]
    assert event["actor"] == "admin"
    assert event["target_id"] == "carol"
    assert event["details"] == {"role": "reviewer"}
    assert event["outcome"] == "success"


async def test_record_audit_swallows_db_failure(
    audit_db: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The failure counter is process-wide; reset it so health tests stay hermetic.
    monkeypatch.setattr(monitoring, "_audit_write_failures", 0)
    caplog.set_level(logging.INFO)
    with (
        capture_main_logs(caplog, logging.INFO),
        patch.object(
            storage,
            "insert_audit_event",
            AsyncMock(side_effect=sqlite3.OperationalError("database is locked")),
        ),
    ):
        # Must not raise — an audit problem cannot fail the caller's action.
        await main.record_audit(
            action="auth.login",
            actor="alice",
            message="Login success: user='alice' is_admin=False",
            request=_fake_request(),
        )

    assert "Failed to persist audit event 'auth.login'" in caplog.text
    assert "[AUDIT] Login success: user='alice' is_admin=False" in caplog.text


async def test_record_audit_never_stores_swallowed_secret(
    audit_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    with capture_main_logs(caplog, logging.INFO):
        await main.record_audit(
            action="provider.key.store",
            actor="admin",
            message="Admin 'admin' stored server provider key for 'claude'",
            target_type="provider",
            target_id="claude",
            details={
                "provider": "claude",
                "api_key": _SECRET,
                "nested": {"token": _SECRET},
            },
            request=_fake_request(),
        )

    event = (await storage.list_audit_events(action="provider.key.store"))["events"][0]
    assert _SECRET not in json.dumps(event)
    # Positive control: the capture does see this logger's audit line, so the
    # absence below is a real absence and not an empty capture.
    assert (
        "[AUDIT] Admin 'admin' stored server provider key for 'claude'" in caplog.text
    )
    assert _SECRET not in caplog.text
    assert event["details"] == {"provider": "claude", "nested": {}}


def test_redact_details_drops_sensitive_names() -> None:
    redacted = main._redact_details(
        {
            "provider": "claude",
            "api_key": _SECRET,
            "jenkins_password": _SECRET,
            "github_token": _SECRET,
            "keys": ["ai_model"],
            "redacted_keys": ["jenkins_password"],
            "nested": {"secret": _SECRET, "test_name": "t"},
        }
    )
    assert redacted == {
        "provider": "claude",
        "keys": ["ai_model"],
        "redacted_keys": ["jenkins_password"],
        "nested": {"test_name": "t"},
    }


def test_audit_setting_details_flags_sensitive_keys() -> None:
    assert main._audit_setting_details("ai_model") == {
        "key": "ai_model",
        "changed": True,
    }
    assert main._audit_setting_details("jenkins_password") == {
        "key": "jenkins_password",
        "changed": True,
        "redacted": True,
    }


# --- request IP ------------------------------------------------------------


@pytest.mark.parametrize(
    ("forwarded", "expected"),
    [
        ("203.0.113.9, 10.0.0.1", "203.0.113.9"),
        ("203.0.113.9:54321", "203.0.113.9"),
        ("[2001:db8::1]:8443", "2001:db8::1"),
        ("2001:db8::1", "2001:db8::1"),
        # Anything that is not an address falls back to the socket peer.
        ("unknown", "10.0.0.7"),
        ("ghp_" + "a" * 30, "10.0.0.7"),
        ("fe80::1%eth0", "10.0.0.7"),
        ("[2001:db8::1]:99999", "10.0.0.7"),
        # Unicode digit-like chars and overlong ports are rejected before int().
        ("203.0.113.9:\u00b2", "10.0.0.7"),
        ("203.0.113.9:" + "9" * 5000, "10.0.0.7"),
        # Malformed first hop rejects the header whole (never falls through to hop 2).
        ("[203.0.113.9]:, 198.51.100.1", "10.0.0.7"),
        ("[203.0.113.9]:", "10.0.0.7"),
        ("[2001:db8::1]:", "10.0.0.7"),
        ("[2001:db8::1]:0", "10.0.0.7"),
        ("[2001:db8::1]:65536", "10.0.0.7"),
        ("[2001:db8::1]junk", "10.0.0.7"),
        ("[2001:db8::1]:8443junk", "10.0.0.7"),
        ("[2001:db8::1", "10.0.0.7"),
        ("203.0.113.9:", "10.0.0.7"),
        # Unbracketed tokens are never split at their last colon.
        ("2001:8443", "10.0.0.7"),
        ("2001:db8::1:99999", "10.0.0.7"),
        ("2001:db8::1:8443", "2001:db8::1:8443"),
    ],
)
def test_request_ip_validates_the_forwarded_address(
    forwarded: str, expected: str
) -> None:
    request = _fake_request(
        headers={"x-forwarded-for": forwarded}, client_host="10.0.0.7"
    )
    with patch.object(
        main, "get_settings", return_value=SimpleNamespace(trust_proxy_headers=True)
    ):
        assert main._audit_request_ip(request) == expected


def test_request_ip_fallbacks() -> None:
    """Untrusted proxy, absent header, missing request, or missing peer."""
    fwd_req = _fake_request(
        headers={"x-forwarded-for": "203.0.113.9"}, client_host="10.0.0.7"
    )
    with patch.object(
        main, "get_settings", return_value=SimpleNamespace(trust_proxy_headers=False)
    ):
        assert main._audit_request_ip(fwd_req) == "10.0.0.7"
        assert main._audit_request_ip(_fake_request(client_host=None)) is None
    with patch.object(
        main, "get_settings", return_value=SimpleNamespace(trust_proxy_headers=True)
    ):
        assert (
            main._audit_request_ip(_fake_request(client_host="10.0.0.7")) == "10.0.0.7"
        )
    assert main._audit_request_ip(None) is None


def test_an_overlong_forwarded_port_never_breaks_an_audited_request(
    temp_db_path: Path,
) -> None:
    """A caller-supplied port is bounded before ``int()``: no 500 after a write."""
    for client in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):
        admin_login(client)
        _seed_review_job()
        headers = {
            **_review_headers("reviewer"),
            "x-forwarded-for": "203.0.113.9:" + "9" * 5000,
        }
        response = client.put(
            f"/results/{_REVIEW_JOB}/reviewed",
            json={"test_name": "test_a", "reviewed": True},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert _events(action="review.marked")[-1]["request_ip"] == "testclient"


async def test_record_audit_stores_the_socket_peer_without_a_trusted_proxy(
    audit_db: Path,
) -> None:
    request = _fake_request(
        headers={"x-forwarded-for": "203.0.113.9"}, client_host="10.0.0.7"
    )
    with patch.object(
        main, "get_settings", return_value=SimpleNamespace(trust_proxy_headers=True)
    ):
        await main.record_audit(
            action="auth.login", actor="alice", message="m", request=request
        )
    with patch.object(
        main, "get_settings", return_value=SimpleNamespace(trust_proxy_headers=False)
    ):
        await main.record_audit(
            action="auth.login", actor="bob", message="m", request=request
        )
        await main.record_audit(
            action="auth.login",
            actor="carol",
            message="m",
            request=_fake_request(client_host=None),
        )

    events = (await storage.list_audit_events(action="auth.login"))["events"]
    by_actor = {event["actor"]: event for event in events}
    assert by_actor["alice"]["request_ip"] == "203.0.113.9"
    assert by_actor["bob"]["request_ip"] == "10.0.0.7"
    # The only genuinely unknown case: no socket peer to fall back to.
    assert by_actor["carol"]["request_ip"] is None


async def test_provider_selection_seed_records_the_request_ip(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        storage, "list_server_provider_models", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(storage, "list_free_ai_models", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        storage, "list_server_provider_key_models", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        storage, "set_server_provider_models", AsyncMock(return_value=True)
    )
    request = _fake_request(client_host="10.0.0.7")
    with patch.object(
        main, "get_settings", return_value=SimpleNamespace(trust_proxy_headers=False)
    ):
        # The catalog answer is the caller's job now (resolved before the key
        # write), so the seed is handed one instead of fetching it (#586 r7).
        await main._seed_server_provider_selection(
            "openai", "alice", request=request, catalog_models=["gpt-x"]
        )

    events = (await storage.list_audit_events(action="provider.selection_seed"))[
        "events"
    ]
    assert len(events) == 1
    assert events[0]["request_ip"] == "10.0.0.7"


# --- review toggle (#566) --------------------------------------------------

_REVIEW_JOB = "job-review-audit"


def _seed_review_job() -> None:
    asyncio.run(
        storage.save_result(
            _REVIEW_JOB,
            "http://jenkins",
            "completed",
            {
                "status": "completed",
                "summary": "",
                "failures": [
                    {
                        "test_name": "test_a",
                        "error": "err",
                        "analysis": {"classification": "CODE ISSUE"},
                    }
                ],
            },
        )
    )


def _review_headers(role: str) -> dict[str, str]:
    _, key = asyncio.run(storage.create_user(f"review-{role}", role=role))
    return {"Authorization": f"Bearer {key}"}


def test_review_toggle_audits_both_directions(app_client) -> None:
    """One row per attempt, whatever the direction (#566)."""
    _seed_review_job()
    headers = _review_headers("reviewer")

    marked = app_client.put(
        f"/results/{_REVIEW_JOB}/reviewed",
        json={"test_name": "test_a", "reviewed": True},
        headers=headers,
    )
    assert marked.status_code == 200, marked.text
    deleted = app_client.put(
        f"/results/{_REVIEW_JOB}/reviewed",
        json={"test_name": "test_a", "reviewed": False},
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text

    events = _events(target_id=_REVIEW_JOB)
    assert [event["action"] for event in events] == ["review.delete", "review.marked"]
    for event in events:
        assert event["outcome"] == "success"
        assert event["actor"] == "review-reviewer"
        assert event["target_type"] == "job"
        assert event["details"] == {
            "test_name": "test_a",
            "child_job_name": "",
            "child_build_number": 0,
        }
        assert event["request_ip"]


def test_review_refusals_audit_one_row_each(app_client) -> None:
    """Every handler refusal of the route leaves exactly one row."""
    _seed_review_job()
    asyncio.run(
        storage.save_result(
            "job-review-running", "http://jenkins", "running", {"summary": ""}
        )
    )
    asyncio.run(
        storage.save_result(
            "job-review-failed", "http://jenkins", "failed", {"summary": ""}
        )
    )
    headers = _review_headers("reviewer")
    viewer = _review_headers("viewer")
    body = {"test_name": "test_a", "reviewed": True}

    cases = [
        ("job-review-viewer", viewer, 403, "denied", "forbidden", "review-viewer"),
        ("job-review-missing", headers, 404, "failure", "not_found", "review-reviewer"),
        ("job-review-running", headers, 202, "failure", "http_202", "review-reviewer"),
        ("job-review-failed", headers, 409, "failure", "conflict", "review-reviewer"),
        (_REVIEW_JOB, headers, 400, "failure", "invalid_request", "review-reviewer"),
    ]
    for job_id, auth, status, outcome, reason, actor in cases:
        payload = (
            body if status != 400 else {"test_name": "test_missing", "reviewed": True}
        )
        response = app_client.put(
            f"/results/{job_id}/reviewed", json=payload, headers=auth
        )
        assert response.status_code == status, (job_id, response.text)
        rows = [
            event
            for event in _events(action="review.marked")
            if event["target_id"] == job_id
        ]
        assert len(rows) == 1, (job_id, rows)
        assert rows[0]["outcome"] == outcome
        assert rows[0]["actor"] == actor
        assert rows[0]["target_type"] == "job"
        # ``reason`` comes first: the refusal shape is reason + identifiers.
        assert next(iter(rows[0]["details"])) == "reason"
        assert rows[0]["details"]["reason"] == reason

    assert len(_events(action="review.marked")) == len(cases)


def test_review_pre_handler_and_value_error_refusals(app_client) -> None:
    """401/422 before the handler write no row; storage ValueError audits as 400."""
    _seed_review_job()
    headers = _review_headers("reviewer")

    assert (
        app_client.put(
            f"/results/{_REVIEW_JOB}/reviewed",
            json={"test_name": "test_a", "reviewed": True},
        ).status_code
        == 401
    )
    assert (
        app_client.put(
            f"/results/{_REVIEW_JOB}/reviewed",
            json={
                "test_name": "test_a",
                "reviewed": True,
                "child_job_name": "c" * 501,
            },
            headers=headers,
        ).status_code
        == 422
    )
    assert _events() == []

    with patch.object(
        storage, "set_reviewed", AsyncMock(side_effect=ValueError("bad scope"))
    ):
        response = app_client.put(
            f"/results/{_REVIEW_JOB}/reviewed",
            json={"test_name": "test_a", "reviewed": True},
            headers=headers,
        )
    assert response.status_code == 400, response.text
    rows = _events(action="review.marked")
    assert len(rows) == 1
    assert (rows[0]["outcome"], rows[0]["details"]["reason"]) == (
        "failure",
        "invalid_request",
    )


def test_refused_review_prevents_log_forging_and_secret_leak(
    app_client, caplog: pytest.LogCaptureFixture
) -> None:
    """An unvalidated rejection cannot inject a log line or store a secret."""
    _seed_review_job()
    headers = _review_headers("reviewer")
    viewer = _review_headers("viewer")
    secret = "ghp_" + "a" * 30  # pragma: allowlist secret

    with capture_main_logs(caplog, level=logging.DEBUG):
        forged = app_client.put(
            f"/results/{_REVIEW_JOB}/reviewed",
            json={"test_name": "test_a\r\n[AUDIT] forged", "reviewed": True},
            headers=viewer,
        )
        assert forged.status_code == 403
        leaked = app_client.put(
            f"/results/{_REVIEW_JOB}/reviewed",
            json={"test_name": secret, "reviewed": True},
            headers=headers,
        )
        assert leaked.status_code == 400, leaked.text

    lines = "\n".join(record.getMessage() for record in caplog.records).splitlines()
    # The control characters are stripped, so the forged text never starts a line.
    assert not [line for line in lines if line.startswith("[AUDIT] forged")]

    audit_lines = [line for line in lines if "[AUDIT] User '" in line]
    assert len(audit_lines) == 2
    for line in audit_lines:
        # The unvalidated test_name never reaches the audit sentence.
        assert "forged" not in line
        assert secret not in line

    rows = _events(action="review.marked")
    assert len(rows) == 2
    for row in rows:
        assert secret not in json.dumps(row)
    assert rows[0]["details"]["test_name"] == "[redacted]"
    assert rows[1]["details"]["test_name"] == "test_a[AUDIT] forged"


# --- retention pruning -----------------------------------------------------


async def test_prune_periodically_retention_and_cadence(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero retention is a no-op; positive retention prunes old rows at most daily."""
    old = await storage.insert_audit_event(action="action.old", actor="alice")
    await storage.insert_audit_event(action="action.new", actor="alice")
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "UPDATE audit_events SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
            (old["id"],),
        )
    monkeypatch.setattr(main, "_last_audit_prune_at", 0.0)
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(audit_retention_days=0, audit_max_rows=0),
    )
    assert await main.prune_audit_events_periodically() == 0
    assert main._last_audit_prune_at == 0
    assert (await storage.list_audit_events())["total"] == 2

    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(audit_retention_days=90, audit_max_rows=0),
    )
    assert await main.prune_audit_events_periodically() == 1
    assert main._last_audit_prune_at > 0
    assert [e["action"] for e in (await storage.list_audit_events())["events"]] == [
        "action.new"
    ]
    # Second call inside the 24h window is a no-op.
    assert await main.prune_audit_events_periodically() == 0


async def test_prune_failure_does_not_consume_the_daily_slot(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed prune must leave the timestamp unset so the next call retries."""
    monkeypatch.setattr(main, "_last_audit_prune_at", 0.0)
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(audit_retention_days=90, audit_max_rows=0),
    )
    with patch.object(
        storage,
        "prune_audit_events",
        AsyncMock(side_effect=sqlite3.OperationalError("database is locked")),
    ):
        assert await main.prune_audit_events_periodically() == 0
    assert main._last_audit_prune_at == 0.0

    old = await storage.insert_audit_event(action="action.old", actor="alice")
    await storage.insert_audit_event(action="action.new", actor="alice")
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "UPDATE audit_events SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
            (old["id"],),
        )
    assert await main.prune_audit_events_periodically() == 1
    assert main._last_audit_prune_at > 0


# --- migrated and new call sites -------------------------------------------


@pytest.fixture
def temp_db_path(tmp_path: Path) -> Path:
    return tmp_path / "app.db"


def test_startup_prune_respects_saved_retention(tmp_path: Path, monkeypatch) -> None:
    """A saved ``audit_retention_days=0`` (keep forever) survives a restart."""
    db_path = tmp_path / "app.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    asyncio.run(storage.init_db())
    asyncio.run(storage.set_server_setting("audit_retention_days", "0"))
    old = asyncio.run(storage.insert_audit_event(action="action.old", actor="alice"))
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE audit_events SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
            (old["id"],),
        )
    monkeypatch.setattr(main, "_last_audit_prune_at", 0.0)

    gen = make_app_client(db_path)
    next(gen)  # app startup runs the lifespan (and the startup prune)
    try:
        events = asyncio.run(storage.list_audit_events())["events"]
        assert [event["action"] for event in events] == ["action.old"]
    finally:
        with contextlib.suppress(StopIteration):
            next(gen)


async def test_log_stream_is_audited(audit_db: Path) -> None:
    request = SimpleNamespace(
        state=principal_state(role="admin", is_admin=True, username="admin"),
        headers={},
        client=None,
    )

    response = await main.stream_logs(request, lines=5, level="error")
    await response.body_iterator.aclose()

    events = (await storage.list_audit_events(action="logs.stream"))["events"]
    assert len(events) == 1
    assert events[0]["target_type"] == "logs"
    assert events[0]["actor"] == "admin"
    assert events[0]["details"] == {"lines": 5, "level": "ERROR"}


@pytest.fixture
def app_client(temp_db_path: Path):
    """App client whose env/DB patches stay active for the whole test body."""
    yield from make_app_client(temp_db_path)


def test_login_relogin_and_logout_are_audited(app_client) -> None:
    """API-key login, session re-login, and logout each emit the expected row."""
    admin_login(app_client)

    events = _events(action="auth.login")
    assert len(events) == 1
    assert (events[0]["actor"], events[0]["is_admin"], events[0]["outcome"]) == (
        "admin",
        True,
        "success",
    )
    assert events[0]["target_type"] == "user"
    assert events[0]["details"] == {"method": "api_key"}

    again = app_client.post(
        "/api/auth/login",
        json={
            "username": "admin",
            "api_key": "test-admin-key-16chars",  # pragma: allowlist secret
        },
    )
    assert again.status_code == 200, again.text
    assert [e["details"]["method"] for e in _events(action="auth.login")] == [
        "session",
        "api_key",
    ]

    logout = app_client.post("/api/auth/logout")
    assert logout.status_code == 200, logout.text
    logouts = _events(action="auth.logout")
    assert len(logouts) == 1
    assert (
        logouts[0]["actor"],
        logouts[0]["target_type"],
        logouts[0]["target_id"],
    ) == (
        "admin",
        "user",
        "admin",
    )
    assert logouts[0]["outcome"] == "success"
    assert logouts[0]["details"] == {"session_cleared": True, "idp_logout": "not_sso"}


def test_login_records_a_proxy_authenticated_caller(temp_db_path: Path) -> None:
    """An identity the trusted proxy vouched for is recorded as such."""
    for client in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):
        response = client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "api_key": "test-admin-key-16chars",  # pragma: allowlist secret
            },
            headers={"X-Forwarded-User": "sso-user"},
        )
        assert response.status_code == 200, response.text
        assert _events(action="auth.login")[0]["details"] == {"method": "proxy"}


def test_login_failure_reasons_are_distinguishable(app_client) -> None:
    """One row per refused attempt; reason follows the account, not the key (#379/#381)."""
    registered = app_client.post("/api/auth/register", json={"username": "real"})
    assert registered.status_code == 200, registered.text
    other = app_client.post("/api/auth/register", json={"username": "other"})
    assert other.status_code == 200, other.text
    other_key = other.json()["api_key"]

    overlong_name = "a" * (main._LOGIN_MAX_USERNAME_LENGTH + 5)
    for username, key in (
        ("ghost", "nobody-owns-this"),  # pragma: allowlist secret
        ("real", other_key),
        ("admin", "wrong"),  # pragma: allowlist secret
        (overlong_name, "some-key-here"),  # pragma: allowlist secret
    ):
        resp = app_client.post(
            "/api/auth/login", json={"username": username, "api_key": key}
        )
        assert resp.status_code == 401, resp.text

    events = _events(action="auth.login_failed")
    assert [e["outcome"] for e in events] == ["failure"] * 4
    assert [e["details"]["reason"] for e in events] == [
        "overlong",
        "bad_key",
        "bad_key",
        "unknown_user",
    ]
    assert events[-1]["actor"] == "ghost"


def test_a_blocked_login_names_its_reason(temp_db_path: Path) -> None:
    """A pending account that authenticates is refused with reason=blocked."""
    for client in make_app_client(temp_db_path, {"REQUIRE_APPROVAL": "true"}):
        registered = client.post("/api/auth/register", json={"username": "pending-b"})
        assert registered.status_code == 200, registered.text
        key = registered.json()["api_key"]
        asyncio.run(storage.set_user_status("pending-b", "pending"))

        blocked = client.post(
            "/api/auth/login", json={"username": "pending-b", "api_key": key}
        )
        assert blocked.status_code == 403, blocked.text

        events = _events(action="auth.login_blocked")
        assert len(events) == 1
        assert events[0]["outcome"] == "denied"
        assert events[0]["details"] == {"status": "pending", "reason": "blocked"}
        assert _events(action="auth.login") == []


@pytest.mark.parametrize(
    ("username", "register_first"),
    [
        ("attacker-1", False),
        ("real.user", True),
        (
            "0123456789abcdef0123456789abcdef",  # pragma: allowlist secret  # gitleaks:allow
            False,
        ),
    ],
)
def test_login_failure_keeps_username_verbatim(
    app_client,
    caplog: pytest.LogCaptureFixture,
    username: str,
    register_first: bool,
) -> None:
    """Unknown names, real accounts, and hex-token usernames are stored verbatim."""
    caplog.set_level(logging.INFO)
    if register_first:
        reg = app_client.post("/api/auth/register", json={"username": username})
        assert reg.status_code == 200, reg.text

    with capture_main_logs(caplog, logging.INFO):
        response = app_client.post(
            "/api/auth/login",
            json={"username": username, "api_key": "wrong"},  # pragma: allowlist secret
        )
    assert response.status_code == 401
    events = _events(action="auth.login_failed")
    assert len(events) == 1
    assert (events[0]["actor"], events[0]["target_id"]) == (username, username)
    assert f"Failed login attempt for username '{username}'" in caplog.text


def test_login_username_over_the_length_limit_is_recorded_truncated(
    app_client, caplog: pytest.LogCaptureFixture
) -> None:
    """An over-long name is refused like a bad credential, but stays visible."""
    baseline = app_client.post(
        "/api/auth/login",
        json={"username": "nobody", "api_key": "wrong"},  # pragma: allowlist secret
    )
    username = "a" * (main._LOGIN_MAX_USERNAME_LENGTH - 1) + "tail-beyond-the-limit"
    expected = f"{username[: main._LOGIN_MAX_USERNAME_LENGTH]}…"

    caplog.set_level(logging.INFO)
    with capture_main_logs(caplog, logging.INFO):
        response = app_client.post(
            "/api/auth/login",
            json={"username": username, "api_key": "wrong"},  # pragma: allowlist secret
        )
    assert response.status_code == 401
    assert response.json() == baseline.json()

    events = _events(action="auth.login_failed")
    assert len(events) == 2
    over_long = next(event for event in events if event["actor"] == expected)
    assert over_long["target_id"] == expected
    assert f"Failed login attempt for username '{expected}'" in caplog.text
    assert "tail-beyond-the-limit" not in json.dumps(events) + caplog.text
    assert "[redacted]" not in json.dumps(over_long)


def test_settings_lifecycle_is_audited(app_client) -> None:
    """Update, import, export (plain & sensitive), and reset audit without leaking secrets."""
    admin_login(app_client)

    upd = app_client.put(
        "/api/admin/settings",
        json={"settings": {"ai_model": "test-model", "jenkins_password": _SECRET}},
    )
    assert upd.status_code == 200, upd.text
    upd_ev = _events(action="settings.update")[0]
    assert upd_ev["target_type"] == "setting"
    assert upd_ev["details"] == {
        "changed_keys": ["ai_model", "jenkins_password"],
        "redacted_keys": ["jenkins_password"],
        "keys": ["ai_model", "jenkins_password"],
    }
    assert _SECRET not in json.dumps(upd_ev)

    imp = app_client.post(
        "/api/admin/settings/import",
        json={"version": 1, "settings": {"ai_call_timeout": "25"}},
    )
    assert imp.status_code == 200, imp.text
    assert _events(action="settings.import")[0]["details"] == {
        "changed_keys": ["ai_call_timeout"],
        "redacted_keys": [],
        "keys": ["ai_call_timeout"],
    }

    assert app_client.get("/api/admin/settings/export").status_code == 200
    assert (
        app_client.get(
            "/api/admin/settings/export", params={"include_sensitive": "true"}
        ).status_code
        == 200
    )
    exports = _events(action="admin.settings_export")
    assert [(e["outcome"], e["details"]) for e in exports] == [
        ("success", {"include_sensitive": True, "keys": 3}),
        ("success", {"include_sensitive": False, "keys": 2}),
    ]
    assert all(e["target_type"] == "settings" for e in exports)
    assert _SECRET not in json.dumps(exports)

    rst = app_client.delete("/api/admin/settings/ai_model")
    assert rst.status_code == 200, rst.text
    rst_ev = _events(action="settings.reset")[0]
    assert rst_ev["target_id"] == "ai_model"
    assert rst_ev["details"] == {"key": "ai_model", "changed": True}


def test_settings_update_audits_greenwave_auth_mode_change(app_client) -> None:
    """A greenwave_auth_mode switch names old/new mode only — never credentials."""
    admin_login(app_client)
    response = app_client.put(
        "/api/admin/settings",
        json={
            "settings": {
                "greenwave_auth_mode": "bearer",
                "greenwave_url": "https://waiverdb.example.com",
                "greenwave_api_token": _SECRET,
            }
        },
    )
    assert response.status_code == 200, response.text
    response = app_client.put(
        "/api/admin/settings",
        json={"settings": {"greenwave_auth_mode": "none"}},
    )
    assert response.status_code == 200, response.text

    # Newest first: the mode switch is the latest settings.update row.
    details = _events(action="settings.update")[0]["details"]
    assert details["greenwave_auth_mode_change"] == {"old": "bearer", "new": "none"}
    # The stored token never reaches the audit trail.
    assert _SECRET not in json.dumps(_events(action="settings.update"))


def test_refused_persist_writes_one_audit_row(app_client, monkeypatch) -> None:
    """A refused env→DB promotion is an attempt, and leaves exactly one row.

    The refusal is security-relevant (the value may be one the PUT path
    forbids), so the trail must show it: the reason code, the key it targeted,
    and nothing that echoes the value.
    """
    admin_login(app_client)
    secret = "sk-live-should-never-be-audited"  # pragma: allowlist secret
    monkeypatch.setenv("GREENWAVE_URL", secret)
    try:
        refused = app_client.post("/api/admin/settings/greenwave_url/persist")
    finally:
        monkeypatch.delenv("GREENWAVE_URL")
    assert refused.status_code == 400, refused.text

    events = _events(action="admin.setting_persist")
    assert len(events) == 1
    event = events[0]
    assert event["outcome"] == "failure"
    assert event["target_type"] == "setting"
    assert event["target_id"] == "greenwave_url"
    assert event["details"]["reason"] == "invalid_request"
    assert secret not in json.dumps(event)
    # Refused means NOT stored: the save happens after validation, and a
    # reordering that stored the value would still produce this audit row.
    assert asyncio.run(storage.get_server_settings()).get("greenwave_url") is None


def test_settings_reset_audits_greenwave_auth_mode_change(app_client) -> None:
    """A reset that unsets the mode names old/new — read before the delete.

    ``DELETE /api/admin/settings/{key}`` is the third route that changes the
    effective mode, alongside PUT and import, so it records the same detail.
    Building it after the delete would record the already-unset state.
    """
    admin_login(app_client)
    response = app_client.put(
        "/api/admin/settings",
        json={
            "settings": {
                "greenwave_auth_mode": "bearer",
                "greenwave_url": "https://waiverdb.example.com",
                "greenwave_api_token": _SECRET,
            }
        },
    )
    assert response.status_code == 200, response.text
    response = app_client.delete("/api/admin/settings/greenwave_auth_mode")
    assert response.status_code == 200, response.text

    details = _events(action="settings.reset")[0]["details"]
    assert details["greenwave_auth_mode_change"] == {"old": "bearer", "new": ""}
    assert details["key"] == "greenwave_auth_mode"
    assert _SECRET not in json.dumps(_events(action="settings.reset"))


def test_settings_import_audits_greenwave_auth_mode_change(app_client) -> None:
    """Import records the TRUE previous mode, not the value it just wrote.

    Regression: the audit detail was built after the save had already
    refreshed the settings cache, so the row read new -> new.
    """
    admin_login(app_client)
    response = app_client.put(
        "/api/admin/settings",
        json={
            "settings": {
                "greenwave_auth_mode": "bearer",
                "greenwave_url": "https://waiverdb.example.com",
                "greenwave_api_token": _SECRET,
            }
        },
    )
    assert response.status_code == 200, response.text
    response = app_client.post(
        "/api/admin/settings/import",
        json={
            "version": 1,
            "settings": {
                "greenwave_auth_mode": "basic",
                "greenwave_basic_user": "greenwave-user",
                "greenwave_basic_password": _SECRET,
            },
        },
    )
    assert response.status_code == 200, response.text

    details = _events(action="settings.import")[0]["details"]
    assert details["greenwave_auth_mode_change"] == {
        "old": "bearer",
        "new": "basic",
    }
    assert _SECRET not in json.dumps(_events(action="settings.import"))


def test_provider_key_store_and_promotion_are_audited(app_client) -> None:
    """Manual store and deployment promotion (accepted, rejected, 404) use distinct actions."""
    admin_login(app_client)

    @contextlib.contextmanager
    def _verify_ctx(
        provider: str, outcome: str, dep_creds: dict[str, str] | None = None
    ):
        with (
            patch.object(
                main, "_canonical_key_provider_id", AsyncMock(return_value=provider)
            ),
            patch("rootcoz.ai_client.verify_ai_key", AsyncMock(return_value=outcome)),
            patch.object(
                main,
                "_capture_key_scoped_models",
                AsyncMock(return_value=([], "unsupported")),
            ),
            patch.object(main, "_seed_server_provider_selection", AsyncMock()),
            patch(
                "rootcoz.ai_client.deployment_provider_credentials",
                lambda: dep_creds if dep_creds is not None else {},
            ),
        ):
            yield

    with _verify_ctx("claude", "rejected", {"claude": _SECRET}):
        rej = app_client.post(
            "/api/admin/server-providers/claude/store-deployment-key",
            json={"verification_model": "test-model"},
        )
    assert rej.status_code == 200 and rej.json()["ok"] is False

    with patch("rootcoz.ai_client.deployment_provider_credentials", dict):
        assert (
            app_client.post(
                "/api/admin/server-providers/claude/store-deployment-key", json={}
            ).status_code
            == 404
        )

    with _verify_ctx("claude", "accepted", {"claude": _SECRET}):
        promo = app_client.post(
            "/api/admin/server-providers/claude/store-deployment-key",
            json={"verification_model": "test-model"},
        )
    assert promo.status_code == 200 and _events(action="provider.key.store") == []

    with _verify_ctx("openai", "accepted"):
        stored = app_client.post(
            "/api/admin/server-providers",
            json={
                "provider": "openai",
                "api_key": _SECRET,
                "verification_model": "test-model",
            },
        )
    assert stored.status_code == 200, stored.text

    stores = _events(action="provider.key.store")
    assert len(stores) == 1
    assert (stores[0]["target_type"], stores[0]["target_id"], stores[0]["details"]) == (
        "provider",
        "openai",
        {"provider": "openai", "outcome": "accepted"},
    )
    promos = _events(action="provider.key.promote")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in promos] == [
        ("success", "claude", {"provider": "claude", "outcome": "accepted"}),
        ("failure", "claude", {"provider": "claude", "reason": "not_found"}),
        (
            "failure",
            "claude",
            {"provider": "claude", "reason": "verification_rejected"},
        ),
    ]
    assert _SECRET not in json.dumps(stores + promos)


def _store_rerun_job(job_id: str, failures: list[dict[str, Any]]) -> None:
    asyncio.run(
        storage.save_result(
            job_id,
            "",
            "completed",
            {
                "job_name": "my-job",
                "analysis_state": "submitted",
                "failures": failures,
                "request_params": encrypt_sensitive_fields(
                    {
                        "analysis_type": "raw",
                        "failures": [{"test_name": "t", "error_message": "e"}],
                        "ai_provider": "claude",
                        "ai_model": "test-model",
                    }
                ),
            },
        )
    )


def test_analysis_rerun_is_audited(app_client) -> None:
    """Rerun audits previous classification (when present), omits when absent, and logs failures."""
    admin_login(app_client)
    _store_rerun_job(
        "job-rerun",
        [
            {"test_name": "t1", "analysis": {"classification": "CODE"}},
            {"test_name": "t2", "analysis": {"classification": "CODE"}},
            {"test_name": "t3", "analysis": {"classification": "INFRA"}},
        ],
    )
    _store_rerun_job("job-fresh", [])
    _store_rerun_job("job-boom", [])

    body = {"ai_provider": "claude", "ai_model": "test-model"}
    with patch("rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock):
        assert (
            app_client.post("/results/job-rerun/analyze", json=body).status_code == 202
        )
        assert (
            app_client.post("/results/job-fresh/analyze", json=body).status_code == 202
        )

    with (
        patch(
            "rootcoz.main._enqueue_ci_source_analysis",
            AsyncMock(side_effect=RuntimeError("queue down")),
        ),
        pytest.raises(RuntimeError),
    ):
        app_client.post("/results/job-boom/analyze", json=body)

    by_job = {e["target_id"]: e for e in _events(action="analysis.rerun")}
    assert (by_job["job-rerun"]["actor"], by_job["job-rerun"]["outcome"]) == (
        "admin",
        "success",
    )
    assert by_job["job-rerun"]["target_type"] == "job"
    assert by_job["job-rerun"]["details"] == {
        "provider": "claude",
        "model": "test-model",
        "trigger": "manual",
        "previous_classification": "CODE",
    }
    assert by_job["job-fresh"]["details"] == {
        "provider": "claude",
        "model": "test-model",
        "trigger": "manual",
    }
    assert by_job["job-boom"]["outcome"] == "failure"


def _registered_user_session(app_client, username: str) -> dict[str, Any]:
    """Register a user and return the kwargs that call the API as them."""
    registered = app_client.post("/api/auth/register", json={"username": username})
    assert registered.status_code == 200, registered.text
    return {
        "headers": {"Authorization": ""},
        "cookies": {"rootcoz_session": registered.cookies.get("rootcoz_session")},
    }


def test_tracker_token_changes_audit_field_only(app_client) -> None:
    """Set/delete audit one row per actual change, never echoing token values."""
    session = _registered_user_session(app_client, "carol")
    token = "jira-token-0123456789abcdef"  # pragma: allowlist secret
    gl_token = (
        "glpat-token-0123456789abcdef"  # pragma: allowlist secret  # gitleaks:allow
    )

    assert (
        app_client.put(
            "/api/user/tokens",
            json={
                "jira_token": token,
                "github_token": "gh-token-0123456789",
                "gitlab_token": gl_token,
            },
            **session,
        ).status_code
        == 200
    )
    # Unchanged values and empty fields that were never set record nothing.
    assert (
        app_client.put(
            "/api/user/tokens",
            json={
                "jira_token": token,
                "github_token": "gh-token-0123456789",
                "gitlab_token": gl_token,
                "jira_sa_token": "",
            },
            **session,
        ).status_code
        == 200
    )
    assert (
        app_client.put(
            "/api/user/tokens", json={"jira_token": "", "gitlab_token": ""}, **session
        ).status_code
        == 200
    )
    # Clearing an already empty field records nothing.
    assert (
        app_client.put(
            "/api/user/tokens", json={"jira_token": "", "gitlab_token": ""}, **session
        ).status_code
        == 200
    )

    sets = _events(action="user.tracker_token_set")
    deletes = _events(action="user.tracker_token_delete")
    assert {e["details"]["field"] for e in sets} == {
        "github_token",
        "gitlab_token",
        "jira_token",
    }
    assert len(sets) == 3
    assert all((e["target_type"], e["target_id"]) == ("user", "carol") for e in sets)
    assert {e["details"]["field"] for e in deletes} == {"gitlab_token", "jira_token"}
    assert len(deletes) == 2
    stored = json.dumps(sets + deletes)
    assert (
        token not in stored
        and gl_token not in stored
        and "gh-token-0123456789" not in stored
    )


def test_tracker_token_failures_are_audited(app_client) -> None:
    """Validation (400) and storage errors each leave one failure row without leaking secrets."""
    session = _registered_user_session(app_client, "gina")
    bad_secret = "not-a-service-token"  # pragma: allowlist secret
    token = "jira-token-0123456789abcdef"  # pragma: allowlist secret

    bad = app_client.put(
        "/api/user/tokens",
        json={"jira_token": token, "jira_sa_token": bad_secret},
        **session,
    )
    assert bad.status_code == 400, bad.text

    with (
        patch.object(
            storage, "save_user_tokens", AsyncMock(side_effect=OSError("disk full"))
        ),
        pytest.raises(OSError),
    ):
        app_client.put("/api/user/tokens", json={"jira_token": token}, **session)

    saved = app_client.put("/api/user/tokens", json={"jira_token": token}, **session)
    assert saved.status_code == 200, saved.text

    events = _events(action="user.tracker_token_set")
    assert [(e["outcome"], e["details"]) for e in events] == [
        ("success", {"field": "jira_token"}),
        ("failure", {"reason": "storage_error", "fields": ["jira_token"]}),
        (
            "failure",
            {"reason": "invalid_request", "fields": ["jira_token", "jira_sa_token"]},
        ),
    ]
    assert all((e["target_type"], e["target_id"]) == ("user", "gina") for e in events)
    assert bad_secret not in json.dumps(events) and token not in json.dumps(events)


@pytest.mark.parametrize(
    "job_id", ["job-comments", "123e4567-e89b-12d3-a456-426614174000"]
)
def test_comment_add_and_delete_are_audited(app_client, job_id: str) -> None:
    """Add/delete audit without body text, keeping uuid4 job ids verbatim."""
    admin_login(app_client)
    _store_job(job_id)

    created = app_client.post(
        f"/results/{job_id}/comments",
        json={"test_name": "test_a", "comment": "body text that must not be audited"},
    )
    assert created.status_code == 201, created.text
    comment_id = created.json()["id"]

    deleted = app_client.delete(f"/results/{job_id}/comments/{comment_id}")
    assert deleted.status_code == 200, deleted.text

    adds = _events(action="comment.add")
    dels = _events(action="comment.delete")
    assert len(adds) == len(dels) == 1
    assert (adds[0]["actor"], adds[0]["outcome"], adds[0]["target_id"]) == (
        "admin",
        "success",
        job_id,
    )
    assert adds[0]["details"] == {"test_name": "test_a", "comment_id": comment_id}
    assert (dels[0]["target_type"], dels[0]["target_id"]) == (
        "comment",
        str(comment_id),
    )
    assert dels[0]["details"] == {"job_id": job_id, "test_name": "test_a"}
    assert "body text" not in json.dumps(adds + dels)


def test_comment_add_refusals_are_audited(app_client) -> None:
    """Unknown test (400) and allow-list denial (403) each leave one row."""
    admin_login(app_client)
    _store_job("job-comment")
    bad = app_client.post(
        "/results/job-comment/comments",
        json={"test_name": "not_a_test", "comment": "a note"},
    )
    assert bad.status_code == 400, bad.text

    session = _registered_user_session(app_client, "denied-user")
    with patch.object(
        main,
        "_check_allow_list",
        side_effect=main.HTTPException(status_code=403, detail="Not allowed"),
    ):
        denied = app_client.post(
            "/results/job-comment/comments",
            json={"test_name": "test_a", "comment": "a note"},
            **session,
        )
    assert denied.status_code == 403, denied.text

    events = _events(action="comment.add")
    assert [(e["outcome"], e["details"]) for e in events] == [
        ("denied", {"reason": "forbidden", "test_name": "test_a"}),
        ("failure", {"reason": "invalid_request", "test_name": "not_a_test"}),
    ]


def test_job_delete_is_audited(app_client) -> None:
    admin_login(app_client)
    _store_job("job-1", submitted_by="admin")
    assert app_client.delete("/results/job-1").status_code == 200
    events = _events(action="admin.job_delete")
    assert len(events) == 1
    assert (events[0]["target_type"], events[0]["target_id"]) == ("job", "job-1")


def test_export_push_is_audited(app_client) -> None:
    """Success, unknown job (404), and disabled exporter (400) each audit once."""
    exporter = AsyncMock()
    exporter.push = AsyncMock(
        return_value=SimpleNamespace(
            success=True, message="Pushed 2 items", details={"pushed": 2}
        )
    )
    exporter.__enter__ = lambda self: exporter
    exporter.__exit__ = lambda self, *exc: False

    admin_login(app_client)
    with (
        patch.object(
            main,
            "get_result",
            AsyncMock(return_value={"result": {"failures": [{"test_name": "t"}]}}),
        ),
        patch.object(main, "_build_export_context", AsyncMock(return_value=None)),
        patch.object(main, "_create_exporter", return_value=exporter),
        patch.object(main, "_unreviewed_failure_count", AsyncMock(return_value=0)),
    ):
        assert app_client.post("/results/job-1/push/reportportal").status_code == 200

    uid = "123e4567-e89b-12d3-a456-426614174000"
    with patch.object(main, "get_result", AsyncMock(return_value=None)):
        assert app_client.post(f"/results/{uid}/push/reportportal").status_code == 404
    assert app_client.post(f"/results/{uid}/push-reportportal").status_code == 400

    events = _events(action="export.push")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in events] == [
        ("failure", uid, {"reason": "invalid_request", "plugin": "reportportal"}),
        ("failure", uid, {"reason": "not_found", "plugin": "reportportal"}),
        (
            "success",
            "job-1",
            {"plugin": "reportportal", "pushed": 2, "outcome": "success"},
        ),
    ]


# --- one row per action for the state changes an admin investigates (#379) ---

_ANALYZE_BODY: dict[str, Any] = {
    "type": "raw",
    "failures": [
        {"test_name": "test_a", "error_message": "assert False", "stack_trace": "l1"}
    ],
    "ai_provider": "claude",
    "ai_model": "test-model",
}


def _store_job(job_id: str = "job-1", **overrides: Any) -> dict[str, Any]:
    """Store one completed job with a single failure, for the row tests."""
    result: dict[str, Any] = {
        "job_name": "my-job",
        "failures": [{"test_name": "test_a", "analysis": {}}],
        **overrides,
    }
    asyncio.run(storage.save_result(job_id, "", "completed", result))
    return result


async def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    """An enqueue that refuses the request instead of queueing a job."""
    raise main.HTTPException(status_code=422, detail="Unsupported analysis type")


def test_analysis_submit_is_audited(app_client) -> None:
    """Explicit model, resolved default model, enqueue 422, config 400, and viewer 403."""
    admin_login(app_client)

    def _submit(
        body: dict[str, Any], *, resolve: Any, enqueue: Any = None, **kw: Any
    ) -> int:
        with (
            patch.object(main, "_resolve_ai_config_allow_defer", resolve),
            patch.object(main, "_validate_peer_configs", AsyncMock(return_value=None)),
            patch.object(
                main,
                "_enqueue_ci_source_analysis",
                enqueue or AsyncMock(return_value={"job_id": "job-new"}),
            ),
        ):
            return app_client.post("/analyze", json=body, **kw).status_code

    assert (
        _submit(_ANALYZE_BODY, resolve=AsyncMock(return_value=("claude", "test-model")))
        == 202
    )
    assert (
        _submit(
            {
                "type": "raw",
                "failures": [{"test_name": "test_a", "error_message": "x"}],
            },
            resolve=AsyncMock(return_value=("claude", "server-default-model")),
            enqueue=AsyncMock(return_value={"job_id": "job-defaulted"}),
        )
        == 202
    )
    assert (
        _submit(
            _ANALYZE_BODY,
            resolve=AsyncMock(return_value=("claude", "test-model")),
            enqueue=_boom,
        )
        == 422
    )
    assert (
        _submit(
            _ANALYZE_BODY,
            resolve=AsyncMock(
                side_effect=main.HTTPException(
                    status_code=400, detail="AI provider is not configured"
                )
            ),
        )
        == 400
    )
    session = _registered_user_session(app_client, "viewer-audit")
    assert app_client.post("/analyze", json=_ANALYZE_BODY, **session).status_code == 403

    events = _events(action="analysis.submit")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in events] == [
        ("denied", None, {"ingest_only": False, "reason": "forbidden"}),
        ("failure", None, {"ingest_only": False, "reason": "invalid_request"}),
        (
            "failure",
            None,
            {
                "job_name": "raw-analysis",
                "provider": "claude",
                "model": "test-model",
                "ingest_only": False,
                "reason": "invalid_payload",
            },
        ),
        (
            "success",
            "job-defaulted",
            {
                "job_name": "raw-analysis",
                "provider": "claude",
                "model": "server-default-model",
                "ingest_only": False,
            },
        ),
        (
            "success",
            "job-new",
            {
                "job_name": "raw-analysis",
                "provider": "claude",
                "model": "test-model",
                "ingest_only": False,
            },
        ),
    ]
    assert events[-1]["actor"] == "admin" and events[-1]["target_type"] == "job"


def test_ingest_only_submit_audit_details(app_client) -> None:
    """Ingest-only submit records job_name, optional display_name, and never empty provider."""
    admin_login(app_client)
    submitted = "details-probe-1755999999"
    cases = [
        (
            "job-submitted",
            {"type": "raw", "name": "my-job"},
            {"ingest_only": True, "job_name": "my-job"},
        ),
        (
            "job-named",
            {"type": "raw", "job_name": submitted},
            {"ingest_only": True, "job_name": submitted},
        ),
        (
            "job-named-display",
            {"type": "raw", "job_name": submitted, "name": "Custom Raw Run"},
            {
                "ingest_only": True,
                "job_name": submitted,
                "display_name": "Custom Raw Run",
            },
        ),
    ]
    for job_id, extra, expected_details in cases:
        with patch.object(
            main,
            "_enqueue_ci_source_analysis",
            AsyncMock(return_value={"job_id": job_id}),
        ):
            resp = app_client.post(
                "/submit",
                json={
                    **extra,
                    "failures": [{"test_name": "test_a", "error_message": "x"}],
                },
            )
        assert resp.status_code == 202, resp.text
        event = _events(action="analysis.submit")[0]
        assert event["target_id"] == job_id
        assert event["details"] == expected_details
        assert "" not in event["details"].values()


@pytest.mark.asyncio
async def test_a_cancelled_submit_is_not_logged_as_a_success(audit_db: Path) -> None:
    """A cancelled enqueue produced no job, so it is a failure, not a success."""
    request = SimpleNamespace(
        state=principal_state(username="alice", role="admin", is_admin=True),
        headers={},
        client=None,
    )

    async def _prepare() -> tuple[str, str, str, str, Any]:
        async def _enqueue() -> dict[str, Any]:
            raise asyncio.CancelledError

        return "claude", "test-model", "raw-analysis", "raw-analysis", _enqueue

    with pytest.raises(asyncio.CancelledError):
        await main._enqueue_audited_analysis(
            request=request, ingest_only=False, prepare=_prepare
        )

    events = (await storage.list_audit_events(action="analysis.submit"))["events"]
    assert len(events) == 1
    assert (events[0]["outcome"], events[0]["target_id"]) == ("failure", None)
    assert events[0]["details"] == {
        "ingest_only": False,
        "job_name": "raw-analysis",
        "provider": "claude",
        "model": "test-model",
        "reason": "cancelled",
    }


def test_failure_re_analyze_is_audited(app_client) -> None:
    """Success, unknown failure (404), and refused rerun (400 naming parent job)."""
    admin_login(app_client)
    ok_uuid = "123e4567-e89b-12d3-a456-426614174000"
    refused_uuid = "123e4567-e89b-12d3-a456-426614174001"
    _store_job(
        "job-failure",
        failures=[{"test_name": "test_a", "id": ok_uuid, "analysis": {}}],
        request_params=encrypt_sensitive_fields(
            {"ai_provider": "claude", "ai_model": "test-model", "submitted_by": "admin"}
        ),
    )
    _store_job(
        "job-refused",
        failures=[{"test_name": "test_a", "id": refused_uuid, "analysis": {}}],
    )
    with (
        patch.object(
            main,
            "_resolve_ai_config_allow_defer",
            AsyncMock(return_value=("claude", "test-model")),
        ),
        patch.object(
            main, "_reanalyze_failure_background", AsyncMock(return_value=None)
        ),
        patch.object(main, "notify_job_status_changed"),
    ):
        assert app_client.post(f"/api/failures/{ok_uuid}/re-analyze").status_code == 202
    assert app_client.post("/api/failures/no-such-uuid/re-analyze").status_code == 404
    assert (
        app_client.post(f"/api/failures/{refused_uuid}/re-analyze").status_code == 400
    )

    events = _events(action="analysis.rerun")
    assert [
        (e["outcome"], e["target_type"], e["target_id"], e["details"]) for e in events
    ] == [
        (
            "failure",
            "job",
            "job-refused",
            {
                "reason": "invalid_request",
                "trigger": "failure",
                "failure_uuid": refused_uuid,
            },
        ),
        (
            "failure",
            "job",
            None,
            {
                "reason": "not_found",
                "trigger": "failure",
                "failure_uuid": "no-such-uuid",
            },
        ),
        (
            "success",
            "job",
            "job-failure",
            {
                "provider": "claude",
                "model": "test-model",
                "trigger": "failure",
                "failure_uuid": ok_uuid,
                "test_name": "test_a",
            },
        ),
    ]


@contextlib.contextmanager
def _github_pr_lookup(number: int, fetch: AsyncMock | None = None):
    """Patch the tracker lookups so a job's only link is GitHub PR ``o/r#<number>``."""
    fetch = fetch if fetch is not None else AsyncMock(return_value={"state": "open"})
    with (
        patch.object(
            main,
            "detect_github_prs",
            return_value=[{"owner": "o", "repo": "r", "number": number}],
        ),
        patch.object(main, "detect_github_issues", return_value=[]),
        patch.object(main, "fetch_github_pr_status", fetch),
    ):
        yield fetch


def _cached_enrichment_job_ids() -> set[str]:
    """Job ids holding a cached snapshot (cache keys carry a settings hash)."""
    return {cache_key[0] for cache_key in main._enrichments_cache}


def _seed_comment(job_id: str, comment: str) -> None:
    """Store one completed job carrying a single comment, for the enrichment tests."""
    _store_job(job_id)
    asyncio.run(
        storage.add_comment(
            job_id=job_id, test_name="test_a", comment=comment, username="admin"
        )
    )


def _use_jira_oauth_settings() -> main.Settings:
    """Configure a resolvable SA-mode Jira connection, as Server Settings would."""
    update_db_settings_cache(
        {
            "jira_auth_mode": "oauth",
            "jira_oauth_client_secret": "ATOA-test-secret",  # pragma: allowlist secret
            "atlassian_oauth_client_id": "test-client-id",
            "atlassian_oauth_cloud_id": "2b9e35e3-6bd3-4cec-b838-f4249ee02432",
            "jira_site_url": "https://myorg.atlassian.net",
            "jira_project_key": "PROJ",
        }
    )
    settings = main.get_settings()
    assert settings.jira_enabled
    return settings


def test_comment_enrich_audit_behaviour(app_client) -> None:
    """Success reads are not audited; 403 refusal and internal error each audit once."""
    admin_login(app_client)
    _seed_comment("job-enrich", "see https://github.com/o/r/pull/1")
    with _github_pr_lookup(1):
        ok = app_client.get("/results/job-enrich/enrich-comments")
    assert ok.status_code == 200
    assert ok.json() == {
        "enrichments": {
            "1": [{"type": "github_pr", "key": "o/r#1", "status": {"state": "open"}}]
        },
        "failed": False,
    }
    assert _events(action="comment.enrich") == []

    with patch.object(
        main,
        "_check_allow_list",
        side_effect=main.HTTPException(status_code=403, detail="Not allowed"),
    ):
        assert app_client.get("/results/job-enrich/enrich-comments").status_code == 403

    with (
        patch.object(
            storage,
            "get_comments_for_job",
            AsyncMock(side_effect=RuntimeError("db down")),
        ),
        pytest.raises(RuntimeError),
    ):
        app_client.get("/results/job-enrich-fail/enrich-comments")

    events = _events(action="comment.enrich")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in events] == [
        (
            "failure",
            "job-enrich-fail",
            {"reason": "internal_error", "job_id": "job-enrich-fail"},
        ),
        ("denied", "job-enrich", {"reason": "forbidden", "job_id": "job-enrich"}),
    ]


def test_comment_enrich_cache_hit_expiry_and_bound(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cache serves hits within TTL, prunes expired entries on write, and caps total size."""
    admin_login(app_client)
    _seed_comment("job-enrich-cached", "see https://github.com/o/r/pull/2")
    fetch = AsyncMock(return_value={"state": "open"})
    with _github_pr_lookup(2, fetch):
        first = app_client.get("/results/job-enrich-cached/enrich-comments")
        second = app_client.get("/results/job-enrich-cached/enrich-comments")
    assert first.status_code == 200 and second.json() == first.json()
    assert fetch.await_count == 1

    # Expired entry is pruned when a new entry is written.
    _store_job("job-enrich-prune")
    expired = main._time.monotonic() - main._ENRICHMENTS_TTL_SECONDS - 1
    main._enrichments_cache[("job-already-gone", "fp")] = (
        expired,
        main.EnrichmentSnapshot(),
    )
    assert (
        app_client.get("/results/job-enrich-prune/enrich-comments").status_code == 200
    )
    assert "job-already-gone" not in _cached_enrichment_job_ids()
    assert "job-enrich-prune" in _cached_enrichment_job_ids()

    # Cache stays bounded by evicting the oldest entry.
    monkeypatch.setattr(main, "_ENRICHMENTS_CACHE_MAX_ENTRIES", 3, raising=False)
    main._enrichments_cache.clear()
    _store_job("job-enrich-cap")
    now = main._time.monotonic()
    for i in range(3):
        main._enrichments_cache[(f"job-unknown-{i}", "fp")] = (now - i, {})
    assert app_client.get("/results/job-enrich-cap/enrich-comments").status_code == 200
    assert len(main._enrichments_cache) == 3
    assert "job-enrich-cap" in _cached_enrichment_job_ids()
    assert "job-unknown-2" not in _cached_enrichment_job_ids()


def test_comment_enrich_failures_are_not_cached(app_client) -> None:
    """Storage errors, badge-less lookups, and Jira OAuth errors retry; GH-only jobs still cache."""
    admin_login(app_client)

    # 1. Storage exception is not cached.
    _store_job("job-enrich-retry")
    collect = AsyncMock(side_effect=[RuntimeError("db down"), []])
    with patch.object(storage, "get_comments_for_job", collect):
        with pytest.raises(RuntimeError):
            app_client.get("/results/job-enrich-retry/enrich-comments")
        ok = app_client.get("/results/job-enrich-retry/enrich-comments")
    assert ok.status_code == 200 and ok.json() == {"enrichments": {}, "failed": False}
    assert collect.await_count == 2

    # 2. Failed GitHub badge lookup is not cached.
    _seed_comment("job-enrich-badge", "see https://github.com/o/r/pull/4")
    fetch = AsyncMock(side_effect=[None, {"state": "open"}])
    with _github_pr_lookup(4, fetch):
        first = app_client.get("/results/job-enrich-badge/enrich-comments")
        second = app_client.get("/results/job-enrich-badge/enrich-comments")
    assert first.json() == {"enrichments": {}, "failed": True}
    assert second.json() == {
        "enrichments": {
            "1": [{"type": "github_pr", "key": "o/r#4", "status": {"state": "open"}}]
        },
        "failed": False,
    }
    assert fetch.await_count == 2

    # 3. Jira OAuth setup error is not cached for Jira-referencing jobs,
    #    but does not prevent caching a GitHub-only job.
    settings = _use_jira_oauth_settings()
    _seed_comment("job-enrich-jira", "see PROJ-7")
    complete = AsyncMock(side_effect=main.JiraOAuthMintError("mint failed"))
    with patch.object(main, "complete_jira_connection", complete):
        r1 = asyncio.run(main._collect_comment_enrichments("job-enrich-jira", settings))
        r2 = asyncio.run(main._collect_comment_enrichments("job-enrich-jira", settings))
    assert r1 == r2 == {} and complete.await_count == 2
    assert "job-enrich-jira" not in _cached_enrichment_job_ids()

    _seed_comment("job-enrich-gh-only", "see https://github.com/o/r/pull/9")
    gh_fetch = AsyncMock(return_value={"state": "open"})
    with (
        patch.object(
            main,
            "complete_jira_connection",
            AsyncMock(side_effect=main.JiraOAuthMintError("mint failed")),
        ),
        _github_pr_lookup(9, gh_fetch),
    ):
        g1 = asyncio.run(
            main._collect_comment_enrichments("job-enrich-gh-only", settings)
        )
        g2 = asyncio.run(
            main._collect_comment_enrichments("job-enrich-gh-only", settings)
        )
    assert g1 == g2 and next(iter(g1.values()))[0]["status"] == {"state": "open"}
    assert gh_fetch.await_count == 1


def test_comment_enrich_mid_collect_invalidation_is_not_overwritten(app_client) -> None:
    """A comment added mid-collect must not be hidden by the older snapshot."""
    admin_login(app_client)
    _seed_comment("job-enrich-race", "see https://github.com/o/r/pull/3")

    async def _comment_added_while_looking_up(*_args: Any, **_kwargs: Any) -> Any:
        main.notify_comments_changed("job-enrich-race")
        return {"state": "open"}

    fetch = AsyncMock(side_effect=_comment_added_while_looking_up)
    with _github_pr_lookup(3, fetch):
        first = app_client.get("/results/job-enrich-race/enrich-comments")
        second = app_client.get("/results/job-enrich-race/enrich-comments")

    assert first.status_code == 200 and second.json() == first.json()
    assert "job-enrich-race" not in _cached_enrichment_job_ids()
    assert fetch.await_count == 2


@pytest.mark.parametrize("cancel_first", [False, True])
def test_comment_enrich_concurrent_loads_and_cancelled_reader(
    app_client, cancel_first: bool
) -> None:
    """Concurrent loads share one collection; cancelling one reader keeps it alive."""
    admin_login(app_client)
    job_id = "job-enrich-cancelled" if cancel_first else "job-enrich-shared"
    pr_num = 6 if cancel_first else 5
    _seed_comment(job_id, f"see https://github.com/o/r/pull/{pr_num}")

    async def _run() -> tuple[Any, int]:
        started, release = asyncio.Event(), asyncio.Event()

        async def _slow_fetch(*_args: Any, **_kwargs: Any) -> Any:
            started.set()
            await release.wait()
            return {"state": "open"}

        fetch = AsyncMock(side_effect=_slow_fetch)
        with _github_pr_lookup(pr_num, fetch):
            first = asyncio.create_task(
                main._collect_comment_enrichments(job_id, main.get_settings())
            )
            await started.wait()
            second = asyncio.create_task(
                main._collect_comment_enrichments(job_id, main.get_settings())
            )
            await asyncio.sleep(0)
            if cancel_first:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                release.set()
                return await second, fetch.await_count
            release.set()
            r1, r2 = await first, await second
            assert r1 == r2
            return r2, fetch.await_count

    result, calls = asyncio.run(_run())
    assert result == {
        "1": [
            {"type": "github_pr", "key": f"o/r#{pr_num}", "status": {"state": "open"}}
        ]
    }
    assert calls == 1


def test_comment_enrich_cache_follows_jira_settings_and_tls(app_client) -> None:
    """Changing enable_jira or jira_oauth_ssl_verify invalidates/splits the cache key."""
    admin_login(app_client)
    _use_jira_oauth_settings()
    _seed_comment("job-enrich-settings", "see PROJ-10")
    fetch = AsyncMock(return_value="Open")
    with (
        patch.object(
            main, "complete_jira_connection", AsyncMock(side_effect=lambda c: c)
        ),
        patch.object(main, "fetch_jira_ticket_status", fetch),
    ):
        update_db_settings_cache({"jira_oauth_ssl_verify": "false"})
        unverified = asyncio.run(
            main._collect_comment_enrichments(
                "job-enrich-settings", main.get_settings()
            )
        )
        update_db_settings_cache({"jira_oauth_ssl_verify": "true"})
        verified = asyncio.run(
            main._collect_comment_enrichments(
                "job-enrich-settings", main.get_settings()
            )
        )
        assert verified == unverified
        assert verified["1"][0]["status"] == "Open"
        assert fetch.await_count == 2

        update_db_settings_cache({"enable_jira": "false"})
        disabled = app_client.get("/results/job-enrich-settings/enrich-comments")
    assert disabled.status_code == 200
    assert disabled.json() == {"enrichments": {}, "failed": False}
    assert fetch.await_count == 2


def test_comment_enrich_cache_eviction_on_delete(app_client) -> None:
    """Single and bulk deletes evict cached badges, and bulk deletes evict before cleanup."""
    admin_login(app_client)
    fetch = AsyncMock(return_value={"state": "open"})
    for job_id in ("job-enrich-gone", "job-enrich-gone-bulk", "job-enrich-bulk-fast"):
        _seed_comment(job_id, "see https://github.com/o/r/pull/8")
    with _github_pr_lookup(8, fetch):
        for job_id in (
            "job-enrich-gone",
            "job-enrich-gone-bulk",
            "job-enrich-bulk-fast",
        ):
            assert (
                app_client.get(f"/results/{job_id}/enrich-comments").status_code == 200
            )
            assert job_id in _cached_enrichment_job_ids()

        assert app_client.delete("/results/job-enrich-gone").status_code == 200
        assert (
            app_client.request(
                "DELETE",
                "/api/results/bulk",
                json={"job_ids": ["job-enrich-gone-bulk"]},
            ).status_code
            == 200
        )

    assert "job-enrich-gone" not in _cached_enrichment_job_ids()
    assert "job-enrich-gone-bulk" not in _cached_enrichment_job_ids()

    still_cached_during_cleanup: list[set[str]] = []

    async def _observe(*_args: Any, **_kwargs: Any) -> None:
        still_cached_during_cleanup.append(_cached_enrichment_job_ids())

    with patch.object(
        main, "_unlink_reanalysis_origins", AsyncMock(side_effect=_observe)
    ):
        resp = app_client.request(
            "DELETE",
            "/api/results/bulk",
            json={"job_ids": ["job-enrich-bulk-fast"]},
        )
    assert resp.status_code == 200, resp.text
    assert still_cached_during_cleanup == [set()]


def test_pattern_override_is_audited(app_client) -> None:
    """Initial override, from->to after classification, and unknown test refusal (400)."""
    admin_login(app_client)
    _store_job("job-pattern")

    assert (
        app_client.put(
            "/results/job-pattern/override-pattern",
            json={"test_name": "test_a", "pattern": "FLAKY"},
        ).status_code
        == 200
    )
    assert (
        app_client.post(
            "/history/classify",
            json={
                "test_name": "test_a",
                "classification": "FLAKY",
                "job_id": "job-pattern",
            },
        ).status_code
        == 201
    )
    assert (
        app_client.put(
            "/results/job-pattern/override-pattern",
            json={"test_name": "test_a", "pattern": "REGRESSION"},
        ).status_code
        == 200
    )
    assert (
        app_client.put(
            "/results/job-pattern/override-pattern",
            json={"test_name": "not_a_test", "pattern": "FLAKY"},
        ).status_code
        == 400
    )

    events = _events(action="pattern.override")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in events] == [
        (
            "failure",
            "job-pattern",
            {
                "reason": "invalid_request",
                "test_name": "not_a_test",
                "pattern": "FLAKY",
            },
        ),
        (
            "success",
            "job-pattern",
            {"test_name": "test_a", "from": "FLAKY", "to": "REGRESSION"},
        ),
        ("success", "job-pattern", {"test_name": "test_a", "to": "FLAKY"}),
    ]


def test_classification_override_is_audited(app_client) -> None:
    """Records from->to, blank test_name refusal (400), and child-job previous pattern."""
    admin_login(app_client)
    _store_job("job-classify")
    _store_job("job-child")
    asyncio.run(
        storage.set_test_classification(
            test_name="test_a",
            classification="FLAKY",
            job_id="job-child",
            job_name="child-job",
            child_build_number=7,
            visible=1,
        )
    )

    for payload, expected_status in (
        (
            {
                "test_name": "test_a",
                "classification": "FLAKY",
                "job_id": "job-classify",
            },
            201,
        ),
        (
            {
                "test_name": "test_a",
                "classification": "REGRESSION",
                "job_id": "job-classify",
            },
            201,
        ),
        ({"test_name": " ", "classification": "FLAKY", "job_id": "job-classify"}, 400),
        (
            {
                "test_name": "test_a",
                "classification": "REGRESSION",
                "job_id": "job-child",
                "job_name": "child-job",
                "child_build_number": 7,
            },
            201,
        ),
    ):
        assert (
            app_client.post("/history/classify", json=payload).status_code
            == expected_status
        )

    events = _events(action="classification.override")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in events] == [
        (
            "success",
            "job-child",
            {"test_name": "test_a", "from": "FLAKY", "to": "REGRESSION"},
        ),
        (
            "failure",
            "job-classify",
            {"reason": "invalid_request", "test_name": "", "to": "FLAKY"},
        ),
        (
            "success",
            "job-classify",
            {"test_name": "test_a", "from": "FLAKY", "to": "REGRESSION"},
        ),
        (
            "success",
            "job-classify",
            {"test_name": "test_a", "from": "", "to": "FLAKY"},
        ),
    ]


def test_tags_set_is_audited(app_client) -> None:
    """Success (dedup/lowercase), unknown job 404, malformed JSON, and non-object 400."""
    admin_login(app_client)
    _store_job("job-tags")

    assert (
        app_client.put(
            "/results/job-tags/tags", json={"tags": ["Foo", "bar", "foo"]}
        ).status_code
        == 200
    )
    assert (
        app_client.put("/results/no-job/tags", json={"tags": ["foo"]}).status_code
        == 404
    )
    assert (
        app_client.put(
            "/results/job-tags/tags",
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        ).status_code
        == 400
    )
    assert app_client.put("/results/job-tags/tags", json=["foo"]).status_code == 400

    events = _events(action="job.tags_set")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in events] == [
        ("failure", "job-tags", {"reason": "invalid_request"}),
        ("failure", "job-tags", {"reason": "invalid_request"}),
        ("failure", "no-job", {"reason": "not_found"}),
        (
            "success",
            "job-tags",
            {"added": ["foo", "bar"], "removed": [], "tags": ["foo", "bar"]},
        ),
    ]


def test_job_metadata_set_and_delete_are_audited(app_client) -> None:
    """Single set/delete (with cleared keys & empty delete), 404, storage error, and bulk."""
    admin_login(app_client)

    assert (
        app_client.put(
            "/api/jobs/my-job/metadata",
            json={"team": "core", "tier": "1", "labels": ["a"]},
        ).status_code
        == 200
    )
    assert app_client.delete("/api/jobs/my-job/metadata").status_code == 200
    assert app_client.put("/api/jobs/empty-job/metadata", json={}).status_code == 200
    assert app_client.delete("/api/jobs/empty-job/metadata").status_code == 200
    assert app_client.delete("/api/jobs/no-job/metadata").status_code == 404

    with (
        patch.object(
            storage, "set_job_metadata", AsyncMock(side_effect=RuntimeError("db down"))
        ),
        pytest.raises(RuntimeError),
    ):
        app_client.put("/api/jobs/my-job/metadata", json={"team": "core"})

    assert (
        app_client.put(
            "/api/jobs/metadata/bulk",
            json={"items": [{"job_name": "j1"}, {"job_name": "j2"}]},
        ).status_code
        == 200
    )
    assert (
        app_client.put(
            "/api/jobs/metadata/bulk", json={"items": [{"job_name": ""}]}
        ).status_code
        == 422
    )

    sets = _events(action="job.metadata_set")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in sets] == [
        ("failure", None, {"reason": "invalid_payload", "bulk": True, "count": 1}),
        ("success", None, {"bulk": True, "count": 2, "keys": []}),
        ("failure", "my-job", {"reason": "internal_error"}),
        ("success", "empty-job", {"keys": []}),
        ("success", "my-job", {"keys": ["labels", "team", "tier"]}),
    ]
    dels = _events(action="job.metadata_delete")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in dels] == [
        ("failure", "no-job", {"reason": "not_found"}),
        ("success", "empty-job", {"cleared": {}}),
        (
            "success",
            "my-job",
            {"cleared": {"team": "core", "tier": "1", "labels": ["a"]}},
        ),
    ]


def test_tracked_in_set_and_delete_are_audited(app_client) -> None:
    """Tracks added vs updated, strips URL, and audits delete + unknown-link 404."""
    admin_login(app_client)
    _store_job("job-tracked")

    first = app_client.put(
        "/results/job-tracked/tracked-in",
        json={"test_name": "test_a", "url": "https://github.com/o/r/issues/1"},
    )
    assert first.status_code == 200, first.text
    link_id = first.json()["id"]
    assert (
        app_client.put(
            "/results/job-tracked/tracked-in",
            json={"test_name": "test_a", "url": "https://github.com/o/r/issues/1"},
        ).status_code
        == 200
    )
    assert (
        app_client.put(
            "/results/job-tracked/tracked-in",
            json={"test_name": "test_a", "url": "https://github.com/o/r/issues/2"},
        ).status_code
        == 200
    )
    assert (
        app_client.delete(f"/results/job-tracked/tracked-in/{link_id}").status_code
        == 200
    )
    assert app_client.delete("/results/job-tracked/tracked-in/4242").status_code == 404

    sets = _events(action="tracked_in.set")
    assert [e["details"]["changed"] for e in sets] == ["added", "updated", "added"]
    assert sets[-1]["target_id"] == "job-tracked"
    assert sets[-1]["details"] == {
        "test_name": "test_a",
        "type": "github",
        "link_id": link_id,
        "changed": "added",
    }
    assert "github.com" not in json.dumps(sets)

    dels = _events(action="tracked_in.delete")
    assert [(e["outcome"], e["details"]) for e in dels] == [
        ("failure", {"reason": "not_found", "link_id": 4242}),
        (
            "success",
            {
                "link_id": link_id,
                "type": "github",
                "test_name": "test_a",
                "changed": "cleared",
            },
        ),
    ]


def test_feedback_create_is_audited(app_client) -> None:
    """Success, missing token (400), and upstream 503->502 all audit without leaking body/token."""
    admin_login(app_client)
    token = "gh-token-0123456789"  # pragma: allowlist secret
    body_text = "body text that must not be audited"

    with (
        patch.object(
            storage, "get_user_tokens", AsyncMock(return_value={"github_token": token})
        ),
        patch.object(
            main,
            "create_github_issue",
            AsyncMock(
                return_value={
                    "url": "https://github.com/o/r/issues/7",
                    "number": 7,
                    "title": "A title",
                }
            ),
        ),
    ):
        ok = app_client.post(
            "/api/feedback/create",
            json={"title": "A title", "body": body_text, "labels": ["feedback"]},
        )
    assert ok.status_code == 201, ok.text

    with patch.object(storage, "get_user_tokens", AsyncMock(return_value={})):
        assert (
            app_client.post(
                "/api/feedback/create", json={"title": "A title", "body": body_text}
            ).status_code
            == 400
        )

    req = httpx.Request("POST", "https://api.github.com/repos/o/r/issues")
    exc = httpx.HTTPStatusError(
        "GitHub returned 503",
        request=req,
        response=httpx.Response(503, json={"message": "Server Error"}, request=req),
    )
    with (
        patch.object(
            storage, "get_user_tokens", AsyncMock(return_value={"github_token": token})
        ),
        patch.object(main, "create_github_issue", AsyncMock(side_effect=exc)),
    ):
        assert (
            app_client.post(
                "/api/feedback/create",
                json={"title": "A title", "body": body_text, "labels": ["feedback"]},
            ).status_code
            == 502
        )

    events = _events(action="feedback.create")
    assert [
        (e["outcome"], e["target_type"], e["target_id"], e["details"]) for e in events
    ] == [
        (
            "failure",
            "feedback",
            None,
            {
                "reason": "upstream_failure",
                "kind": "github_issue",
                "upstream_status": 503,
            },
        ),
        (
            "failure",
            "feedback",
            None,
            {"reason": "invalid_request", "kind": "github_issue"},
        ),
        (
            "success",
            "feedback",
            "7",
            {
                "kind": "github_issue",
                "issue_number": 7,
                "issue_url": "https://github.com/o/r/issues/7",
            },
        ),
    ]
    stored = json.dumps(events)
    assert (
        body_text not in stored and token not in stored and "Server Error" not in stored
    )


def test_global_model_refresh_is_audited(app_client) -> None:
    admin_login(app_client)
    sidecar = SimpleNamespace(refresh_models=AsyncMock(return_value={"claude": []}))
    with (
        patch("pi_sidecar_client.get_sidecar_client", return_value=sidecar),
        patch.object(main, "update_model_catalog"),
        patch.object(
            main, "build_friendly_catalog", return_value={"claude": [], "openai": []}
        ),
        patch.object(
            main, "capture_deployment_provider_listings", AsyncMock(return_value={})
        ),
    ):
        assert app_client.post("/api/admin/ai-models/refresh").status_code == 200

    failing = SimpleNamespace(
        refresh_models=AsyncMock(side_effect=RuntimeError("sidecar down"))
    )
    with patch("pi_sidecar_client.get_sidecar_client", return_value=failing):
        assert app_client.post("/api/admin/ai-models/refresh").status_code == 502

    events = _events(action="provider.models_refresh")
    assert [(e["outcome"], e["details"]) for e in events] == [
        ("failure", {"reason": "upstream_failure", "scope": "all"}),
        ("success", {"scope": "all", "provider_count": 2}),
    ]


def test_audit_export_is_audited_with_its_filters(
    app_client, temp_db_path: Path
) -> None:
    admin_login(app_client)
    _clear_audit(temp_db_path)
    for _ in range(2):
        asyncio.run(storage.insert_audit_event(action="action.x", actor="alice"))

    response = app_client.get(
        "/api/admin/audit/export", params={"format": "csv", "action": "action.x"}
    )
    assert response.status_code == 200, response.text
    assert len(response.text.strip().splitlines()) == 3  # header + two rows

    events = _events(action="audit.export")
    assert len(events) == 1
    assert (events[0]["actor"], events[0]["outcome"]) == ("admin", "success")
    assert events[0]["details"] == {
        "format": "csv",
        "filters": {"action": ["action.x"]},
        "count": 2,
    }


def test_the_new_rows_never_carry_a_secret_or_a_comment_body(app_client) -> None:
    """The trail may name what changed; it must never carry what was written."""
    admin_login(app_client)
    _store_job("job-secrets")
    token = "jira-token-0123456789abcdef"  # pragma: allowlist secret
    api_key = "sk-live-0a1b2c3d0a1b2c3d"  # pragma: allowlist secret  # gitleaks:allow
    comment = "comment body that must not be audited"

    session = _registered_user_session(app_client, "erin")
    assert (
        app_client.put(
            "/api/user/tokens", json={"jira_token": token}, **session
        ).status_code
        == 200
    )
    assert (
        app_client.post(
            "/results/job-secrets/comments",
            json={"test_name": "test_a", "comment": comment},
        ).status_code
        == 201
    )
    with (
        patch.object(
            main, "supported_key_providers", AsyncMock(return_value=["openai"])
        ),
        patch.object(ai_client, "verify_ai_key", AsyncMock(return_value="rejected")),
    ):
        app_client.put(
            "/api/user/ai-credentials/openai",
            json={"api_key": api_key, "model": "gpt-4o"},
            **session,
        )

    stored = json.dumps(_events())
    assert token not in stored and api_key not in stored and comment not in stored


async def _setup_ai_cred_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    providers: list[str],
    registered: set[str] | None = None,
) -> Any:
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "ai.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    monkeypatch.setattr(
        main, "supported_key_providers", AsyncMock(return_value=providers)
    )
    if registered is not None:
        monkeypatch.setattr(
            main, "registered_provider_ids", AsyncMock(return_value=registered)
        )
    return SimpleNamespace(
        state=principal_state(username="alice", role="admin", is_admin=True),
        headers={},
        client=None,
    )


@pytest.mark.asyncio
async def test_ai_credential_set_tracks_replacement_and_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Add vs rotation is distinguished; distinct-case provider names do not collide (#379)."""
    request = await _setup_ai_cred_env(
        tmp_path, monkeypatch, ["openai", "Foo", "foo"], {"Foo", "foo"}
    )
    monkeypatch.setattr(ai_client, "verify_ai_key", AsyncMock(return_value="accepted"))

    for provider, key in (
        ("openai", "first-key-000000"),  # pragma: allowlist secret
        ("openai", "second-key-111111"),  # pragma: allowlist secret
        ("Foo", "third-key-222222"),  # pragma: allowlist secret
        ("foo", "fourth-key-333333"),  # pragma: allowlist secret
    ):
        await main.set_user_ai_credential(
            provider, main.AiCredentialInput(api_key=key, model="gpt-4o"), request
        )

    events = (await storage.list_audit_events(action="user.ai_credential_set"))[
        "events"
    ]
    assert [e["details"] for e in events] == [
        {"provider": "foo", "model": "gpt-4o", "replaced": False},
        {"provider": "Foo", "model": "gpt-4o", "replaced": False},
        {"provider": "openai", "model": "gpt-4o", "replaced": True},
        {"provider": "openai", "model": "gpt-4o", "replaced": False},
    ]
    assert all(e["outcome"] == "success" for e in events)
    stored = json.dumps(events)
    assert "first-key-000000" not in stored and "second-key-111111" not in stored


@pytest.mark.asyncio
async def test_ai_credential_failures_are_each_audited_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every failure path leaves one row naming provider (and model on rejection)."""
    request = await _setup_ai_cred_env(tmp_path, monkeypatch, ["openai"])
    key = "valid-key-000000"  # pragma: allowlist secret

    with pytest.raises(main.HTTPException):
        await main.set_user_ai_credential(
            "openai", main.AiCredentialInput(api_key=key, model=" "), request
        )

    monkeypatch.setattr(ai_client, "verify_ai_key", AsyncMock(return_value="rejected"))
    rejected = await main.set_user_ai_credential(
        "openai", main.AiCredentialInput(api_key=key, model="gpt-4o"), request
    )
    assert rejected.status_code == 200

    monkeypatch.setattr(ai_client, "verify_ai_key", AsyncMock(return_value="accepted"))
    monkeypatch.setattr(
        storage,
        "get_user_ai_credentials",
        AsyncMock(side_effect=storage.UnreadableAiCredentialsError("broken")),
    )
    with pytest.raises(main.HTTPException) as unreadable:
        await main.set_user_ai_credential(
            "openai", main.AiCredentialInput(api_key=key, model="gpt-4o"), request
        )
    assert unreadable.value.status_code == 409

    monkeypatch.setattr(storage, "get_user_ai_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(
        storage,
        "update_user_ai_credential",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    with pytest.raises(RuntimeError):
        await main.set_user_ai_credential(
            "openai", main.AiCredentialInput(api_key=key, model="gpt-4o"), request
        )

    events = (await storage.list_audit_events(action="user.ai_credential_set"))[
        "events"
    ]
    assert [e["outcome"] for e in events] == ["failure"] * 4
    assert [e["details"]["reason"] for e in events] == [
        "internal_error",
        "unreadable_credentials",
        "rejected",
        "invalid_request",
    ]
    # Rejected row names provider, model, and replaced status.
    assert events[2]["details"] == {
        "provider": "openai",
        "model": "gpt-4o",
        "replaced": False,
        "reason": "rejected",
    }
    assert all(e["details"]["provider"] == "openai" for e in events)
    assert key not in json.dumps(events)


def test_transcript_download_names_the_session_and_its_job(
    app_client, tmp_path: Path
) -> None:
    """Without the ids the row says someone downloaded *a* transcript."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type":"message"}\n')
    session_id = "123e4567-e89b-12d3-a456-426614174000"
    asyncio.run(
        storage.record_token_usage(
            job_id="job-transcript",
            ai_provider="claude",
            ai_model="test-model",
            call_type="analysis",
            session_id=session_id,
        )
    )

    admin_login(app_client)
    with patch.object(main, "transcript_path", return_value=transcript):
        assert app_client.get(f"/api/admin/transcripts/{session_id}").status_code == 200
    with patch.object(main, "transcript_path", return_value=None):
        assert app_client.get("/api/admin/transcripts/not-a-uuid").status_code == 400

    events = _events(action="transcript.download")
    assert [(e["outcome"], e["target_id"], e["details"]) for e in events] == [
        ("failure", "not-a-uuid", {"session_id": "not-a-uuid"}),
        ("success", session_id, {"session_id": session_id, "job_id": "job-transcript"}),
    ]


def _tracker_admin_headers(**tokens: str) -> dict[str, str]:
    """Bearer headers for an admin account whose row holds *tokens*."""
    username, api_key = asyncio.run(storage.create_admin_user("audit-issuer"))
    asyncio.run(storage.save_user_tokens(username, **tokens))
    return {"Authorization": f"Bearer {api_key}"}


def _create_github_issue_for(app_client, repo_url: str) -> dict[str, Any]:
    """File one GitHub issue through the report endpoint; return its audit row."""
    headers = _tracker_admin_headers(github_token="gh-token-0123456789")
    owner_repo = repo_url.removeprefix("https://github.com/")
    with (
        patch.object(
            main, "_load_effective_failure", AsyncMock(return_value=(None, {}, None))
        ),
        patch.object(main, "_resolve_github_repo_url", return_value=repo_url),
        patch.object(
            main,
            "create_github_issue",
            AsyncMock(
                return_value={
                    "url": f"https://github.com/{owner_repo}/issues/1",
                    "number": 1,
                }
            ),
        ),
        patch.object(main, "_add_tracker_comment", AsyncMock(return_value=1)),
    ):
        response = app_client.post(
            "/results/job-1/create-github-issue",
            json={"test_name": "test_a", "title": "T", "body": "B"},
            headers=headers,
        )
    assert response.status_code == 201, response.text
    events = _events(action="issue.create")
    assert len(events) == 1
    return events[0]


@pytest.mark.parametrize(
    ("repo_url", "expected_repo"),
    [
        ("https://github.com/o/r", "o/r"),
        # Bare-run heuristic must not scrub a credential-shaped repo path segment (#416).
        (
            "https://github.com/o/OpenShiftVirtualization2024",
            "o/OpenShiftVirtualization2024",
        ),
    ],
)
def test_issue_create_is_audited_with_repo_and_url(
    app_client, repo_url: str, expected_repo: str
) -> None:
    event = _create_github_issue_for(app_client, repo_url)
    details = event["details"]
    assert event["target_id"] == "job-1"
    assert details["tracker"] == "github"
    assert details["repo"] == expected_repo
    assert details["url"] == f"{repo_url}/issues/1"


def test_destination_detail_redaction() -> None:
    """Destination fields keep repo-like names, but still scrub embedded tokens (#416)."""
    value = "OpenShiftVirtualization2024"
    assert len(value) >= 24
    for name in ("repo", "site", "jira_project"):
        assert main._redact_details({name: value}) == {name: value}

    token = "ghp_9f8e7d6c5b4a39281706f5e4d3c2b1a0ffee"  # pragma: allowlist secret  # gitleaks:allow
    for name in ("repo", "url"):
        redacted = main._redact_details(
            {name: f"https://github.com/o/{value}?t={token}"}
        )
        assert redacted[name] == f"https://github.com/o/{value}?t=[redacted]"


def _create_jira_issue_for(
    app_client, issue_url: str
) -> tuple[dict[str, Any], AsyncMock]:
    """File one Jira issue through the report endpoint; return its audit row."""
    headers = _tracker_admin_headers(
        jira_sa_token="ATOA-test-secret"  # pragma: allowlist secret
    )
    _use_jira_oauth_settings()
    create = AsyncMock(return_value={"key": "PROJ-1", "url": issue_url})
    with (
        patch.object(
            main, "_load_effective_failure", AsyncMock(return_value=(None, {}, None))
        ),
        patch.object(main, "create_jira_bug", create),
        patch.object(main, "_add_tracker_comment", AsyncMock(return_value=1)),
    ):
        response = app_client.post(
            "/results/job-1/create-jira-bug",
            json={"test_name": "test_a", "title": "T", "body": "B"},
            headers=headers,
        )
    assert response.status_code == 201, response.text
    events = _events(action="issue.create")
    assert len(events) == 1
    return events[0]["details"], create


def test_a_malformed_jira_site_still_records_the_filed_issue(app_client) -> None:
    """An unparseable IPv6 host keeps the link, leaves site empty, and files once."""
    details, create = _create_jira_issue_for(app_client, "https://[::1/browse/PROJ-1")
    assert (details["result"], details["url"], details["site"]) == (
        "success",
        "https://[::1/browse/PROJ-1",
        "",
    )
    assert create.await_count == 1


def test_a_pending_users_issue_attempt_leaves_a_row(temp_db_path: Path) -> None:
    """REQUIRE_APPROVAL blocks before the handler, so auth middleware audits both steps."""
    with patch.object(main, "create_github_issue") as mock_create:
        for client in make_app_client(temp_db_path, {"REQUIRE_APPROVAL": "true"}):
            reg = client.post("/api/auth/register", json={"username": "pending-issue"})
            assert reg.status_code == 200, reg.text
            headers = {"Authorization": f"Bearer {reg.json()['api_key']}"}
            asyncio.run(storage.set_user_status("pending-issue", "pending"))
            for path in ("/api/chat-issue/propose", "/api/chat-issue"):
                blocked = client.post(
                    path,
                    json={"target": "github", "title": "t", "body": "b"},
                    headers=headers,
                )
                assert blocked.status_code == 403, blocked.text

            events = _events(action="issue.create")
            assert len(events) == 2
            assert all(
                (e["outcome"], e["actor"]) == ("denied", "pending-issue")
                for e in events
            )
            assert {e["details"]["step"] for e in events} == {"propose", "create"}
            for e in events:
                assert e["details"] == {
                    "reason": "account_pending",
                    "result": "refused",
                    "step": e["details"]["step"],
                }
    mock_create.assert_not_called()


def test_admin_db_query_and_schema_audit_lifecycle(
    app_client, temp_db_path: Path
) -> None:
    """Query success/placeholder-400/delete-400 and schema success each audit without raw SQL."""
    admin_login(app_client)
    with patch.object(main, "DB_PATH", temp_db_path):
        ok_q = app_client.post(
            "/api/admin/db/query", json={"sql": "SELECT 'secret-value' AS v"}
        )
        assert ok_q.status_code == 200, ok_q.text
        param_q = app_client.post("/api/admin/db/query", json={"sql": "SELECT ?"})
        assert param_q.status_code == 400, param_q.text
        del_q = app_client.post(
            "/api/admin/db/query",
            json={"sql": "DELETE FROM users WHERE username = 'secret-value'"},
        )
        assert del_q.status_code == 400, del_q.text
        schema = app_client.get("/api/admin/db/schema")
        assert schema.status_code == 200, schema.text

    q_events = _events(action="admin.db_query")
    assert len(q_events) == 3
    assert (q_events[0]["outcome"], q_events[0]["details"]) == (
        "denied",
        {"reason": "invalid_request"},
    )
    assert q_events[1]["outcome"] == "failure" and set(q_events[1]["details"]) == {
        "sql_hash"
    }
    assert q_events[2]["outcome"] == "success"
    assert set(q_events[2]["details"]) == {"sql_hash", "rows"}
    assert (
        q_events[2]["details"]["rows"] == 1
        and len(q_events[2]["details"]["sql_hash"]) == 64
    )
    assert "secret-value" not in json.dumps(q_events)

    s_events = _events(action="admin.db_schema")
    assert len(s_events) == 1
    assert s_events[0]["outcome"] == "success"
    assert s_events[0]["details"] == {"tables": len(schema.json()["tables"])}


@pytest.mark.parametrize(
    ("fn_name", "action"),
    [
        ("admin_db_schema", "admin.db_schema"),
        ("admin_db_query", "admin.db_query"),
    ],
)
async def test_admin_db_non_admin_denials_are_audited(
    audit_db: Path, fn_name: str, action: str
) -> None:
    with pytest.raises(Exception) as exc_info:
        await getattr(main, fn_name)(_fake_request(is_admin=False))
    assert getattr(exc_info.value, "status_code", None) == 403

    events = (await storage.list_audit_events(action=action))["events"]
    assert len(events) == 1
    assert events[0]["outcome"] == "denied"
    assert events[0]["details"] == {"reason": "forbidden"}


def test_admin_db_query_masks_credential_columns_and_preserves_cell_text(
    app_client, temp_db_path: Path
) -> None:
    """Credential columns are masked; ordinary cell text (newlines, URLs, long strings) stays verbatim."""
    admin_login(app_client)
    secret = "ghp_9f8e7d6c5b4a39281706f5e4d3c2b1a0ffee"  # pragma: allowlist secret  # gitleaks:allow
    cells = {
        "multiline": "line1\nline2",
        "url_with_query": "https://x/y?token=abc",
        "long_value": "ghp_" + "a" * 40,
    }
    with patch.object(main, "DB_PATH", temp_db_path):
        masked = app_client.post(
            "/api/admin/db/query",
            json={"sql": f"SELECT '{secret}' AS github_token, 1 AS n"},
        )
        assert masked.status_code == 200, masked.text
        assert masked.json()["rows"] == [{"github_token": "***", "n": 1}]
        assert masked.json()["count"] == 1
        assert secret not in masked.text

        verbatim = app_client.post(
            "/api/admin/db/query",
            json={
                "sql": (
                    "SELECT 'line1\nline2' AS multiline, "
                    "'https://x/y?token=abc' AS url_with_query, "
                    f"'{cells['long_value']}' AS long_value"
                )
            },
        )
        assert verbatim.status_code == 200, verbatim.text
        assert verbatim.json()["columns"] == list(cells)
        assert verbatim.json()["rows"] == [cells]

    details = _events(action="admin.db_query")[-1]["details"]
    assert details["rows"] == 1 and secret not in json.dumps(details)


def test_admin_db_query_preview_bounds_and_handles_zstd_frames() -> None:
    """Preview bounds single/concatenated zstd bombs and labels damaged/truncated frames (#419)."""
    bomb = zstd.compress(b"0" * (4 << 20))
    assert len(bomb) < 1024, "cheap to send, expensive to decode"
    assert "not shown" in main._admin_row_value(bomb)
    # Concatenated tiny + bomb frames must also hit the total decoded size cap.
    assert "not shown" in main._admin_row_value(zstd.compress(b"") + bomb)

    small = zstd.compress(b'{"job_name": "j"}')
    assert main._admin_row_value(small) == {"job_name": "j"}
    assert main._admin_row_value(b"not a frame") == "<11 undecodable frame>"

    damaged = b"\x28\xb5\x2f\xfd" + b"\x00\x01\x02\x03rest-of-frame"
    assert main._admin_row_value(damaged) == f"<{len(damaged)} undecodable frame>"

    truncated = small[: len(small) // 2]
    assert main._admin_row_value(truncated) == f"<{len(truncated)} undecodable frame>"


def test_admin_db_query_blocks_vacuum_into_attach_and_pragma(
    app_client, temp_db_path: Path, tmp_path: Path
) -> None:
    """SQLite authorizer must block VACUUM INTO, ATTACH, PRAGMA, comments, load_extension (#596)."""
    admin_login(app_client)
    vacuum_target = tmp_path / "vacuum_dump.db"
    attach_target = tmp_path / "attach_touch.db"
    blocked_queries = [
        f"VACUUM INTO '{vacuum_target}'",
        "VACUUM",
        f"ATTACH DATABASE '{attach_target}' AS stolen",
        "PRAGMA database_list",
        "SELECT * FROM pragma_database_list",
        "/* bypass */ DELETE FROM users",
        "SELECT load_extension('nonexistent')",
    ]
    with patch.object(main, "DB_PATH", temp_db_path):
        for sql in blocked_queries:
            resp = app_client.post("/api/admin/db/query", json={"sql": sql})
            assert resp.status_code == 400, f"expected 400 for {sql!r}, got {resp.text}"

    assert not vacuum_target.exists(), "VACUUM INTO must never create a dump file"
    assert not attach_target.exists(), "ATTACH DATABASE must never create a file"

    events = _events(action="admin.db_query")
    assert len(events) == len(blocked_queries)
    for event in events:
        assert event["outcome"] == "denied"
        assert event["details"]["reason"] == "not_authorized"
        assert len(event["details"]["sql_hash"]) == 64


def test_admin_db_query_blocks_sensitive_tables_and_aliased_columns(
    app_client, temp_db_path: Path
) -> None:
    """Sensitive columns/tables are blocked regardless of SQL aliasing; safe queries work (#596)."""
    admin_login(app_client)
    with sqlite3.connect(temp_db_path) as conn:
        conn.executescript(
            """
            INSERT INTO users (username, api_key_hash, role, github_token_enc, ai_credentials_enc)
                VALUES ('dummy_bob', 'sha256_dummy_bob_hash', 'reviewer', 'enc:tok', 'enc:ai');
            INSERT INTO server_ai_providers (provider, api_key_enc) VALUES ('openai', 'enc:server_key');
            INSERT INTO sessions (token, username, is_admin, expires_at)
                VALUES ('sess_tok_secret', 'dummy_bob', 0, '2099-01-01');
            INSERT INTO push_subscriptions (username, endpoint, p256dh_key, auth_key)
                VALUES ('dummy_bob', 'https://push.example/1', 'p256_secret', 'auth_secret');
            INSERT INTO ai_session_sources (session_id, username, provider, credential_source, claim_token)
                VALUES ('s1', 'dummy_bob', 'openai', 'user', 'claim_secret');
            INSERT OR REPLACE INTO server_settings (key, value) VALUES ('jira_token', 'enc:jira_secret');
            INSERT INTO server_settings_history (key, value, action, changed_by)
                VALUES ('jira_token', 'enc:jira_secret', 'set', 'admin');
            INSERT INTO results (job_id, status, result_json, job_name)
                VALUES ('job-1', 'completed', '{"secret": true}', 'ci-job');
            """
        )

    blocked_queries = [
        "SELECT api_key_hash AS a FROM users",
        "SELECT SUBSTR(api_key_hash, 1, 8) AS s FROM users",
        "SELECT github_token_enc AS g FROM users",
        "SELECT ai_credentials_enc AS c FROM users",
        "SELECT * FROM users",
        "SELECT id FROM users WHERE api_key_hash IS NOT NULL",
        "SELECT api_key_enc AS k FROM server_ai_providers",
        "SELECT token AS t FROM sessions",
        "SELECT p256dh_key AS p FROM push_subscriptions",
        "SELECT auth_key AS a FROM push_subscriptions",
        "SELECT claim_token AS c FROM ai_session_sources",
        "SELECT key, value FROM server_settings",
        "SELECT COUNT(*) FROM server_settings",
        "SELECT key, value FROM server_settings_history",
        "SELECT result_json AS r FROM results",
    ]
    allowed_queries = [
        (
            "SELECT job_id, status FROM results WHERE job_id = 'job-1'",
            [{"job_id": "job-1", "status": "completed"}],
        ),
        ("SELECT COUNT(*) AS n FROM results", [{"n": 1}]),
        (
            "SELECT username, role FROM users WHERE username = 'dummy_bob'",
            [{"username": "dummy_bob", "role": "reviewer"}],
        ),
        (
            "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 3) SELECT x FROM cnt",
            [{"x": 1}, {"x": 2}, {"x": 3}],
        ),
    ]
    with patch.object(main, "DB_PATH", temp_db_path):
        for sql in blocked_queries:
            resp = app_client.post("/api/admin/db/query", json={"sql": sql})
            assert resp.status_code == 400, f"expected 400 for {sql!r}, got {resp.text}"
        for sql, expected_rows in allowed_queries:
            resp = app_client.post("/api/admin/db/query", json={"sql": sql})
            assert resp.status_code == 200 and resp.json()["rows"] == expected_rows


def test_admin_db_query_recursively_strips_sensitive_decoded_json_payloads(
    app_client, temp_db_path: Path
) -> None:
    """Decoded result-shaped dicts in row cells are recursively scrubbed (#596)."""
    admin_login(app_client)
    payload = {
        "job_id": "job-nested-1",
        "request_params": {
            "tests_repo_url": "https://user:dummy_repo_tok@example.com/org/repo.git",  # pragma: allowlist secret
            "additional_repos": [
                {"url": "https://example.com/org/extra@ghp_dummy_extra_tok"}
            ],
            "github_token": "ghp_dummy_inline_secret",
            "job_name": "ci-nightly",
        },
        "progress_log": [
            {
                "stage": "clone",
                "url": "https://x-access-token:dummy_prog_tok@example.com/org/repo.git",  # pragma: allowlist secret
            }
        ],
        "nested": [
            {
                "progress_log": [
                    {
                        "url": "https://bot:dummy_deep_tok@example.com/org/deep.git",  # pragma: allowlist secret
                    }
                ]
            }
        ],
    }
    blob_hex = zstd.compress(json.dumps(payload).encode()).hex()
    with patch.object(main, "DB_PATH", temp_db_path):
        resp = app_client.post(
            "/api/admin/db/query",
            json={"sql": f"SELECT x'{blob_hex}' AS decoded_cell"},
        )
    assert resp.status_code == 200, resp.text
    for secret in (
        "dummy_repo_tok",
        "ghp_dummy_extra_tok",
        "ghp_dummy_inline_secret",
        "dummy_prog_tok",
        "dummy_deep_tok",
    ):
        assert secret not in resp.text

    cell = resp.json()["rows"][0]["decoded_cell"]
    assert cell["job_id"] == "job-nested-1"
    assert cell["request_params"]["job_name"] == "ci-nightly"
    assert "github_token" not in cell["request_params"]
    assert (
        cell["request_params"]["tests_repo_url"]
        == "https://***@example.com/org/repo.git"
    )
    assert (
        cell["request_params"]["additional_repos"][0]["url"]
        == "https://example.com/org/extra@***"
    )
    assert cell["progress_log"][0]["url"] == "https://***@example.com/org/repo.git"
    assert (
        cell["nested"][0]["progress_log"][0]["url"]
        == "https://***@example.com/org/deep.git"
    )


def test_admin_db_schema_hides_blocked_tables_and_columns(
    app_client, temp_db_path: Path
) -> None:
    """db_schema omits the same sensitive tables/columns blocked by db_query (#596)."""
    admin_login(app_client)
    with patch.object(main, "DB_PATH", temp_db_path):
        resp = app_client.get("/api/admin/db/schema")
    assert resp.status_code == 200, resp.text
    by_table = {
        t["name"]: {c["name"] for c in t["columns"]} for t in resp.json()["tables"]
    }
    assert "server_settings" not in by_table
    assert "server_settings_history" not in by_table

    assert "results" in by_table
    assert {"job_id", "status"}.issubset(by_table["results"])
    assert "result_json" not in by_table["results"]

    assert "users" in by_table
    assert {"id", "username", "role"}.issubset(by_table["users"])
    assert "api_key_hash" not in by_table["users"]
    assert not any(c.endswith("_enc") for c in by_table["users"])

    if "server_ai_providers" in by_table:
        assert "api_key_enc" not in by_table["server_ai_providers"]
    if "sessions" in by_table:
        assert "token" not in by_table["sessions"]
    if "push_subscriptions" in by_table:
        assert "p256dh_key" not in by_table["push_subscriptions"]
        assert "auth_key" not in by_table["push_subscriptions"]
    if "ai_session_sources" in by_table:
        assert "claim_token" not in by_table["ai_session_sources"]


# --- GET /api/admin/audit --------------------------------------------------


def _insert_audit(**fields: Any) -> dict[str, Any]:
    """Synchronous insert helper for the endpoint tests."""
    return asyncio.run(storage.insert_audit_event(**fields))


def _clear_audit(db_path: Path) -> None:
    """Drop the events the login itself recorded, so a test starts from zero."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM audit_events")


def _csv_unescape(value: str) -> str:
    """The documented inverse of the export escaping: drop one apostrophe."""
    return value.removeprefix("'")


def _export_hash(event: dict[str, Any]) -> str:
    """The server's recomputation: payload text plus prev_hash, nothing mapped."""
    return hashlib.sha256(
        (event["hash_payload"] + event["prev_hash"]).encode()
    ).hexdigest()


def test_audit_endpoint_fields_by_id_and_resolved_label(
    app_client, temp_db_path: Path
) -> None:
    """List exposes event fields, resolved target label, single-event id lookup, and redaction."""
    admin_login(app_client)
    _clear_audit(temp_db_path)
    _save_job(JOB_ID, JOB_NAME)
    setting_ev = _insert_audit(
        action="admin.setting_persist",
        actor="alice",
        actor_role="admin",
        is_admin=True,
        target_type="setting",
        target_id="ai_model",
        details={"key": "ai_model"},
        request_ip="203.0.113.9",
    )
    _insert_audit(
        action="job.delete", actor="alice", target_type="job", target_id=JOB_ID
    )

    body = app_client.get(
        "/api/admin/audit", params={"action": "admin.setting_persist"}
    ).json()
    assert (body["total"], body["limit"], body["offset"]) == (1, 50, 0)
    ev = body["events"][0]
    assert (ev["actor"], ev["actor_role"], ev["is_admin"], ev["action"]) == (
        "alice",
        "admin",
        True,
        "admin.setting_persist",
    )
    assert (ev["target_type"], ev["target_id"], ev["outcome"]) == (
        "setting",
        "ai_model",
        "success",
    )
    assert ev["details"] == {"key": "ai_model"}
    assert ev["request_ip"] == "203.0.113.9" and ev["created_at"]
    assert (ev["target_label"], ev["target_job_id"]) == (None, None)

    job_ev = app_client.get("/api/admin/audit", params={"action": "job.delete"}).json()[
        "events"
    ][0]
    assert (job_ev["target_job_id"], job_ev["target_label"]) == (JOB_ID, JOB_NAME)

    by_id = app_client.get("/api/admin/audit", params={"id": setting_ev["id"]}).json()
    assert (by_id["total"], [e["id"] for e in by_id["events"]]) == (
        1,
        [setting_ev["id"]],
    )
    missing = app_client.get("/api/admin/audit", params={"id": 987654})
    assert missing.status_code == 200 and (
        missing.json()["total"],
        missing.json()["events"],
    ) == (
        0,
        [],
    )

    leaked = _insert_audit(
        action="admin.db_query",
        actor="alice",
        details={
            "sql_hash": "abc",
            "request_params": {"github_token": _SECRET, "job_name": "keep"},
        },
    )
    for params in ({}, {"id": leaked["id"]}):
        resp = app_client.get("/api/admin/audit", params=params)
        assert resp.status_code == 200 and _SECRET not in resp.text
        assert resp.json()["events"][0]["details"] == {
            "sql_hash": "abc",
            "request_params": {"job_name": "keep"},
        }


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"actor": "ALICE"}, ["user.job_delete"]),
        (
            {"action": ["user.job_delete", "auth.login"]},
            ["auth.login", "user.job_delete"],
        ),
        (
            {"action": "auth.login,admin.setting_persist"},
            ["admin.setting_persist", "auth.login"],
        ),
        ({"outcome": "denied"}, ["auth.login_blocked"]),
        ({"target_type": "job"}, ["user.job_delete"]),
        ({"target_id": "job-7"}, ["user.job_delete"]),
        ({"q": "cleanup"}, ["user.job_delete"]),
    ],
)
def test_audit_endpoint_filters(
    app_client, temp_db_path: Path, params: dict[str, Any], expected: list[str]
) -> None:
    admin_login(app_client)
    _clear_audit(temp_db_path)
    _insert_audit(
        action="user.job_delete",
        actor="alice",
        target_type="job",
        target_id="job-7",
        details={"reason": "cleanup"},
    )
    _insert_audit(action="auth.login", actor="bob")
    _insert_audit(
        action="admin.setting_persist",
        actor="admin",
        target_type="setting",
        target_id="ai_model",
    )
    _insert_audit(action="auth.login_blocked", actor="mallory", outcome="denied")

    response = app_client.get("/api/admin/audit", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [event["action"] for event in body["events"]] == expected
    assert body["total"] == len(expected)


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        ("100%", ["action.literal"]),
        ("naïve", ["action.unicode", "action.legacy"]),
        ("cleanup", ["action.literal"]),
    ],
)
async def test_list_details_search_treats_input_literally(
    audit_db: Path, term: str, expected: list[str]
) -> None:
    await storage.insert_audit_event(
        action="action.literal", actor="alice", details={"reason": "cleanup 100% done"}
    )
    await storage.insert_audit_event(
        action="action.unicode", actor="alice", details={"note": "naïve path"}
    )
    # Pre-#379 rows stored json.dumps' ASCII-escaped form.
    await storage.insert_audit_event(
        action="action.other", actor="alice", details={"reason": "nothing here"}
    )
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "INSERT INTO audit_events (actor, action, details)"
            " VALUES ('alice', 'action.legacy', ?)",
            (json.dumps({"note": "naïve path"}),),
        )

    result = await storage.list_audit_events(q=term)
    assert sorted(event["action"] for event in result["events"]) == sorted(expected)


# --- read-time target labels (#379) ----------------------------------------

#: A canonical job id — ``main.py`` mints a uuid4 — and the job's display name.
JOB_ID = "123e4567-e89b-12d3-a456-426614174000"
JOB_NAME = "my-job"


def _save_job(job_id: str, job_name: str) -> None:
    """Store a job whose ``result_json.job_name`` is the label under test."""
    asyncio.run(_save_job_async(job_id, job_name))


async def _save_job_async(job_id: str, job_name: str) -> None:
    await storage.save_result(job_id, status="completed", result={"job_name": job_name})


async def _export_all() -> list[dict[str, Any]]:
    """Every exported event, in the export's own order."""
    return [event async for batch in storage.iter_audit_events() for event in batch]


@pytest.mark.parametrize(
    ("target_type", "target_id", "details", "delete_job", "expected"),
    [
        # An id reference and a name reference both resolve to the live job.
        ("job", JOB_ID, {}, False, (JOB_ID, JOB_NAME)),
        ("job", JOB_NAME, {}, False, (JOB_ID, JOB_NAME)),
        # A deleted job keeps its name as the label; an id stays unresolved.
        ("job", JOB_NAME, {}, True, (None, JOB_NAME)),
        ("job", JOB_ID, {}, True, (JOB_ID, None)),
        # A comment resolves through the job id in its details.
        ("comment", "122", {"job_id": JOB_ID}, False, (JOB_ID, JOB_NAME)),
        # Other target types never borrow a job from their details.
        ("user", "alice", {"job_id": "job-1"}, False, (None, None)),
        ("setting", "ai_model", {"job_id": "job-1"}, False, (None, None)),
    ],
)
def test_audit_list_resolves_target_labels(
    audit_db: Path,
    target_type: str,
    target_id: str,
    details: dict[str, Any],
    delete_job: bool,
    expected: tuple[Any, Any],
) -> None:
    """Read-time labels: a job target resolves, other types never borrow one."""
    _save_job(JOB_ID, JOB_NAME)
    if delete_job:
        asyncio.run(storage.delete_job(JOB_ID))
    asyncio.run(
        storage.insert_audit_event(
            action="job.delete",
            actor="alice",
            target_type=target_type,
            target_id=target_id,
            details=details,
        )
    )

    event = asyncio.run(storage.list_audit_events())["events"][0]
    assert (event["target_job_id"], event["target_label"]) == expected


def test_audit_target_label_never_enters_the_hash(audit_db: Path) -> None:
    _save_job(JOB_ID, JOB_NAME)
    asyncio.run(
        storage.insert_audit_event(
            action="job.metadata_set",
            actor="alice",
            target_type="job",
            target_id=JOB_NAME,
        )
    )

    event = asyncio.run(storage.list_audit_events())["events"][0]
    assert event["target_job_id"] == JOB_ID
    assert asyncio.run(storage.verify_audit_chain())["ok"] is True

    exported = asyncio.run(_export_all())[0]
    assert "target_label" not in exported["hash_payload"]
    assert "target_job_id" not in exported["hash_payload"]
    # The id was resolved, never stored: it appears nowhere in the payload.
    assert JOB_ID not in exported["hash_payload"]
    assert "target_job_id" not in exported


async def test_audit_list_resolves_one_page_in_one_query(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page mixing ids and names costs one bulk query, not one per row."""
    job_ids = [f"{index:08x}-0000-4000-8000-000000000000" for index in range(20)]
    by_id, by_name = job_ids[:10], job_ids[10:]
    for job_id in by_id:
        await _save_job_async(job_id, f"name-{job_id}")
        await storage.insert_audit_event(
            action="job.delete",
            actor="alice",
            target_type="job",
            target_id=job_id,
        )
    for job_id in by_name:
        await _save_job_async(job_id, f"name-{job_id}")
        await storage.insert_audit_event(
            action="job.metadata_set",
            actor="alice",
            target_type="job",
            target_id=f"name-{job_id}",
        )

    calls: list[list[str]] = []
    original = storage._audit_target_jobs

    async def _spy(db: Any, refs: list[str]) -> dict[str, tuple[str, str | None]]:
        calls.append(list(refs))
        return await original(db, refs)

    monkeypatch.setattr(storage, "_audit_target_jobs", _spy)
    events = (await storage.list_audit_events(limit=50))["events"]

    assert len(events) == 20
    assert len(calls) == 1
    assert sorted(calls[0]) == sorted(
        [*by_id, *(f"name-{job_id}" for job_id in by_name)]
    )
    assert {(event["target_job_id"], event["target_label"]) for event in events} == {
        (job_id, f"name-{job_id}") for job_id in job_ids
    }


# --- §I account lockout, disable and unlock -------------------------------

_THRESHOLD = 3


def _lockout_client(
    temp_db_path: Path, threshold: int = _THRESHOLD, enabled: bool | None = None
):
    """App client with the lockout threshold pinned through the env default."""
    env = {"LOGIN_LOCKOUT_THRESHOLD": str(threshold)}
    if enabled is not None:
        env["LOGIN_LOCKOUT_ENABLED"] = str(enabled).lower()
    return make_app_client(temp_db_path, env)


def _register(client, username: str) -> str:
    """Register an active user and return its API key."""
    response = client.post("/api/auth/register", json={"username": username})
    assert response.status_code == 200, response.text
    return response.json()["api_key"]


def _login(client, username: str, api_key: str):
    return client.post(
        "/api/auth/login", json={"username": username, "api_key": api_key}
    )


def _user_state(username: str) -> dict[str, Any]:
    """The account's lockout/disable state as the admin users list reports it."""
    return next(
        user
        for user in asyncio.run(storage.list_users())
        if user["username"] == username
    )


def test_lockout_threshold_reset_and_unknown_user(temp_db_path: Path) -> None:
    """Locks at threshold, resets on success, and ignores unknown usernames."""
    for client in _lockout_client(temp_db_path):
        # 1. Successful login resets failure counter before threshold.
        rem_key = _register(client, "remembering")
        for _ in range(_THRESHOLD - 1):
            assert (
                _login(client, "remembering", "wrong").status_code == 401
            )  # pragma: allowlist secret
        assert _user_state("remembering")["failed_login_count"] == _THRESHOLD - 1
        assert _login(client, "remembering", rem_key).status_code == 200
        assert (
            _user_state("remembering")["failed_login_count"],
            _user_state("remembering")["locked"],
        ) == (0, False)

        # 2. Unknown username increments nothing and never locks.
        for _ in range(_THRESHOLD + 1):
            assert (
                _login(client, "ghost", "wrong").status_code == 401
            )  # pragma: allowlist secret
        assert _user_state("remembering")["failed_login_count"] == 0
        assert _events(action="auth.account_locked") == []
        assert any(
            e["actor"] == "ghost" and e["details"]["reason"] == "unknown_user"
            for e in _events(action="auth.login_failed")
        )

        # 3. Account locks at configured threshold and refuses even the right key.
        vic_key = _register(client, "victim")
        for _ in range(_THRESHOLD):
            assert (
                _login(client, "victim", "wrong").status_code == 401
            )  # pragma: allowlist secret
        state = _user_state("victim")
        assert (state["failed_login_count"], state["locked"]) == (_THRESHOLD, True)
        assert state["locked_at"]
        assert _login(client, "victim", vic_key).status_code == 401

        locked = _events(action="auth.account_locked")
        assert len(locked) == 1
        assert (locked[0]["actor"], locked[0]["target_id"]) == ("victim", "victim")
        assert locked[0]["details"] == {
            "threshold": _THRESHOLD,
            "failed_attempts": _THRESHOLD,
        }
        # Further failures keep the lock and never rewrite the lock row.
        assert (
            _login(client, "victim", "nope").status_code == 401
        )  # pragma: allowlist secret
        assert _user_state("victim")["failed_login_count"] == _THRESHOLD
        assert len(_events(action="auth.account_locked")) == 1


@pytest.mark.parametrize(
    ("threshold", "enabled", "attempts"),
    [
        (0, None, _THRESHOLD + 2),
        (_THRESHOLD, False, 10),
        (0, True, _THRESHOLD + 2),
    ],
)
def test_lockout_disabled_configs_never_lock(
    temp_db_path: Path, threshold: int, enabled: bool | None, attempts: int
) -> None:
    """Lockout requires BOTH toggle enabled AND positive threshold."""
    for client in _lockout_client(temp_db_path, threshold=threshold, enabled=enabled):
        key = _register(client, "no-lock")
        for _ in range(attempts):
            assert (
                _login(client, "no-lock", "wrong").status_code == 401
            )  # pragma: allowlist secret
        state = _user_state("no-lock")
        assert (state["failed_login_count"], state["locked"]) == (0, False)
        assert _events(action="auth.account_locked") == []
        assert _login(client, "no-lock", key).status_code == 200


def test_locked_or_disabled_answers_like_wrong_key_and_admin_unlock(
    temp_db_path: Path,
) -> None:
    """Locked/disabled/wrong-key responses are byte-identical; admin unlock clears lock + counter."""
    for client in _lockout_client(temp_db_path):
        lockme_key = _register(client, "lockme")
        disable_key = _register(client, "disableme")
        _register(client, "listed-user")
        _login(client, "listed-user", "wrong")  # pragma: allowlist secret

        wrong = _login(client, "nobody-here", "wrong")  # pragma: allowlist secret
        assert wrong.status_code == 401

        for _ in range(_THRESHOLD):
            _login(client, "lockme", "wrong")  # pragma: allowlist secret
        was_locked_at = _user_state("lockme")["locked_at"]
        locked = _login(client, "lockme", lockme_key)

        admin_login(client)
        assert (
            client.put(
                "/api/admin/users/disableme/disabled", json={"disabled": True}
            ).status_code
            == 200
        )
        disabled = _login(client, "disableme", disable_key)

        assert locked.status_code == disabled.status_code == 401
        assert locked.content == disabled.content == wrong.content
        assert locked.headers["content-type"] == wrong.headers["content-type"]
        blocked = _events(action="auth.login_blocked")
        assert {e["actor"]: e["details"]["reason"] for e in blocked} == {
            "lockme": "locked",
            "disableme": "disabled",
        }
        assert all(e["outcome"] == "denied" for e in blocked)

        # Users list exposes lockout/disable state.
        admin_login(client)
        listed = next(
            u
            for u in client.get("/api/admin/users").json()["users"]
            if u["username"] == "listed-user"
        )
        assert (
            listed["locked"],
            listed["locked_at"],
            listed["disabled"],
            listed["failed_login_count"],
        ) == (False, None, False, 1)

        # Unknown unlock -> 404, no audit row; known unlock -> clears lock + counter.
        assert client.post("/api/admin/users/ghost/unlock").status_code == 404
        assert _events(action="admin.user_unlock") == []
        assert client.post("/api/admin/users/lockme/unlock").status_code == 200
        state = _user_state("lockme")
        assert (state["locked"], state["locked_at"], state["failed_login_count"]) == (
            False,
            None,
            0,
        )
        assert _login(client, "lockme", lockme_key).status_code == 200
        unlocks = _events(action="admin.user_unlock")
        assert len(unlocks) == 1
        assert (
            unlocks[0]["actor"],
            unlocks[0]["target_type"],
            unlocks[0]["target_id"],
        ) == (
            "admin",
            "user",
            "lockme",
        )
        assert unlocks[0]["details"] == {
            "was_locked_at": was_locked_at,
            "failed_attempts": _THRESHOLD,
        }


def test_disable_enable_sessions_and_non_admin_refusal(temp_db_path: Path) -> None:
    """Disable/enable flip flag, drop active sessions, audit both, and reject non-admins."""
    for client in _lockout_client(temp_db_path):
        user_key = _register(client, "switchable")
        regular_key = _register(client, "regular-user")
        assert _login(client, "switchable", user_key).status_code == 200
        user_token = client.cookies.get("rootcoz_session") or ""
        assert asyncio.run(storage.get_session(user_token)) is not None

        # Non-admin cannot disable or unlock.
        headers = {"Authorization": f"Bearer {regular_key}"}
        assert (
            client.put(
                "/api/admin/users/switchable/disabled",
                json={"disabled": True},
                headers=headers,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/admin/users/switchable/unlock", headers=headers
            ).status_code
            == 403
        )
        assert _user_state("switchable")["disabled"] is False
        assert _events(action="admin.user_disabled") == []

        admin_login(client)
        assert (
            client.put(
                "/api/admin/users/switchable/disabled", json={"disabled": True}
            ).status_code
            == 200
        )
        state = _user_state("switchable")
        assert (state["disabled"], state["role"]) == (True, "reviewer")
        assert asyncio.run(storage.get_session(user_token)) is None

        assert (
            client.put(
                "/api/admin/users/switchable/disabled", json={"disabled": False}
            ).status_code
            == 200
        )
        assert _user_state("switchable")["disabled"] is False

        off = _events(action="admin.user_disabled")
        on = _events(action="admin.user_enabled")
        assert len(off) == len(on) == 1
        assert off[0]["target_id"] == "switchable"
        assert off[0]["details"] == {
            "role": "reviewer",
            "disabled": False,
            "sessions_invalidated": True,
        }
        assert on[0]["details"] == {
            "role": "reviewer",
            "disabled": True,
            "sessions_invalidated": False,
        }


# --- disabled is refused everywhere, locked only at login (#379) -----------

_GENERIC_401 = {"detail": "Authentication required. Please log in with your API key."}


def _set_account_state(
    username: str, *, disabled: bool = False, locked: bool = False
) -> None:
    """Flip the flags directly underneath any live session."""
    with sqlite3.connect(storage.DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET disabled = ?, locked_at = ? WHERE username = ?",
            (int(disabled), storage.audit_timestamp() if locked else None, username),
        )


def _auth_probe(client, path: str, username: str, key: str, session_token: str):
    """One request on one authentication path, with no other credential in play."""
    client.cookies.clear()
    if path == "bearer":
        return client.get("/api/auth/me", headers={"Authorization": f"Bearer {key}"})
    if path == "session":
        return client.get("/api/auth/me", cookies={"rootcoz_session": session_token})
    return client.get("/api/auth/me", headers={"X-Forwarded-User": username})


def test_locked_keeps_existing_access_while_disabled_is_refused_everywhere(
    temp_db_path: Path,
) -> None:
    """Lock guards login only; disabled refuses bearer, session, and proxy paths (#379)."""
    for client in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):
        for path in ("bearer", "session", "proxy"):
            locked_user = f"locked-{path}"
            l_key = _register(client, locked_user)
            l_tok = asyncio.run(
                storage.create_session(locked_user, is_admin=False, role="reviewer")
            )
            _set_account_state(locked_user, locked=True)

            assert _login(client, locked_user, l_key).status_code == 401
            ok = _auth_probe(client, path, locked_user, l_key, l_tok)
            assert ok.status_code == 200 and ok.json()["username"] == locked_user
            l_blocked = [
                e
                for e in _events(action="auth.login_blocked")
                if e["actor"] == locked_user
            ]
            assert len(l_blocked) == 1
            assert (l_blocked[0]["outcome"], l_blocked[0]["details"]) == (
                "denied",
                {"reason": "locked"},
            )

            dis_user = f"disabled-{path}"
            d_key = _register(client, dis_user)
            d_tok = asyncio.run(
                storage.create_session(dis_user, is_admin=False, role="reviewer")
            )
            _set_account_state(dis_user, disabled=True)
            ref = _auth_probe(client, path, dis_user, d_key, d_tok)
            assert ref.status_code == 401 and ref.json() == _GENERIC_401
            d_blocked = [
                e
                for e in _events(action="auth.login_blocked")
                if e["actor"] == dis_user
            ]
            assert len(d_blocked) == 1
            assert (
                d_blocked[0]["outcome"],
                d_blocked[0]["target_id"],
                d_blocked[0]["details"],
            ) == ("denied", dis_user, {"reason": "disabled"})


def test_sso_blocked_healthy_and_bootstrap_admin(temp_db_path: Path) -> None:
    """Blocked SSO lands on /login without looping; healthy SSO shortcuts; bootstrap admin never blocks."""
    for client in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):
        _register(client, "sso-blocked")
        _register(client, "sso-healthy")
        _set_account_state("sso-blocked", disabled=True)

        client.cookies.clear()
        headers = {"accept": "text/html", "x-forwarded-user": "sso-blocked"}
        for expected_rows in (1, 2):
            refused = client.get("/", headers=headers, follow_redirects=False)
            assert (
                refused.status_code == 303 and refused.headers["location"] == "/login"
            )
            page = client.get("/login", headers=headers, follow_redirects=False)
            assert page.status_code != 303, page.headers.get("location")
            rows = _events(action="auth.login_blocked", actor="sso-blocked")
            assert len(rows) == expected_rows and rows[0]["details"] == {
                "reason": "disabled"
            }

        client.cookies.clear()
        healthy = client.get(
            "/login",
            headers={"x-forwarded-user": "sso-healthy"},
            follow_redirects=False,
        )
        assert healthy.status_code == 303 and healthy.headers["location"] == "/"
        assert healthy.cookies.get("rootcoz_username") == "sso-healthy"

        admin_login(client)
        assert client.get("/api/auth/me").json()["is_admin"] is True
        assert client.get("/api/auth/me", headers=_ADMIN_HEADERS).status_code == 200
        assert _events(action="auth.login_blocked", actor="admin") == []


def test_a_polling_client_cannot_flood_the_trail(temp_db_path: Path) -> None:
    """The existing volume guard caps the rows; the refusal keeps answering."""
    for client in make_app_client(
        temp_db_path, {"AUDIT_AUTH_FAILURE_MAX_PER_MINUTE": "2"}
    ):
        key = _register(client, "poller")
        token = asyncio.run(
            storage.create_session("poller", is_admin=False, role="reviewer")
        )
        _set_account_state("poller", disabled=True)
        for _ in range(5):
            assert (
                _auth_probe(client, "bearer", "poller", key, token).status_code == 401
            )
        assert len(_events(action="auth.login_blocked", actor="poller")) == 2


def test_admin_disable_guards_self_and_last_admin(temp_db_path: Path) -> None:
    """Admin cannot disable self (reason=self) or the last enabled admin (reason=last_admin)."""
    for client in make_app_client(temp_db_path):
        cookies = _db_admin_cookies(client, "only-admin")
        _register(client, "switchable")

        # Self-disable refused, session survives.
        client.cookies.clear()
        self_ref = client.put(
            "/api/admin/users/only-admin/disabled",
            json={"disabled": True},
            cookies=cookies,
        )
        assert self_ref.status_code == 400
        assert self_ref.json()["detail"] == "You cannot disable your own account"
        assert _user_state("only-admin")["disabled"] is False
        assert client.get("/api/auth/me", cookies=cookies).status_code == 200

        # Disabling someone else works.
        for disabled in (True, False):
            assert (
                client.put(
                    "/api/admin/users/switchable/disabled",
                    json={"disabled": disabled},
                    cookies=cookies,
                ).status_code
                == 200
            )
            assert _user_state("switchable")["disabled"] is disabled

        # Bootstrap admin cannot disable the last DB-backed enabled admin.
        client.cookies.clear()
        admin_login(client)
        last_ref = client.put(
            "/api/admin/users/only-admin/disabled", json={"disabled": True}
        )
        assert last_ref.status_code == 400
        assert last_ref.json()["detail"] == "Cannot disable the last enabled admin"
        assert _user_state("only-admin")["disabled"] is False

        # Adding a second enabled admin allows disabling the first.
        _db_admin_cookies(client, "second-admin")
        client.cookies.clear()
        admin_login(client)
        assert (
            client.put(
                "/api/admin/users/only-admin/disabled", json={"disabled": True}
            ).status_code
            == 200
        )
        assert _user_state("only-admin")["disabled"] is True

        denied = [
            e for e in _events(action="admin.user_disabled") if e["outcome"] == "denied"
        ]
        assert [
            (e["actor"], e["target_id"], e["details"]["reason"]) for e in denied
        ] == [
            ("admin", "only-admin", "last_admin"),
            ("only-admin", "only-admin", "self"),
        ]


def _db_admin_cookies(client, username: str) -> dict[str, str]:
    """Create a DB-backed admin through the API and return its session cookies."""
    client.cookies.clear()
    created = client.post(
        "/api/admin/users/create",
        json={"username": username, "role": "admin"},
        headers=_ADMIN_HEADERS,
    )
    assert created.status_code == 200, created.text
    login = _login(client, username, created.json()["api_key"])
    assert login.status_code == 200, login.text
    return dict(login.cookies)


# --- target_gone and widened q (#379) -------------------------------------

#: Target types that have no presence to check — the notion does not apply.
_NO_PRESENCE_TARGETS = (
    "transcript",
    "database",
    "audit",
    "logs",
    "metadata",
    "settings",
    "failure",
    "feedback",
)


def _only_event() -> dict[str, Any]:
    events = asyncio.run(storage.list_audit_events())["events"]
    assert len(events) == 1
    return events[0]


@pytest.mark.parametrize("kind", ["job", "user", "setting"])
def test_target_gone_tracks_presence_at_read_time(audit_db: Path, kind: str) -> None:
    """Presence is read at list time, never stored: re-creating un-gones history."""
    ops: dict[str, tuple[Any, Any, str]] = {
        "job": (
            lambda: _save_job(JOB_ID, JOB_NAME),
            lambda: asyncio.run(storage.delete_job(JOB_ID)),
            JOB_ID,
        ),
        "user": (
            lambda: asyncio.run(storage.create_admin_user("gone-user")),
            lambda: asyncio.run(storage.delete_user("gone-user")),
            "gone-user",
        ),
        "setting": (
            lambda: asyncio.run(
                storage.set_server_setting("jenkins_url", "http://jenkins")
            ),
            lambda: asyncio.run(storage.delete_server_setting("jenkins_url", "admin")),
            "jenkins_url",
        ),
    }
    present, drop, target_id = ops[kind]
    present()
    _insert_audit(
        action="action.probe", actor="admin", target_type=kind, target_id=target_id
    )
    assert _only_event()["target_gone"] is False
    drop()
    assert _only_event()["target_gone"] is True
    present()
    assert _only_event()["target_gone"] is False


def test_target_gone_follows_a_deleted_comment(audit_db: Path) -> None:
    """The ``#comment-<id>`` link dies with the comment, and says who removed it."""
    _save_job(JOB_ID, JOB_NAME)
    comment_id = asyncio.run(
        storage.add_comment(JOB_ID, "test-a", "hello", username="alice")
    )
    target = _insert_audit(
        action="comment.add",
        actor="alice",
        target_type="comment",
        target_id=str(comment_id),
        details={"job_id": JOB_ID},
    )

    # While the comment exists the link is rendered: it must not be dropped.
    event = _only(_events(), "comment.add")
    assert event["target_gone"] is False
    assert _deletion_fields(event) == _NO_DELETION
    assert (event["target_job_id"], event["target_label"]) == (JOB_ID, JOB_NAME)

    asyncio.run(storage.delete_comment(comment_id, "", job_id=JOB_ID))
    deletion = _insert_audit(
        action="comment.delete",
        actor="alice",
        target_type="comment",
        target_id=str(comment_id),
        details={"job_id": JOB_ID},
    )

    event = _only(_events(), "comment.add")
    assert event["target_gone"] is True
    assert _deletion_fields(event) == (
        "alice",
        deletion["created_at"],
        deletion["id"],
    )
    # The row that recorded the removal is its own evidence.
    own = _only(_events(), "comment.delete")
    assert own["target_gone"] is True
    assert own["target_delete_event_id"] == deletion["id"]
    assert target["id"] < deletion["id"]


@pytest.mark.parametrize("target_type", ["comment", *_NO_PRESENCE_TARGETS])
def test_target_gone_is_null_where_presence_cannot_be_checked(
    audit_db: Path, target_type: str
) -> None:
    """Comments without a recorded job and non-presence targets return target_gone=None."""
    asyncio.run(
        storage.insert_audit_event(
            action="comment.delete" if target_type == "comment" else "logs.stream",
            actor="admin",
            target_type=target_type,
            target_id="122" if target_type == "comment" else "whatever",
        )
    )
    assert _only_event()["target_gone"] is None


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        (JOB_ID, (JOB_ID, "Human Name")),
        ("Human Name", (JOB_ID, "Human Name")),
        ("machine-name", (JOB_ID, "Human Name")),
        # origin_job_name is response-only and never stored, so ref stays its own label.
        ("origin-name", (None, "origin-name")),
    ],
)
def test_audit_list_label_prefers_display_name(
    audit_db: Path, ref: str, expected: tuple[Any, Any]
) -> None:
    asyncio.run(
        storage.save_result(
            JOB_ID,
            status="completed",
            result={
                "display_name": "Human Name",
                "job_name": "machine-name",
                "origin_job_name": "origin-name",
            },
        )
    )
    asyncio.run(
        storage.insert_audit_event(
            action="job.metadata_set", actor="alice", target_type="job", target_id=ref
        )
    )
    event = asyncio.run(storage.list_audit_events())["events"][0]
    assert (event["target_job_id"], event["target_label"]) == expected


async def test_q_matches_actor_target_action_and_details(audit_db: Path) -> None:
    """``q`` finds the row that shows the text, whichever column holds it."""
    await storage.insert_audit_event(
        action="user.job_delete",
        actor="alice",
        target_type="job",
        target_id="job-1",
        details={},
    )
    await storage.insert_audit_event(
        action="settings.update",
        actor="bob",
        target_type="setting",
        target_id="jenkins_url",
        details={"changed_keys": ["jenkins_url"]},
    )

    async def _actions(term: str) -> list[str]:
        result = await storage.list_audit_events(q=term)
        return [event["action"] for event in result["events"]]

    # actor, target_id, action, details — plus case-insensitivity.
    assert await _actions("alice") == ["user.job_delete"]
    assert await _actions("ALICE") == ["user.job_delete"]
    assert await _actions("job-1") == ["user.job_delete"]
    assert await _actions("job_delete") == ["user.job_delete"]
    assert await _actions("jenkins") == ["settings.update"]
    assert await _actions("nothing-matches-this") == []


# --- read-time deletion cross-reference (#379) -----------------------------

#: A second job id, used where the test needs a job that was never deleted.
OTHER_JOB_ID = "223e4567-e89b-12d3-a456-426614174001"


def _delete_job_and_audit(
    job_id: str, *, action: str = "user.job_delete", actor: str = "bob"
) -> dict[str, Any]:
    """Delete a stored job, then record the deletion the way ``main.py`` does."""
    asyncio.run(storage.delete_job(job_id))
    return asyncio.run(
        storage.insert_audit_event(
            action=action, actor=actor, target_type="job", target_id=job_id
        )
    )


def _deletion_fields(event: dict[str, Any]) -> tuple[Any, Any, Any]:
    return (
        event["target_deleted_by"],
        event["target_deleted_at"],
        event["target_delete_event_id"],
    )


def test_audit_list_cross_references_job_by_name_and_bulk_delete(
    audit_db: Path,
) -> None:
    """Name references keep their label; bulk deletes resolve every listed job id."""
    _save_job(JOB_ID, JOB_NAME)
    asyncio.run(storage.delete_job(JOB_ID))
    by_name_del = _insert_audit(
        action="user.job_delete", actor="bob", target_type="job", target_id=JOB_NAME
    )
    _insert_audit(
        action="job.metadata_delete",
        actor="alice",
        target_type="job",
        target_id=JOB_NAME,
    )
    event = _events()[0]
    assert _deletion_fields(event) == (
        "bob",
        by_name_del["created_at"],
        by_name_del["id"],
    )
    assert (event["target_job_id"], event["target_label"]) == (None, JOB_NAME)

    # Bulk delete resolves multiple job ids from details.job_ids.
    job_ids = [OTHER_JOB_ID, "323e4567-e89b-12d3-a456-426614174002"]
    for job_id in job_ids:
        _save_job(job_id, f"name-{job_id}")
        asyncio.run(storage.delete_job(job_id))
    bulk = _insert_audit(
        action="admin.job_delete",
        actor="root",
        target_type="job",
        details={"job_ids": job_ids, "count": len(job_ids)},
    )
    for job_id in job_ids:
        _insert_audit(
            action="job.metadata_delete",
            actor="alice",
            target_type="job",
            target_id=job_id,
        )
    targeted = [e for e in _events() if e["target_id"] in job_ids]
    assert [_deletion_fields(e) for e in targeted] == [
        ("root", bulk["created_at"], bulk["id"])
    ] * 2


# --- the same cross-reference for every target type (#379) -----------------

#: The three read-time fields, for the "nothing to say" assertions.
_NO_DELETION = (None, None, None)


def _only(events: list[dict[str, Any]], action: str) -> dict[str, Any]:
    """The single event with this action on the page."""
    matches = [event for event in events if event["action"] == action]
    assert len(matches) == 1, events
    return matches[0]


def _make_user(name: str) -> None:
    asyncio.run(storage.create_user(name))


def _drop_user(name: str) -> None:
    asyncio.run(storage.delete_user(name))


def _store_provider_key(provider: str) -> None:
    asyncio.run(storage.set_server_ai_credential(provider, "server-key", "admin"))


def _store_setting(key: str) -> None:
    asyncio.run(storage.set_server_setting(key, "value", "admin"))


@pytest.mark.parametrize(
    ("target", "state"),
    [
        *[("job", action) for action in ("user.job_delete", "admin.job_delete")],
        ("job", "live"),
        ("job", "unknown"),
        ("user", "removed"),
        ("user", "live"),
        ("user", "unknown"),
        ("provider", "removed"),
        ("provider", "live"),
        ("provider", "unknown"),
        ("credential", "removed"),
        ("credential", "another-user"),
        ("credential", "still-held"),
        ("setting", "removed"),
        ("setting", "live"),
        ("setting", "unknown"),
        ("comment", "self"),
    ],
)
def test_audit_list_cross_references_by_target_and_state(
    audit_db: Path, target: str, state: str
) -> None:
    """Every target type resolves its own removal row — and nothing else."""
    expected = _NO_DELETION
    expected_label: tuple[Any, Any] | None = None
    probe: dict[str, Any] | None = None
    if target == "job":
        _save_job(JOB_ID, JOB_NAME)
        if state in ("user.job_delete", "admin.job_delete"):
            d = _delete_job_and_audit(JOB_ID, action=state, actor="bob")
            expected, expected_label = ("bob", d["created_at"], d["id"]), (JOB_ID, None)
        else:
            _save_job(OTHER_JOB_ID, "other-job")
            _delete_job_and_audit(OTHER_JOB_ID)
            if state == "unknown":
                asyncio.run(storage.delete_job(JOB_ID))
            else:
                expected_label = (JOB_ID, JOB_NAME)
        probe = {
            "action": "job.metadata_delete",
            "actor": "alice",
            "target_type": "job",
            "target_id": JOB_ID,
        }
    elif target in ("user", "provider", "setting"):
        specs: dict[
            str, tuple[Any, Any, str, str, str, str, str, str, dict[str, Any]]
        ] = {
            "user": (
                lambda: _make_user("alice"),
                lambda: _drop_user("alice"),
                "admin.user_delete",
                "Alice",
                "bob",
                "user.self_key_rotate" if state == "live" else "admin.user_role_change",
                "ALICE" if state == "removed" else "alice",
                "user",
                {"role": "reviewer"},
            ),
            "provider": (
                lambda: _store_provider_key("gemini"),
                lambda: asyncio.run(storage.delete_server_ai_provider("gemini")),
                "provider.remove",
                "gemini",
                "openai",
                "provider.models_set",
                "Gemini" if state == "removed" else "gemini",
                "provider",
                {},
            ),
            "setting": (
                lambda: _store_setting("ai_model"),
                lambda: asyncio.run(storage.delete_server_setting("ai_model", "root")),
                "settings.reset",
                "ai_model",
                "ai_provider",
                "settings.update",
                "ai_model",
                "setting",
                {},
            ),
        }
        create_fn, drop_fn, rm_act, rm_id, other_id, pr_act, pr_id, ttype, rm_det = (
            specs[target]
        )
        create_fn()
        if state == "removed":
            r = _insert_audit(
                action=rm_act,
                actor="root",
                target_type=ttype,
                target_id=rm_id,
                details=rm_det,
            )
            drop_fn()
            expected = ("root", r["created_at"], r["id"])
        elif state == "live":
            _insert_audit(
                action=rm_act, actor="root", target_type=ttype, target_id=other_id
            )
        else:
            drop_fn()
        probe = {
            "action": pr_act,
            "actor": "root",
            "target_type": ttype,
            "target_id": pr_id,
        }
    elif target == "credential":
        _make_user("alice")
        asyncio.run(storage.update_user_ai_credential("alice", "gemini", "user-key"))
        if state == "removed":
            r = _insert_audit(
                action="user.ai_credential_delete",
                actor="alice",
                target_type="provider",
                target_id="gemini",
            )
            asyncio.run(storage.update_user_ai_credential("alice", "gemini", None))
            expected = ("alice", r["created_at"], r["id"])
        else:
            _insert_audit(
                action="user.ai_credential_delete",
                actor="bob" if state == "another-user" else "alice",
                target_type="provider",
                target_id="gemini",
            )
        probe = {
            "action": "user.ai_credential_set",
            "actor": "alice",
            "target_type": "provider",
            "target_id": "gemini",
        }
    else:
        d = _insert_audit(
            action="comment.delete",
            actor="alice",
            target_type="comment",
            target_id="122",
            details={"job_id": JOB_ID},
        )
        expected = ("alice", d["created_at"], d["id"])

    if probe is not None:
        _insert_audit(**probe)
        action = probe["action"]
    else:
        action = "comment.delete"
    event = _only(_events(), action)
    assert _deletion_fields(event) == expected
    if expected_label is not None:
        assert (event["target_job_id"], event["target_label"]) == expected_label
    if target == "comment":
        assert event["target_gone"] is True
    if target == "credential" and state == "removed":
        assert (
            _deletion_fields(_only(_events(), "user.ai_credential_delete")) == expected
        )


@pytest.mark.parametrize(
    "target_type",
    [
        "transcript",
        "failure",
        "feedback",
        "audit",
        "database",
        "logs",
        "metadata",
        "settings",
    ],
)
def test_audit_list_never_fills_targets_nothing_removes(
    audit_db: Path, target_type: str
) -> None:
    assert "transcript" not in storage._AUDIT_REMOVAL_ACTIONS
    _insert_audit(
        action="transcript.download" if target_type == "transcript" else "action.other",
        actor="alice",
        target_type=target_type,
        target_id="x",
    )
    assert _deletion_fields(_events()[0]) == _NO_DELETION


async def test_audit_cross_references_mixed_page_in_one_query(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live targets are skipped and gone job/user/provider/setting targets share one query."""
    await _save_job_async(JOB_ID, JOB_NAME)
    await storage.delete_job(JOB_ID)
    await _save_job_async(OTHER_JOB_ID, "live-job")
    await storage.create_user("alice")
    await storage.delete_user("alice")
    await storage.set_server_ai_credential("gemini", "server-key", "admin")
    await storage.delete_server_ai_provider("gemini")
    await storage.set_server_setting("ai_model", "value", "admin")
    await storage.delete_server_setting("ai_model", "root")

    for action, actor, ttype, tid in (
        ("user.job_delete", "bob", "job", JOB_ID),
        ("job.metadata_delete", "alice", "job", JOB_ID),
        ("job.metadata_set", "alice", "job", OTHER_JOB_ID),
        ("admin.user_delete", "root", "user", "alice"),
        ("admin.user_role_change", "root", "user", "alice"),
        ("provider.remove", "root", "provider", "gemini"),
        ("provider.models_set", "root", "provider", "gemini"),
        ("settings.reset", "root", "setting", "ai_model"),
        ("settings.update", "root", "setting", "ai_model"),
    ):
        await storage.insert_audit_event(
            action=action, actor=actor, target_type=ttype, target_id=tid
        )

    calls: list[list[tuple[str, str, str]]] = []
    original = storage._audit_target_deletions

    async def _spy(
        db: Any, keys: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], tuple[str, str, int]]:
        calls.append(list(keys))
        return await original(db, keys)

    monkeypatch.setattr(storage, "_audit_target_deletions", _spy)
    events = (await storage.list_audit_events(limit=50))["events"]

    assert len(events) == 9 and len(calls) == 1
    assert sorted(calls[0]) == sorted(
        [
            ("job", "", JOB_ID),
            ("user", "", "alice"),
            ("provider", "", "gemini"),
            ("setting", "", "ai_model"),
        ]
    )
    assert {e["target_type"] for e in events if e["target_deleted_by"]} == {
        "job",
        "user",
        "provider",
        "setting",
    }


def test_audit_cross_reference_never_enters_the_hash(audit_db: Path) -> None:
    """Read-time deletion fields never enter hash_payload or exports for any target type."""
    _save_job(JOB_ID, JOB_NAME)
    job_del = _delete_job_and_audit(JOB_ID)
    _insert_audit(
        action="job.metadata_delete", actor="alice", target_type="job", target_id=JOB_ID
    )
    _make_user("alice")
    _store_provider_key("gemini")
    _store_setting("ai_model")
    removals = [
        job_del,
        _insert_audit(
            action="admin.user_delete",
            actor="root",
            target_type="user",
            target_id="alice",
        ),
        _insert_audit(
            action="provider.remove",
            actor="root",
            target_type="provider",
            target_id="gemini",
        ),
        _insert_audit(
            action="settings.reset",
            actor="root",
            target_type="setting",
            target_id="ai_model",
        ),
    ]
    _drop_user("alice")
    asyncio.run(storage.delete_server_ai_provider("gemini"))
    asyncio.run(storage.delete_server_setting("ai_model", "root"))

    assert _events()[0]["target_delete_event_id"] == removals[-1]["id"]
    assert _only(_events(), "job.metadata_delete")["target_deleted_by"] == "bob"
    assert asyncio.run(storage.verify_audit_chain())["ok"] is True

    for exported in asyncio.run(_export_all()):
        for name in (
            "target_deleted_by",
            "target_deleted_at",
            "target_delete_event_id",
        ):
            assert name not in exported["hash_payload"]
            assert name not in exported


def test_audit_endpoint_pagination_limit_and_actions(
    app_client, temp_db_path: Path
) -> None:
    """Pagination, ordering, limit cap, and /actions counts/labels."""
    admin_login(app_client)
    _clear_audit(temp_db_path)
    for index in range(5):
        _insert_audit(action=f"action.{index}", actor="alice", target_id=str(index))

    first = app_client.get("/api/admin/audit", params={"limit": 2}).json()
    assert first["total"] == 5
    assert [e["action"] for e in first["events"]] == ["action.4", "action.3"]
    last = app_client.get("/api/admin/audit", params={"limit": 2, "offset": 4}).json()
    assert [e["action"] for e in last["events"]] == ["action.0"]

    assert app_client.get("/api/admin/audit", params={"limit": 501}).status_code == 422
    assert app_client.get("/api/admin/audit", params={"limit": 500}).status_code == 200

    for _ in range(3):
        _insert_audit(action="auth.login", actor="alice")
    _insert_audit(action="user.job_delete", actor="bob")
    actions = {
        entry["action"]: entry
        for entry in app_client.get("/api/admin/audit/actions").json()["actions"]
    }
    assert actions["auth.login"]["count"] == 3
    assert actions["auth.login"]["label"] == "Auth Login"
    assert actions["auth.login"]["last_seen"]
    assert actions["user.job_delete"]["count"] == 1
    assert actions["user.job_delete"]["label"] == "User Job Delete"


def test_audit_endpoints_admin_gating_and_validation(app_client) -> None:
    """Non-admin and unauthenticated callers get 403 on all audit endpoints; invalid export format is 422."""
    session = _registered_user_session(app_client, "bob")
    for path in (
        "/api/admin/audit",
        "/api/admin/audit/actions",
        "/api/admin/audit/verify",
        "/api/admin/audit/export?format=json",
    ):
        assert app_client.get(path, **session).status_code == 403, path

    app_client.cookies.clear()
    for path in (
        "/api/admin/audit",
        "/api/admin/audit/actions",
        "/api/admin/audit/stream",
        "/api/admin/audit/verify",
    ):
        assert app_client.get(path).status_code == 403, path

    admin_login(app_client)
    assert (
        app_client.get("/api/admin/audit/export", params={"format": "xml"}).status_code
        == 422
    )


# --- SSE stream ------------------------------------------------------------


def _sse_payload(chunk: str) -> dict[str, Any]:
    return json.loads(chunk.split("data: ", 1)[1].removesuffix("\n\n"))


async def test_audit_stream_emits_redacts_and_requires_admin(audit_db: Path) -> None:
    """SSE stream requires admin, emits new events, and strips nested credentials."""
    from rootcoz.auth import principal as auth_principal

    anon = AsyncMock()
    auth_principal.attach_principal(anon, auth_principal.ANONYMOUS_PRINCIPAL)
    with pytest.raises(Exception) as exc_info:
        await main.stream_audit_events(anon)
    assert getattr(exc_info.value, "status_code", None) == 403

    request = AsyncMock()
    auth_principal.attach_principal(
        request,
        auth_principal.Principal(
            username="admin", role="admin", is_admin=True, authenticated=True
        ),
    )
    request.is_disconnected = AsyncMock(return_value=False)

    response = await main.stream_audit_events(request)
    body = response.body_iterator
    assert await asyncio.wait_for(anext(body), timeout=1) == ": connected\n\n"
    try:
        pending = asyncio.create_task(anext(body))
        await asyncio.sleep(0)
        await main.record_audit(
            action="admin.user_create",
            actor="admin",
            message="Admin 'admin' created reviewer user 'carol'",
            target_type="user",
            target_id="carol",
        )
        chunk = await asyncio.wait_for(pending, timeout=1)
        assert chunk.startswith("event: audit:event\ndata: ")
        payload = _sse_payload(chunk)
        assert (payload["action"], payload["target_id"]) == (
            "admin.user_create",
            "carol",
        )
        assert payload["created_at"]

        pending2 = asyncio.create_task(anext(body))
        await asyncio.sleep(0)
        main.notify_audit_event(
            {
                "action": "admin.setting_set",
                "details": {
                    "request_params": {
                        "jira_api_token": "s3cret-value",
                        "job_name": "job-1",
                    }
                },
            }
        )
        chunk2 = await asyncio.wait_for(pending2, timeout=1)
        assert "s3cret-value" not in chunk2
        assert _sse_payload(chunk2)["details"]["request_params"] == {
            "job_name": "job-1"
        }
    finally:
        await body.aclose()


async def test_slow_audit_subscriber_gets_one_gap_event(audit_db: Path) -> None:
    """Dropped payloads are reported once, then normal events flow again."""
    broadcast = main._PayloadBroadcast()
    overflow = 3
    async with broadcast.subscribe() as subscription:
        for index in range(main._SSE_QUEUE_MAXSIZE + overflow):
            broadcast.publish({"id": index})
        await asyncio.sleep(0)
        await asyncio.sleep(0)  # let call_soon_threadsafe enqueue everything

        request = AsyncMock()
        request.is_disconnected = AsyncMock(return_value=False)

        def _render(event: dict[str, Any]) -> str:
            return f"event: audit:event\ndata: {json.dumps(event)}\n\n"

        chunks = main._queue_sse_events(
            request, subscription, _render, gap_event="audit-gap"
        )
        try:
            assert await anext(chunks) == ": connected\n\n"
            gap = await anext(chunks)
            assert gap.startswith("event: audit-gap\ndata: ")
            assert _sse_payload(gap) == {"dropped": overflow}
            assert _sse_payload(await anext(chunks)) == {"id": 0}

            broadcast.publish({"id": "late"})
            late = None
            for _ in range(main._SSE_QUEUE_MAXSIZE + 2):
                late = await asyncio.wait_for(anext(chunks), timeout=1)
                # No second gap: the count was reported and reset.
                assert not late.startswith("event: audit-gap")
                if _sse_payload(late) == {"id": "late"}:
                    break
            assert late is not None and _sse_payload(late) == {"id": "late"}
        finally:
            await chunks.aclose()


# --- tamper evidence: the hash chain --------------------------------------

_LEGACY_AUDIT_SCHEMA = """
    CREATE TABLE audit_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        actor TEXT NOT NULL,
        actor_role TEXT,
        is_admin INTEGER NOT NULL DEFAULT 0,
        action TEXT NOT NULL,
        target_type TEXT,
        target_id TEXT,
        outcome TEXT NOT NULL DEFAULT 'success',
        details TEXT DEFAULT '{}',
        request_ip TEXT
    )
"""


def _chain_rows(db_path: Path) -> list[tuple[int, str | None, str | None]]:
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT id, prev_hash, entry_hash FROM audit_events ORDER BY id"
        ).fetchall()


# The v1 hash field list, frozen here as the literal the pre-v2 code covered.
# Restating it (instead of importing ``storage._AUDIT_HASH_FIELDS``) is what
# makes these tests prove old hashes still verify: an edit to the storage list
# fails here rather than silently un-verifying every stored row.
_V1_HASH_FIELDS = (
    "id",
    "created_at",
    "actor",
    "actor_role",
    "is_admin",
    "action",
    "target_type",
    "target_id",
    "outcome",
    "details",
    "request_ip",
)
_V1_INSERT_COLUMNS = (
    "created_at",
    "actor",
    "actor_role",
    "is_admin",
    "action",
    "target_type",
    "target_id",
    "outcome",
    "details",
    "request_ip",
    "throttle_rescue",
    "prev_hash",
)


def _insert_pre_v2_row(
    db_path: Path, *, prev_hash: str = storage._AUDIT_GENESIS_HASH, **fields: Any
) -> dict[str, Any]:
    """Write a row exactly as the pre-v2 code wrote it: version 1, v1 hash."""
    row: dict[str, Any] = {
        "created_at": storage.audit_timestamp(),
        "actor": "alice",
        "actor_role": None,
        "is_admin": 0,
        "action": "auth.login",
        "target_type": None,
        "target_id": None,
        "outcome": "success",
        "details": "{}",
        "request_ip": None,
        "throttle_rescue": 0,
        "prev_hash": prev_hash,
        "hash_version": 1,
    }
    row.update(fields)
    with sqlite3.connect(db_path) as conn:
        cursor = conn.execute(
            f"INSERT INTO audit_events ({', '.join(_V1_INSERT_COLUMNS)})"
            f" VALUES ({', '.join('?' * len(_V1_INSERT_COLUMNS))})",
            tuple(row[name] for name in _V1_INSERT_COLUMNS),
        )
        row["id"] = cursor.lastrowid
        payload = json.dumps(
            {name: row[name] for name in _V1_HASH_FIELDS},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        row["entry_hash"] = hashlib.sha256((payload + prev_hash).encode()).hexdigest()
        conn.execute(
            "UPDATE audit_events SET hash_version = 1, entry_hash = ? WHERE id = ?",
            (row["entry_hash"], row["id"]),
        )
    return row


def _insert_pre_chain_row(db_path: Path, **fields: Any) -> dict[str, Any]:
    """Write a row as the pre-chain code did: NULL ``prev_hash``/``entry_hash``."""
    row: dict[str, Any] = {
        "created_at": "2021-03-04T05:06:07.000000Z",
        "actor": "alice",
        "action": "auth.login",
    }
    row.update(fields)
    with sqlite3.connect(db_path) as conn:
        cursor = conn.execute(
            f"INSERT INTO audit_events ({', '.join(row)})"
            f" VALUES ({', '.join('?' * len(row))})",
            tuple(row.values()),
        )
        row["id"] = cursor.lastrowid
    return row


async def test_chain_links_v2_and_pre_v2_rows(audit_db: Path) -> None:
    """Chained rows link to predecessor (including pre-v2 v1 rows); v2 covers throttle_rescue."""
    old = _insert_pre_v2_row(audit_db)
    e1 = await storage.insert_audit_event(action="action.0", actor="alice")
    e2 = await storage.insert_audit_event(action="auth.login_failed", actor="mallory")
    assert e1 is not None and e2 is not None
    assert (e1["hash_version"], e2["hash_version"]) == (2, 2)
    assert e1["prev_hash"] == old["entry_hash"]

    rows = _chain_rows(audit_db)
    assert rows[0][1] == storage._AUDIT_GENESIS_HASH
    assert rows[0][2] == old["entry_hash"]
    assert rows[1][1] == rows[0][2] and rows[2][1] == rows[1][2]
    assert all(row[2] for row in rows)

    payloads = [json.loads(r["hash_payload"]) for r in await _export_all()]
    assert payloads[-1]["throttle_rescue"] == 0
    assert await storage.verify_audit_chain() == {
        "checked": 3,
        "legacy": 0,
        "ok": True,
        "first_broken_id": None,
        "truncated": False,
        "truncated_before_id": None,
    }


@pytest.mark.parametrize(
    ("mutation", "broken_idx"),
    [
        ("tamper_actor", 1),
        ("tamper_rescue", 1),
        ("delete_middle", 2),
        ("delete_prefix", 2),
        ("clear_newest_hash", 3),
        ("clear_middle_hash", 1),
    ],
)
async def test_verify_chain_flags_tampering_deletion_and_cleared_hashes(
    audit_db: Path, mutation: str, broken_idx: int
) -> None:
    """Every tampering, mid/prefix deletion, or cleared hash breaks chain verification."""
    events = [
        await storage.insert_audit_event(action=f"action.{i}", actor="alice")
        for i in range(4)
    ]
    assert all(e is not None for e in events)
    ids = [e["id"] for e in events]  # type: ignore[index]

    with sqlite3.connect(audit_db) as conn:
        if mutation == "tamper_actor":
            conn.execute(
                "UPDATE audit_events SET actor = 'mallory' WHERE id = ?", (ids[1],)
            )
        elif mutation == "tamper_rescue":
            conn.execute(
                "UPDATE audit_events SET throttle_rescue = 1 WHERE id = ?", (ids[1],)
            )
        elif mutation == "delete_middle":
            conn.execute("DELETE FROM audit_events WHERE id = ?", (ids[1],))
        elif mutation == "delete_prefix":
            conn.execute("DELETE FROM audit_events WHERE id <= ?", (ids[1],))
        elif mutation == "clear_newest_hash":
            conn.execute(
                "UPDATE audit_events SET actor = 'mallory', entry_hash = NULL WHERE id = ?",
                (ids[3],),
            )
        else:
            conn.execute(
                "UPDATE audit_events SET entry_hash = NULL WHERE id = ?", (ids[1],)
            )

    result = await storage.verify_audit_chain()
    assert result["ok"] is False
    assert result["first_broken_id"] == ids[broken_idx]
    assert result["legacy"] == 0
    if mutation == "delete_prefix":
        assert (result["truncated"], result["truncated_before_id"]) == (False, None)


async def test_verify_chain_retention_pruning_and_checkpoints(audit_db: Path) -> None:
    """Row-cap & cutoff pruning advance the checkpoint; tampering inside surviving rows still fails."""
    events = [
        await storage.insert_audit_event(action=f"action.{i}", actor="alice")
        for i in range(6)
    ]
    assert await storage.enforce_audit_row_cap(5) == 1
    assert await storage.enforce_audit_row_cap(3) == 2

    with sqlite3.connect(audit_db) as conn:
        checkpoint = conn.execute(
            "SELECT pruned_through_id, pruned_last_hash FROM audit_chain_state"
        ).fetchone()
    assert checkpoint == (events[2]["id"], events[2]["entry_hash"])
    assert await storage.verify_audit_chain() == {
        "checked": 3,
        "legacy": 0,
        "ok": True,
        "first_broken_id": None,
        "truncated": True,
        "truncated_before_id": events[3]["id"],
    }

    # Prune by cutoff advances the checkpoint too.
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "UPDATE audit_events SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
            (events[3]["id"],),
        )
    assert await storage.prune_audit_events("2021-01-01 00:00:00") == 1
    after_cutoff = await storage.verify_audit_chain()
    assert (after_cutoff["ok"], after_cutoff["truncated"]) == (True, True)
    assert after_cutoff["truncated_before_id"] == events[4]["id"]

    # A pruned boundary must not hide tampering in a surviving row.
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "UPDATE audit_events SET actor = 'mallory' WHERE id = ?",
            (events[4]["id"],),
        )
    tampered = await storage.verify_audit_chain()
    assert (tampered["truncated"], tampered["ok"], tampered["first_broken_id"]) == (
        True,
        False,
        events[4]["id"],
    )


async def test_verify_chain_legacy_rows_and_limit(audit_db: Path) -> None:
    """Pre-chain NULL rows count as legacy (not broken); limit checks only newest rows."""
    for _ in range(2):
        _insert_pre_chain_row(audit_db)
    chained = [
        await storage.insert_audit_event(action=f"action.{i}", actor="alice")
        for i in range(4)
    ]

    assert await storage.verify_audit_chain() == {
        "checked": 4,
        "legacy": 2,
        "ok": True,
        "first_broken_id": None,
        "truncated": False,
        "truncated_before_id": None,
    }
    assert _chain_rows(audit_db)[0][2] is None

    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "UPDATE audit_events SET actor = 'mallory' WHERE id = ?",
            (chained[0]["id"],),
        )
    assert await storage.verify_audit_chain(limit=2) == {
        "checked": 2,
        "legacy": 0,
        "ok": True,
        "first_broken_id": None,
        "truncated": False,
        "truncated_before_id": None,
    }
    everything = await storage.verify_audit_chain()
    assert (everything["ok"], everything["first_broken_id"]) == (
        False,
        chained[0]["id"],
    )


async def test_concurrent_inserts_keep_one_linear_chain(audit_db: Path) -> None:
    await asyncio.gather(
        *(
            storage.insert_audit_event(action=f"action.{index}", actor="alice")
            for index in range(6)
        )
    )
    result = await storage.verify_audit_chain()
    assert (result["checked"], result["ok"]) == (6, True)


# --- created_at is explicit UTC & timezone-correct filtering --------------


def test_audit_timestamp_utc_and_legacy_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UTC markers, naive/offset conversion, and idempotent legacy table migration."""
    assert (
        storage.audit_timestamp(datetime(2026, 6, 15, 12))
        == "2026-06-15T12:00:00.000000Z"
    )
    assert (
        storage.audit_timestamp(
            datetime(2026, 6, 15, 14, tzinfo=timezone(timedelta(hours=2)))
        )
        == "2026-06-15T12:00:00.000000Z"
    )

    db_path = tmp_path / "legacy.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(_LEGACY_AUDIT_SCHEMA)
        conn.execute(
            "INSERT INTO audit_events (created_at, actor, action)"
            " VALUES ('2021-03-04 05:06:07', 'alice', 'auth.login')"
        )

    asyncio.run(storage.init_db())
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT created_at, prev_hash, entry_hash FROM audit_events"
        ).fetchone() == ("2021-03-04T05:06:07.000000Z", None, None)

    # Idempotent on second init.
    asyncio.run(storage.init_db())
    with sqlite3.connect(db_path) as conn:
        assert (
            conn.execute("SELECT created_at FROM audit_events").fetchone()[0]
            == "2021-03-04T05:06:07.000000Z"
        )
    assert asyncio.run(storage.verify_audit_chain())["legacy"] == 1

    event = asyncio.run(storage.insert_audit_event(action="auth.login", actor="alice"))
    assert event is not None and event["created_at"].endswith("Z")
    parsed = datetime.fromisoformat(event["created_at"])
    assert parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)


def _set_created_at(db_path: Path, event_id: int, value: str) -> None:
    """Rewrite one row's ``created_at`` (to place it on a known instant)."""
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE audit_events SET created_at = ? WHERE id = ?", (value, event_id)
        )


def test_audit_endpoint_timezone_and_date_bounds(
    app_client, temp_db_path: Path
) -> None:
    """Explicit offsets, date-only UTC day bounds, and naive UTC bounds all filter accurately."""
    admin_login(app_client)
    _clear_audit(temp_db_path)
    early = _insert_audit(action="action.early", actor="alice")
    _set_created_at(temp_db_path, early["id"], "2026-06-15T00:00:00.000000Z")
    mid = _insert_audit(action="action.mid", actor="alice")
    _set_created_at(temp_db_path, mid["id"], "2026-06-15T22:30:00.000000Z")
    late = _insert_audit(action="action.late", actor="alice")
    _set_created_at(temp_db_path, late["id"], "2026-06-15T23:59:59.999999Z")

    # Explicit +02:00 offset: 2026-06-16T00:30+02:00 == 2026-06-15T22:30Z.
    same = app_client.get(
        "/api/admin/audit",
        params={
            "since": "2026-06-16T00:30:00+02:00",
            "until": "2026-06-16T01:00:00+02:00",
        },
    ).json()
    assert [e["action"] for e in same["events"]] == ["action.mid"]
    assert (
        app_client.get(
            "/api/admin/audit", params={"since": "2026-06-16T02:00:00+02:00"}
        ).json()["events"]
        == []
    )

    # Date-only bounds span the whole UTC day.
    day = app_client.get(
        "/api/admin/audit", params={"since": "2026-06-15", "until": "2026-06-15"}
    ).json()
    assert [e["action"] for e in day["events"]] == [
        "action.late",
        "action.mid",
        "action.early",
    ]

    # Naive timestamp is read as UTC; invalid timestamp returns 400.
    naive = app_client.get(
        "/api/admin/audit", params={"until": "2026-06-15T22:30:00"}
    ).json()
    assert [e["action"] for e in naive["events"]] == ["action.mid", "action.early"]
    assert (
        app_client.get("/api/admin/audit", params={"since": "yesterday"}).status_code
        == 400
    )


# --- GET /api/admin/audit/verify ------------------------------------------


def test_audit_verify_endpoint_reports_an_intact_and_a_broken_chain(
    app_client, temp_db_path: Path
) -> None:
    admin_login(app_client)
    _clear_audit(temp_db_path)
    first = _insert_audit(action="action.one", actor="alice")
    _insert_audit(action="action.two", actor="alice")

    intact = app_client.get("/api/admin/audit/verify")
    assert intact.status_code == 200 and intact.json() == {
        "checked": 2,
        "legacy": 0,
        "ok": True,
        "first_broken_id": None,
        "truncated": False,
        "truncated_before_id": None,
    }

    with sqlite3.connect(temp_db_path) as conn:
        conn.execute(
            "UPDATE audit_events SET outcome = 'denied' WHERE id = ?", (first["id"],)
        )
    broken = app_client.get("/api/admin/audit/verify").json()
    assert (broken["ok"], broken["first_broken_id"]) == (False, first["id"])

    window = app_client.get("/api/admin/audit/verify", params={"limit": 1}).json()
    assert (window["checked"], window["ok"]) == (1, True)


# --- GET /api/admin/audit/export ------------------------------------------


def _export(client, **params: Any) -> Any:
    return client.get("/api/admin/audit/export", params=params)


def test_audit_export_json_payload_verification_and_tamper(
    app_client, temp_db_path: Path
) -> None:
    """JSON export walks oldest-first, carries verifiable hash_payload/details_raw, and exposes tampering."""
    admin_login(app_client)
    _clear_audit(temp_db_path)
    stored = [
        _insert_audit(
            action="user.job_delete",
            actor="alice",
            actor_role="admin",
            is_admin=True,
            target_type="job",
            target_id="job-1",
            details={"n": 1, "note": "naïve"},
            request_ip="203.0.113.9",
        ),
        _insert_audit(action="action.1", actor="bob", details={"n": 2}),
    ]

    response = _export(app_client, format="json")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert (
        response.headers["content-disposition"]
        == "attachment; filename=audit-export.json"
    )
    events = response.json()
    assert [e["id"] for e in events] == [row["id"] for row in stored]
    assert events[1]["prev_hash"] == events[0]["entry_hash"]
    for event in events:
        assert len(event["entry_hash"]) == 64
        assert _export_hash(event) == event["entry_hash"]

    first = events[0]
    assert first["is_admin"] is True
    assert json.loads(first["hash_payload"]) == {
        "id": stored[0]["id"],
        "created_at": stored[0]["created_at"],
        "actor": "alice",
        "actor_role": "admin",
        "is_admin": 1,
        "action": "user.job_delete",
        "target_type": "job",
        "target_id": "job-1",
        "outcome": "success",
        "details": '{"n":1,"note":"naïve"}',
        "request_ip": "203.0.113.9",
        "throttle_rescue": 0,
    }
    assert json.loads(first["details_raw"]) == first["details"]
    assert json.loads(first["hash_payload"])["details"] == first["details_raw"]

    # Recompute directly from details_raw + hash_version.
    restored = {name: first[name] for name in storage._audit_hash_fields(first)}
    restored["is_admin"] = int(bool(first["is_admin"]))
    restored["details"] = first["details_raw"]
    restored["hash_version"] = first["hash_version"]
    assert (
        storage._audit_entry_hash(restored, first["prev_hash"])
        == stored[0]["entry_hash"]
    )

    # Direct DB tamper breaks both export hash_payload verification and /verify.
    with sqlite3.connect(temp_db_path) as conn:
        conn.execute(
            "UPDATE audit_events SET details = ? WHERE id = ?",
            ('{"n":999}', stored[0]["id"]),
        )
    after = _export(app_client, format="json").json()[0]
    assert after["entry_hash"] == first["entry_hash"]
    assert after["hash_payload"] != first["hash_payload"]
    assert _export_hash(after) != after["entry_hash"]
    assert (
        app_client.get("/api/admin/audit/verify").json()["first_broken_id"]
        == stored[0]["id"]
    )


def test_audit_export_filters_and_streaming_batch_size(
    app_client, temp_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_login(app_client)
    _clear_audit(temp_db_path)
    for index in range(5):
        _insert_audit(
            action=f"action.{index}",
            actor="alice",
            outcome="denied" if index == 2 else "success",
        )
    monkeypatch.setattr(main, "_AUDIT_EXPORT_BATCH", 2)

    all_events = _export(app_client, format="json").json()
    assert [e["action"] for e in all_events] == [f"action.{i}" for i in range(5)]

    filtered = _export(app_client, format="json", outcome="denied").json()
    assert [e["action"] for e in filtered] == ["action.2"]


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_audit_export_mixed_v1_v2_and_legacy_rows(
    app_client, temp_db_path: Path, fmt: str
) -> None:
    """Mixed v1+v2 rows verify against their own versions; pre-chain legacy rows omit hash_payload."""
    admin_login(app_client)
    _clear_audit(temp_db_path)
    legacy = _insert_pre_chain_row(temp_db_path, action="auth.login")
    v1 = _insert_pre_v2_row(temp_db_path, action="auth.login_failed")
    v2 = _insert_audit(action="action.chained", actor="alice")

    if fmt == "json":
        rows = {e["id"]: e for e in _export(app_client, format="json").json()}
        assert "hash_payload" not in rows[legacy["id"]]
    else:
        rows = {
            int(r["id"]): r
            for r in csv.DictReader(io.StringIO(_export(app_client, format="csv").text))
        }
        assert rows[legacy["id"]]["hash_payload"] == ""

    assert not rows[legacy["id"]].get("hash_payload")
    for row_id, expected_ver in ((v1["id"], 1), (v2["id"], 2)):
        row = rows[row_id]
        assert int(row["hash_version"]) == expected_ver
        assert _export_hash(row) == row["entry_hash"]
        assert ("throttle_rescue" in json.loads(row["hash_payload"])) is (
            expected_ver == 2
        )
    verify = app_client.get("/api/admin/audit/verify").json()
    assert (verify["ok"], verify["legacy"]) == (True, 1)


def test_audit_export_csv_columns_verification_and_formulas(
    app_client, temp_db_path: Path
) -> None:
    """CSV export carries documented columns, verifies hashes, neutralizes formulas, and unescapes back."""
    admin_login(app_client)
    _clear_audit(temp_db_path)
    formula = "=cmd|' /C calc'!A0"
    normal = _insert_audit(
        action="user.job_delete",
        actor="alice",
        actor_role="operator",
        target_type="job",
        target_id="job-1",
        details={"reason": 'quote ", comma , and naïveté'},
        request_ip="203.0.113.9",
    )
    flagged_stored = _insert_audit(
        action="auth.login_failed",
        actor=formula,
        actor_role="anon",
        target_type="user",
        target_id="'quoted",
        outcome="failure",
        details={"note": formula},
        request_ip="@SUM(1+1)",
    )

    response = _export(app_client, format="csv")
    assert response.status_code == 200, response.text
    assert (
        response.headers["content-disposition"]
        == "attachment; filename=audit-export.csv"
    )
    reader = csv.DictReader(io.StringIO(response.text))
    rows = list(reader)
    assert reader.fieldnames == [
        "id",
        "created_at",
        "actor",
        "actor_role",
        "is_admin",
        "action",
        "target_type",
        "target_id",
        "outcome",
        "request_ip",
        "details",
        "hash_version",
        "prev_hash",
        "entry_hash",
        "hash_payload",
    ]
    assert len(rows) == 2
    assert rows[1]["prev_hash"] == rows[0]["entry_hash"]
    for row in rows:
        assert _export_hash(row) == row["entry_hash"]
        payload = json.loads(row["hash_payload"])
        assert payload["is_admin"] == int(row["is_admin"])
        assert payload["details"] == row["details"]

    r_norm, r_flag = rows
    assert r_norm["id"] == str(normal["id"]) and r_norm["id"].isdigit()
    assert r_norm["is_admin"] == "0" and r_norm["hash_version"] == "2"
    assert (r_norm["actor"], r_norm["actor_role"], r_norm["target_id"]) == (
        "alice",
        "operator",
        "job-1",
    )
    assert r_norm["prev_hash"] == storage._AUDIT_GENESIS_HASH

    # Formula neutralization + invertible unescape back to the exact hashed row.
    assert r_flag["actor"] == f"'{formula}"
    assert r_flag["target_id"] == "''quoted"
    assert r_flag["request_ip"] == "'@SUM(1+1)"
    assert r_flag["details"] == f'{{"note":"{formula}"}}'

    payload = json.loads(r_flag["hash_payload"])
    restored = {
        "id": int(r_flag["id"]),
        "created_at": r_flag["created_at"],
        "actor": _csv_unescape(r_flag["actor"]),
        "actor_role": _csv_unescape(r_flag["actor_role"]),
        "is_admin": int(r_flag["is_admin"]),
        "action": _csv_unescape(r_flag["action"]),
        "target_type": _csv_unescape(r_flag["target_type"]),
        "target_id": _csv_unescape(r_flag["target_id"]),
        "outcome": _csv_unescape(r_flag["outcome"]),
        "details": _csv_unescape(r_flag["details"]),
        "request_ip": _csv_unescape(r_flag["request_ip"]),
        "throttle_rescue": payload["throttle_rescue"],
        "hash_version": int(r_flag["hash_version"]),
    }
    assert restored["actor"] == formula and restored["target_id"] == "'quoted"
    assert (
        storage._audit_entry_hash(restored, flagged_stored["prev_hash"])
        == flagged_stored["entry_hash"]
    )


async def test_iter_audit_events_never_repeats_a_row_while_writes_continue(
    audit_db: Path,
) -> None:
    """Keyset paging: rows inserted mid-export cannot shift a yielded row."""
    created = []
    for index in range(3):
        event = await storage.insert_audit_event(
            action=f"action.{index}", actor="alice"
        )
        assert event is not None
        created.append(event["id"])

    exported: list[int] = []
    batches = 0
    async for batch in storage.iter_audit_events(batch_size=2):
        batches += 1
        exported.extend(event["id"] for event in batch)
        if batches == 1:
            for index in range(2):
                await storage.insert_audit_event(action=f"late.{index}", actor="alice")

    assert exported[: len(created)] == created
    assert exported == sorted(set(exported))
    assert len(exported) == len(created) + 2


@pytest.mark.parametrize(
    ("name", "stored", "exported"),
    [
        ("actor", "=cmd|' /C calc'!A0", "'=cmd|' /C calc'!A0"),
        ("actor", "-x", "'-x"),
        ("actor", "'quoted", "''quoted"),
        ("actor", "alice", "alice"),
        ("id", "-1", "-1"),
    ],
)
def test_audit_csv_escaping_is_invertible(
    name: str, stored: str, exported: str
) -> None:
    """Escaping is one added apostrophe, so it is always undoable."""
    assert main._audit_csv_cell(name, stored) == exported
    assert _csv_unescape(exported) == stored


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_audit_export_strips_sensitive_detail_fields(
    app_client, temp_db_path: Path, fmt: str
) -> None:
    admin_login(app_client)
    _clear_audit(temp_db_path)
    _insert_audit(
        action="admin.db_query",
        actor="alice",
        details={"request_params": {"github_token": _SECRET, "job_name": "keep"}},
    )

    response = _export(app_client, format=fmt)
    assert response.status_code == 200, response.text
    assert _SECRET not in response.text
    if fmt == "json":
        event = response.json()[0]
        assert event["details"] == {"request_params": {"job_name": "keep"}}
        assert "hash_payload" not in event and "details_raw" not in event
    else:
        row = next(iter(csv.DictReader(io.StringIO(response.text))))
        assert row["details"] == '{"request_params":{"job_name":"keep"}}'
        assert row["hash_payload"] == ""


# --- AUDIT_MAX_ROWS size ceiling ------------------------------------------


async def test_audit_row_cap_enforcement(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero disables cap; positive cap deletes oldest rows and works with retention=0."""
    for index in range(5):
        await storage.insert_audit_event(action=f"action.{index}", actor="alice")

    assert await storage.enforce_audit_row_cap(0) == 0
    assert (await storage.list_audit_events())["total"] == 5

    assert await storage.enforce_audit_row_cap(3) == 2
    assert [e["action"] for e in (await storage.list_audit_events())["events"]] == [
        "action.4",
        "action.3",
        "action.2",
    ]

    monkeypatch.setattr(main, "_last_audit_prune_at", 0.0)
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(audit_retention_days=0, audit_max_rows=2),
    )
    assert await main.prune_audit_events_periodically() == 1
    assert [e["action"] for e in (await storage.list_audit_events())["events"]] == [
        "action.4",
        "action.3",
    ]


# --- audit write failure signal -------------------------------------------


def _health_settings() -> SimpleNamespace:
    return SimpleNamespace(jenkins_url="", reportportal_enabled=False)


async def test_audit_write_health_and_error_logging(
    audit_db: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Healthy on clean write; write failure logs ERROR and degrades health."""
    monkeypatch.setattr(monitoring, "_audit_write_failures", 0)
    monkeypatch.setattr(monitoring, "_audit_suppressed_auth_events", 0)
    await main.record_audit(action="auth.login", actor="alice", message="m")
    with patch.object(
        monitoring, "check_ai_provider", AsyncMock(return_value={"status": "ok"})
    ):
        ok_health = await monitoring.build_health_response(
            _health_settings(), str(audit_db)
        )
    assert ok_health["status"] == "healthy"
    assert ok_health["checks"]["audit"] == {
        "status": "ok",
        "write_failures": 0,
        "suppressed_auth_events": 0,
    }

    caplog.set_level(logging.INFO)
    with (
        capture_main_logs(caplog, logging.INFO),
        patch.object(
            storage,
            "insert_audit_event",
            AsyncMock(side_effect=sqlite3.OperationalError("database is locked")),
        ),
    ):
        await main.record_audit(action="auth.login", actor="alice", message="m")

    assert monitoring._audit_write_failures == 1
    record = next(
        r for r in caplog.records if "Failed to persist audit event" in r.getMessage()
    )
    assert record.levelno == logging.ERROR
    assert "1 audit write failure(s)" in record.getMessage()

    with patch.object(
        monitoring, "check_ai_provider", AsyncMock(return_value={"status": "ok"})
    ):
        deg = await monitoring.build_health_response(_health_settings(), str(audit_db))
    assert deg["status"] == "degraded"
    assert deg["checks"]["audit"] == {
        "status": "degraded",
        "write_failures": 1,
        "suppressed_auth_events": 0,
    }


def test_metrics_expose_the_audit_write_failure_gauge(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(monitoring, "_audit_write_failures", 3)
    assert "rootcoz_audit_write_failures 3" in app_client.get("/metrics").text


# --- redaction of credential-shaped text ----------------------------------


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        # Provider / cloud / PEM credential patterns
        (
            {
                "reason": "rotated sk-live-4f9c2b7d1e6a8c3f5b0d2e7a9c4b6f8d for alice"
            },  # pragma: allowlist secret  # gitleaks:allow
            {"reason": "rotated [redacted] for alice"},
        ),
        (
            {
                "reason": "rotated ddsat_9f8e7d6c5b4a39281706f5e4d3c2b1a0 for alice"
            },  # pragma: allowlist secret  # gitleaks:allow
            {"reason": "rotated [redacted] for alice"},
        ),
        (
            {
                "reason": "rotated ddapp_4f9c2b7d1e6a8c3f5b0d for alice",  # pragma: allowlist secret  # gitleaks:allow
            },
            {"reason": "rotated [redacted] for alice"},
        ),
        (
            {
                "reason": "rotated ghp_9f8e7d6c5b4a39281706f5e4d3c2b1a0ffee for alice",  # pragma: allowlist secret  # gitleaks:allow
            },
            {"reason": "rotated [redacted] for alice"},
        ),
        (
            {
                "reason": "rotated github_pat_11ABCDEFG0abcdefghijklmnop for alice",  # pragma: allowlist secret  # gitleaks:allow
            },
            {"reason": "rotated [redacted] for alice"},
        ),
        (
            {
                "reason": "rotated xoxb-123456789012-abcdefghijkl for alice",  # pragma: allowlist secret  # gitleaks:allow
            },
            {"reason": "rotated [redacted] for alice"},
        ),
        (
            {
                "reason": "rotated AKIAIOSFODNN7EXAMPLE for alice",  # pragma: allowlist secret  # gitleaks:allow
            },
            {"reason": "rotated [redacted] for alice"},
        ),
        (
            {"reason": "rotated dGhpcy1pcy1hLXZlcnktbG9uZy1zZWNyZXQtdG9rZW4 for alice"},
            {"reason": "rotated [redacted] for alice"},
        ),
        (
            {
                "reason": "rotated -----BEGIN RSA "
                + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n"
                + "-----END RSA "
                + "PRIVATE KEY----- for alice"
            },
            {"reason": "rotated [redacted] for alice"},
        ),
        # Long opaque / mixed-case / hex tokens (>=24 chars) and nested lists
        (
            {"note": "pasted AbCdEf0123456789AbCdEf0123456789 here"},
            {"note": "pasted [redacted] here"},
        ),
        (
            {"note": "pasted AbCdEfGhIjKlMnOpQrStUvWx here"},
            {"note": "pasted [redacted] here"},
        ),
        (
            {"note": "pasted AbCdEfGhIjKlMnOpQrStUvWxYzAbCdEfGhIjKlMn here"},
            {"note": "pasted [redacted] here"},
        ),
        (
            {
                "note": "pasted Ab3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW here",  # pragma: allowlist secret  # gitleaks:allow
            },
            {"note": "pasted [redacted] here"},
        ),
        (
            {
                "note": "0123456789abcdef0123456789abcdef",  # pragma: allowlist secret  # gitleaks:allow
            },
            {"note": "[redacted]"},
        ),
        (
            {"notes": ["first is fine", "second has sk-live-abc123def456ghi789jkl012"]},
            {"notes": ["first is fine", "second has [redacted]"]},
        ),
    ],
)
def test_redact_details_scrubs_credential_and_token_text(
    details: dict[str, Any], expected: dict[str, Any]
) -> None:
    assert main._redact_details(details) == expected


@pytest.mark.parametrize(
    ("details", "keeps_in_sentence"),
    [
        (
            {
                "reason": "Admin alice deleted job 42 after the review finished",
                "count": 3,
                "is_admin": True,
                "nothing": None,
                "keys": ["ai_model"],
                "notes": ["no secret here either"],
            },
            False,
        ),
        (
            {
                "test_name": "com.example.PaymentServiceTest.testChargeDeclinesWhenCardExpired"
            },
            False,
        ),
        ({"test_name": "PaymentServiceTestChargeDeclinesWhenCardExpired"}, False),
        (
            {
                "sql_hash": "4f9c2b7d1e6a8c3f5b0d2e7a9c4b6f8d",  # pragma: allowlist secret
            },
            False,
        ),
        (
            {
                "sql_hash": "4f9c2b7d1e6a8c3f5b0d2e7a9c4b6f8d1a2b3c4d",  # pragma: allowlist secret
            },
            False,
        ),
        ({"note": f"the {'miscellaneous' * 5} value"}, False),
        ({"value": "123e4567-e89b-12d3-a456-426614174000"}, True),
        ({"value": "claude-sonnet-4-5-20250929"}, True),
        ({"value": "test_foo_20240101_abcdef"}, True),
    ],
)
def test_redact_details_keeps_normal_and_identifier_values(
    details: dict[str, Any], keeps_in_sentence: bool
) -> None:
    assert main._redact_details(details) == details
    if keeps_in_sentence:
        for value in details.values():
            assert (
                value
                in main._redact_details({"note": f"handled {value} today"})["note"]
            )


async def test_record_audit_scrubs_a_secret_pasted_into_free_text(
    audit_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    secret = "ghp_9f8e7d6c5b4a39281706f5e4d3c2b1a0ffee"  # pragma: allowlist secret  # gitleaks:allow
    with capture_main_logs(caplog, logging.INFO):
        await main.record_audit(
            action="provider.key.rotate",
            actor="admin",
            message="Admin 'admin' rotated a server provider key",
            details={"reason": f"rotated {secret} manually"},
            request=_fake_request(),
        )

    event = (await storage.list_audit_events(action="provider.key.rotate"))["events"][0]
    assert event["details"] == {"reason": "rotated [redacted] manually"}
    assert secret not in json.dumps(event)
    # Positive control: the capture does see this logger's audit line.
    assert "[AUDIT] Admin 'admin' rotated a server provider key" in caplog.text
    assert secret not in caplog.text


async def test_record_audit_identity_handling(
    audit_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Identity is stored verbatim (hex token, CSV chars); empty actor falls back to anonymous."""
    caplog.set_level(logging.INFO)
    token = (
        "0123456789abcdef0123456789abcdef"  # pragma: allowlist secret  # gitleaks:allow
    )
    with capture_main_logs(caplog, logging.INFO):
        await main.record_audit(
            action="auth.login_failed",
            actor=token,
            message=f"Failed login attempt for username '{token}'",
            target_type="user",
            target_id=token,
            outcome="failure",
            request=_fake_request(),
        )
    assert f"Failed login attempt for username '{token}'" in caplog.text

    await main.record_audit(
        action="auth.login_failed",
        actor="-x",
        message="Failed login attempt for username '-x'",
        target_id="-x",
        outcome="failure",
        request=_fake_request(),
    )
    await main.record_audit(
        action="auth.login", actor="", message="Login success", target_id=None
    )

    failed = (await storage.list_audit_events(action="auth.login_failed"))["events"]
    assert [(e["actor"], e["target_id"]) for e in failed] == [
        ("-x", "-x"),
        (token, token),
    ]
    anon = (await storage.list_audit_events(action="auth.login"))["events"][0]
    assert (anon["actor"], anon["target_id"]) == ("anonymous", None)


async def test_record_audit_keeps_a_real_account_that_looks_like_a_token(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token-shaped account name keeps its own attribution and throttle budget."""
    _reset_suppression(monkeypatch)
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(1))
    account = "svc-ci-pipeline-Prod2024-runner"
    # Users are stored normalized, so the rescue lookup matches case-insensitively.
    _add_existing_user(audit_db, account.lower())

    await _failed_logins(2, actor=account)
    assert monitoring._audit_suppressed_auth_events == 1
    # Another actor still has its own budget: no shared bucket.
    await _failed_logins(1, actor="mallory")

    stored = await storage.list_audit_events(action="auth.login_failed")
    assert [event["actor"] for event in stored["events"]] == ["mallory", account]
    by_actor = await storage.list_audit_events(
        action="auth.login_failed", actor=account
    )
    assert by_actor["total"] == 1


# --- volume guard for auth failures ---------------------------------------


def _throttle_settings(limit: int) -> SimpleNamespace:
    """Settings stub with only what the guard reads."""
    return SimpleNamespace(audit_auth_failure_max_per_minute=limit)


def _reset_suppression(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monitoring, "_audit_suppressed_auth_events", 0)
    monkeypatch.setattr(monitoring, "_audit_auth_suppression_windows", {})


async def _failed_logins(
    count: int, action: str = "auth.login_failed", actor: str = "mallory"
) -> None:
    for index in range(count):
        await main.record_audit(
            action=action,
            actor=actor,
            message=f"Failed login attempt #{index} for username '{actor}'",
            outcome="failure" if action == "auth.login_failed" else "denied",
        )


async def _distinct_name_logins(prefix: str, count: int) -> None:
    """One attempt per username, so no single name hits its own budget."""
    await asyncio.gather(
        *(
            main.record_audit(
                action="auth.login_failed",
                actor=f"{prefix}{index}",
                message=f"Failed login attempt for '{prefix}{index}'",
                outcome="failure",
            )
            for index in range(count)
        )
    )


def _add_existing_user(db_path: Path, username: str) -> None:
    """A users row for an account the login attempt targets."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO users (username) VALUES (?)", (username,))


async def test_auth_failure_guard_per_actor_and_disabled(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-actor cap counts failed+blocked together, updates health, ignores other actions, and 0 disables."""
    _reset_suppression(monkeypatch)
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(2))

    await _failed_logins(2, "auth.login_failed")
    await _failed_logins(2, "auth.login_blocked")
    assert (await storage.list_audit_events(action="auth.login_failed"))["total"] == 2
    assert (await storage.list_audit_events(action="auth.login_blocked"))["total"] == 0
    assert monitoring._audit_suppressed_auth_events == 2

    with patch.object(
        monitoring, "check_ai_provider", AsyncMock(return_value={"status": "ok"})
    ):
        health = await monitoring.build_health_response(
            _health_settings(), str(audit_db)
        )
    assert health["checks"]["audit"]["suppressed_auth_events"] == 2

    # Non-throttled actions are never capped.
    for index in range(4):
        await main.record_audit(
            action="user.job_delete", actor="mallory", message=f"delete {index}"
        )
        await main.record_audit(
            action="auth.login", actor="mallory", message=f"login {index}"
        )
    assert (await storage.list_audit_events(action="user.job_delete"))["total"] == 4
    assert (await storage.list_audit_events(action="auth.login"))["total"] == 4
    assert monitoring._audit_suppressed_auth_events == 2

    # Limit 0 disables the guard.
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(0))
    await _failed_logins(3, actor="bob")
    assert (await storage.list_audit_events(action="auth.login_failed", actor="bob"))[
        "total"
    ] == 3
    assert monitoring._audit_suppressed_auth_events == 2


async def test_parallel_failed_logins_cannot_exceed_the_budget(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Count-and-insert is one transaction, so 50 racers store only 5 rows."""
    _reset_suppression(monkeypatch)
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(5))

    await asyncio.gather(*(_failed_logins(1) for _ in range(50)))

    assert (await storage.list_audit_events(action="auth.login_failed"))["total"] == 5
    assert monitoring._audit_suppressed_auth_events == 45


@pytest.mark.parametrize(
    ("names_count", "expected_stored", "expected_suppressed"),
    [
        (30, 30, 0),
        (60, 5 * storage.AUDIT_GLOBAL_THROTTLE_MULTIPLIER, 10),
    ],
)
async def test_distributed_login_flood_respects_global_cap(
    audit_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    names_count: int,
    expected_stored: int,
    expected_suppressed: int,
) -> None:
    """Distinct usernames share the server-wide global cap."""
    _reset_suppression(monkeypatch)
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(5))

    await _distinct_name_logins("user", names_count)
    assert (await storage.list_audit_events(action="auth.login_failed"))[
        "total"
    ] == expected_stored
    assert monitoring._audit_suppressed_auth_events == expected_suppressed


def _counts_by_actor(events: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in events:
        counts[event["actor"]] = counts.get(event["actor"], 0) + 1
    return counts


def _rescue_flags(db_path: Path) -> dict[int, int]:
    """``id → throttle_rescue`` for every stored audit row."""
    with sqlite3.connect(db_path) as conn:
        return {
            row[0]: row[1]
            for row in conn.execute("SELECT id, throttle_rescue FROM audit_events")
        }


async def test_junk_username_flood_cannot_starve_the_target(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """60 junk attempts across 5 names cap at 5 each, leaving room for admin."""
    _reset_suppression(monkeypatch)
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(5))

    await asyncio.gather(
        *(
            main.record_audit(
                action="auth.login_failed",
                actor=f"junk{index % 5}",
                message=f"Failed login attempt for 'junk{index % 5}'",
                outcome="failure",
            )
            for index in range(60)
        )
    )
    await _failed_logins(3, actor="admin")

    per_actor = _counts_by_actor(
        (await storage.list_audit_events(action="auth.login_failed", limit=500))[
            "events"
        ]
    )
    assert per_actor["admin"] == 3
    assert all(count <= 5 for name, count in per_actor.items() if name != "admin")
    assert per_actor["junk0"] == 5


async def test_existing_account_rescue_when_budget_is_spent(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When global budget is spent: existing account gets 1 hashed rescue row; unknown stays suppressed."""
    _reset_suppression(monkeypatch)
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(5))
    _add_existing_user(audit_db, "admin")

    await _distinct_name_logins("junk", 60)
    await _failed_logins(3, actor="ghost")  # unknown -> fully suppressed
    await _failed_logins(5, actor="admin")  # existing -> 1 rescued row, 4 suppressed

    events = (await storage.list_audit_events(action="auth.login_failed", limit=500))[
        "events"
    ]
    counts = _counts_by_actor(events)
    assert counts["admin"] == 1 and "ghost" not in counts
    assert sum(n for name, n in counts.items() if name != "admin") == (
        5 * storage.AUDIT_GLOBAL_THROTTLE_MULTIPLIER
    )
    assert monitoring._audit_suppressed_auth_events == 17  # 10 junk + 3 ghost + 4 admin

    flags = _rescue_flags(audit_db)
    assert list(flags.values()).count(1) == 1
    admin_ev = next(e for e in events if e["actor"] == "admin")
    assert flags[admin_ev["id"]] == 1 and admin_ev["throttle_rescue"] == 1
    exported = next(row for row in await _export_all() if row["id"] == admin_ev["id"])
    assert json.loads(exported["hash_payload"])["throttle_rescue"] == 1
    assert await storage.verify_audit_chain() == {
        "checked": 51,
        "legacy": 0,
        "ok": True,
        "first_broken_id": None,
        "truncated": False,
        "truncated_before_id": None,
    }


async def test_rescue_cap_holds_when_the_attacker_creates_the_accounts(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open registration buys nothing: at most `limit` rescued rows per window."""
    _reset_suppression(monkeypatch)
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(5))
    for index in range(10):
        _add_existing_user(audit_db, f"farm{index}")

    await _distinct_name_logins("junk", 60)
    for index in range(10):
        await _failed_logins(1, actor=f"farm{index}")

    events = (await storage.list_audit_events(action="auth.login_failed", limit=500))[
        "events"
    ]
    counts = _counts_by_actor(events)
    assert len(events) == 5 * storage.AUDIT_GLOBAL_THROTTLE_MULTIPLIER + 5
    assert list(_rescue_flags(audit_db).values()).count(1) == 5
    assert [counts.get(f"farm{i}") for i in range(10)] == [1] * 5 + [None] * 5
    assert monitoring._audit_suppressed_auth_events == 15


async def test_suppression_logging_tracking_cap_and_window_roll(
    audit_db: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Suppressed failures log every attempt + 1 summary; tracker caps actors and rolls windows independently."""
    _reset_suppression(monkeypatch)
    monkeypatch.setattr(main, "get_settings", lambda: _throttle_settings(1))
    caplog.set_level(logging.INFO)
    with capture_main_logs(
        caplog, logging.INFO, logger=("rootcoz.main", monitoring.logger)
    ):
        await _failed_logins(4)

    assert (await storage.list_audit_events(action="auth.login_failed"))["total"] == 1
    assert monitoring.audit_health_check()["suppressed_auth_events"] == 3
    attempted = [
        r.getMessage()
        for r in caplog.records
        if "Failed login attempt #" in r.getMessage()
    ]
    assert attempted == [
        f"[AUDIT] Failed login attempt #{i} for username 'mallory'" for i in range(4)
    ]
    summaries = [r for r in caplog.records if "volume guard" in r.getMessage()]
    assert len(summaries) == 1 and summaries[0].levelno == logging.WARNING
    assert "beyond 1 per minute" in summaries[0].getMessage()
    assert "previous window dropped 0" in summaries[0].getMessage()

    # Window roll prunes entries older than 2 windows while keeping per-actor previous counts.
    _reset_suppression(monkeypatch)
    messages: list[str] = []
    monkeypatch.setattr(
        monitoring.logger, "warning", lambda msg, *a, **kw: messages.append(msg)
    )
    window = monitoring._AUDIT_AUTH_SUPPRESSION_WINDOW_SECONDS
    now = monitoring.time.monotonic()
    monitoring._audit_auth_suppression_windows.update(
        {"gone": (now - 2 * window - 1, 5), "last": (now - window - 1, 5)}
    )
    monitoring.record_audit_auth_suppression("fresh", limit=1)
    assert list(monitoring._audit_auth_suppression_windows) == ["last", "fresh"]

    for _ in range(3):
        monitoring.record_audit_auth_suppression("A", limit=1)
    monitoring._audit_auth_suppression_windows["B"] = (now - window - 1, 1)
    monitoring.record_audit_auth_suppression("B", limit=1)
    monitoring._audit_auth_suppression_windows["A"] = (now - window - 1, 3)
    monitoring.record_audit_auth_suppression("A", limit=1)
    assert "previous window dropped 3" in messages[-1]

    # Junk username flood cannot grow tracking dict past cap.
    _reset_suppression(monkeypatch)
    cap = monitoring._AUDIT_AUTH_SUPPRESSION_MAX_ACTORS
    for index in range(5 * cap):
        monitoring.record_audit_auth_suppression(f"junk{index}", limit=1)
    windows = monitoring._audit_auth_suppression_windows
    assert len(windows) == cap and "junk4999" in windows and "junk0" not in windows
    assert monitoring._audit_suppressed_auth_events == 5 * cap


async def test_audit_write_lock_retry_and_forwarding(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retries SQLite lock contention, surfaces real errors immediately, and forwards request_ip."""
    real_connect = storage._connect_db
    monkeypatch.setattr(storage, "_LOCK_RETRY_BACKOFF_SECONDS", 0)

    calls = {"count": 0}

    @contextlib.asynccontextmanager
    async def flaky_connect(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls["count"] += 1
        if calls["count"] < 3:
            raise sqlite3.OperationalError("database is locked")
        async with real_connect(*args, **kwargs) as db:
            yield db

    monkeypatch.setattr(storage, "_connect_db", flaky_connect)
    row = await storage.insert_audit_event(
        action="auth.login", actor="alice", request_ip="203.0.113.7"
    )
    assert row is not None and calls["count"] == 3
    assert row["request_ip"] == "203.0.113.7"
    assert (await storage.list_audit_events(action="auth.login"))["events"][0][
        "request_ip"
    ] == "203.0.113.7"

    err_calls = {"count": 0}

    @contextlib.asynccontextmanager
    async def broken_connect(*args, **kwargs):  # type: ignore[no-untyped-def]
        err_calls["count"] += 1
        raise sqlite3.OperationalError("no such table: audit_events")
        yield  # pragma: no cover

    monkeypatch.setattr(storage, "_connect_db", broken_connect)
    with pytest.raises(sqlite3.OperationalError):
        await storage.insert_audit_event(action="auth.login", actor="alice")
    assert err_calls["count"] == 1


# --- one row per admin action, with the details an investigation needs (#379) --


def test_admin_user_management_actions_are_audited(app_client) -> None:
    """Create, delete, reject, and key-rotate each record their investigative details."""
    admin_login(app_client)

    assert (
        app_client.post(
            "/api/admin/users/create",
            json={"username": "new-hire", "role": "operator"},
        ).status_code
        == 200
    )
    assert (
        app_client.post(
            "/api/admin/users/create",
            json={
                "username": "leaver",
                "role": "reviewer",
                "can_view_reports": True,
                "can_use_server_providers": True,
            },
        ).status_code
        == 200
    )
    assert app_client.delete("/api/admin/users/leaver").status_code == 200

    asyncio.run(storage.create_user("hopeful", status="pending", role="operator"))
    assert app_client.post("/api/admin/users/hopeful/reject").status_code == 200

    asyncio.run(storage.create_user("rotated", role="reviewer"))
    assert app_client.post("/api/admin/users/rotated/rotate-key").status_code == 200

    assert _events(action="admin.user_create")[-1]["details"] == {
        "role": "operator",
        "can_view_reports": False,
        "can_use_server_providers": False,
        "approval": "active",
    }
    assert _events(action="admin.user_delete")[0]["details"] == {
        "role": "reviewer",
        "can_view_reports": True,
        "can_use_server_providers": True,
        "status": "active",
    }
    assert _events(action="admin.user_reject")[0]["details"] == {
        "requested_role": "operator"
    }
    assert _events(action="admin.user_key_rotate")[0]["details"] == {
        "sessions_invalidated": True
    }


def test_provider_models_set_and_remove_are_audited(app_client) -> None:
    admin_login(app_client)
    asyncio.run(
        storage.set_server_ai_credential("google", "google-key-0123456789", "admin")
    )
    with patch.object(
        ai_client,
        "_get_model_catalog",
        AsyncMock(
            return_value=[
                {"provider": "google", "id": "gemini-2.5-pro"},
                {"provider": "google", "id": "gemini-2.5-flash"},
            ]
        ),
    ):
        assert (
            app_client.put(
                "/api/admin/server-providers/google/models",
                json={
                    "models": [
                        {"id": "gemini-2.5-pro", "included": True, "free": False},
                        {"id": "gemini-2.5-flash", "included": False, "free": False},
                    ]
                },
            ).status_code
            == 200
        )
    assert app_client.delete("/api/admin/server-providers/google").status_code == 200

    assert _events(action="provider.models_set")[0]["details"] == {
        "provider": "google",
        "included": 1,
        "free": 0,
        "total": 2,
    }
    remove_ev = _events(action="provider.remove")[0]
    assert remove_ev["details"] == {
        "provider": "google",
        "had_stored_key": True,
        "models": 1,
    }
    assert "google-key-0123456789" not in json.dumps(remove_ev)


def test_echo_safe_text_sanitizes_forged_markup_and_secrets() -> None:
    """Strips brackets/CRLF and scrubs secrets while leaving legitimate names untouched (#566)."""
    forged_actor = main._echo_safe_text("evil][user=admin]")
    assert (
        "[" not in forged_actor and "]" not in forged_actor and "admin" in forged_actor
    )

    forged_test = main._echo_safe_text(
        "no_such_test\r\n[AUDIT] forged ghp_abcdefghijklmnopqrstuvwxyz0123"
    )
    assert "\r" not in forged_test and "\n" not in forged_test
    assert "[AUDIT]" not in forged_test and "ghp_" not in forged_test
    assert "no_such_test" in forged_test

    assert main._echo_safe_text("e2e-566-reviewer") == "e2e-566-reviewer"


def test_review_refusal_names_the_test_without_the_forged_markup(app_client) -> None:
    """End to end: the 400 detail carries the name, minus the forged tag."""
    _seed_review_job()
    headers = _review_headers("reviewer")
    response = app_client.put(
        f"/results/{_REVIEW_JOB}/reviewed",
        json={
            "test_name": "missing\r\n[AUDIT] forged ghp_abcdefghijklmnop",
            "reviewed": True,
        },
        headers=headers,
    )
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "missing" in detail and "[AUDIT]" not in detail
    assert "\n" not in detail and "ghp_" not in detail


async def test_throttle_families_are_separate(audit_db: Path) -> None:
    """Throttle families are disjoint, cover _AUDIT_THROTTLED_ACTIONS, and isolate budgets."""
    from datetime import UTC

    seen: set[str] = set()
    for name, actions in main._AUDIT_THROTTLE_GROUPS.items():
        assert not (seen & actions), f"{name} overlaps another family"
        seen |= actions
    assert seen == set(main._AUDIT_THROTTLED_ACTIONS)

    family = main.audit_throttle_actions("auth.login_failed")
    assert family is not None and "auth.login_failed" in family
    assert "auth.sso_login_start" not in family
    assert "auth.sso_device_started" not in family
    assert main.audit_throttle_actions("auth.login") is None

    throttle = storage.AuditThrottle(
        limit=1,
        actions=family,
        since=storage.audit_timestamp(datetime.now(UTC) - timedelta(seconds=60)),
    )
    for _ in range(5):
        await storage.insert_audit_event(
            action="auth.sso_login_start", actor="anonymous"
        )
    event = await storage.insert_audit_event(
        action="auth.login_failed", actor="alice", throttle=throttle
    )
    assert event is not None
