"""Explicit chat Start selects a user-owned credential source, not job defaults."""

import asyncio
import contextlib
import errno
import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError
from typer.testing import CliRunner

from rootcoz import ai_catalog, ai_client, main, storage
from rootcoz.cli.config import ServerConfig
from rootcoz.cli.main import app
from rootcoz.config import Settings
from rootcoz.models import ChatInitRequest, ChatMessageRequest
from tests.conftest import capture_main_logs, principal_state, record_chat_pushes


async def _settle(job_id: str = "job") -> None:
    """Wait for the spawned preparation, if one is still registered."""
    entry = main._chat_prep_tasks.get(f"{job_id}:alice")
    if entry is None:
        return
    try:
        await entry.task
    except asyncio.CancelledError:
        pass


def _error_rows(messages):
    return [m for m in messages if m.get("status") == "failed"]


def _start_request(admin: bool):
    return SimpleNamespace(
        state=principal_state(
            username="alice", is_admin=admin, role="admin" if admin else "reviewer"
        )
    )


async def _init_db(
    monkeypatch, tmp_path: Path, name: str = "chat.db", *, admin: bool = True
) -> None:
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / name)
    await storage.init_db()
    if admin:
        await storage.create_admin_user("alice")
    else:
        await storage.create_user("alice", role="reviewer")


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_start_requires_pair_and_send_requires_start(
    admin, monkeypatch, tmp_path
):
    await _init_db(monkeypatch, tmp_path, admin=admin)
    if not admin:
        await storage.save_result(
            "job",
            "",
            "completed",
            {
                "status": "completed",
                "result": {},
                "request_params": {"ai_provider": "openai", "ai_model": "old"},
            },
        )
    request = _start_request(admin=admin)
    with pytest.raises(ValidationError):
        ChatInitRequest.model_validate({})
    with pytest.raises(HTTPException) as exc:
        if admin:
            await main.send_admin_chat_message(
                ChatMessageRequest(message="hi"), request, BackgroundTasks()
            )
        else:
            await main.send_chat_message(
                "job", ChatMessageRequest(message="hi"), request, BackgroundTasks()
            )
    assert exc.value.status_code == 409
    assert (
        await storage.count_chat_messages(
            main.ADMIN_CHAT_JOB_ID if admin else "job", username="alice"
        )
        == 0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_start_and_send_use_selected_source_not_job_or_settings(
    admin, monkeypatch, tmp_path
):
    from rootcoz.engine import chat
    from rootcoz.sources import chat_workspace

    await _init_db(monkeypatch, tmp_path, admin=admin)
    await storage.update_user_ai_credential("alice", "openai", "user-key")
    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    if not admin:
        await storage.save_result(
            job_id,
            "",
            "completed",
            {
                "status": "completed",
                "ai_provider": "other",
                "ai_model": "old",
                "request_params": {},
            },
        )
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: Settings(ai_provider="other", ai_model="old", ai_call_timeout=30),
    )
    monkeypatch.setattr(chat, "ensure_chat_workspace", lambda *a, **k: tmp_path)
    monkeypatch.setattr(chat, "clone_chat_repos", AsyncMock(return_value=False))
    monkeypatch.setattr(
        chat_workspace, "setup_ci_build_workspace", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        main,
        "_resolve_chat_credentials",
        AsyncMock(return_value=("", "", None, "", "")),
    )
    monkeypatch.setattr(main, "_create_ai_auth_header", AsyncMock(return_value=""))

    async def validate(p, m, *, username=None):
        return ai_catalog.ResolvedAiSelection(p, m, "user")

    monkeypatch.setattr(main, "_validate_catalog_selection", validate)

    async def create(**kwargs):
        assert (kwargs["ai_provider"], kwargs["ai_model"]) == ("openai", "chosen")
        assert kwargs["pinned_credential_source"] == "user"
        await storage.save_ai_session_source("sid", "alice", "openai", "user")
        return "sid"

    monkeypatch.setattr(
        chat, "init_admin_chat_session" if admin else "init_chat_session", create
    )
    request = _start_request(admin=admin)
    body = ChatInitRequest(ai_provider="openai", ai_model="chosen")
    result = await (
        main.init_admin_chat(request, body)
        if admin
        else main.init_chat(job_id, request, body)
    )
    if admin:
        assert result["session_id"] == "sid"
    else:
        assert result["ready"] is False
        await _settle()
        assert await storage.get_latest_chat_session(job_id, "alice") is not None

    tasks = BackgroundTasks()
    sent = await (
        main.send_admin_chat_message(ChatMessageRequest(message="hi"), request, tasks)
        if admin
        else main.send_chat_message(
            job_id, ChatMessageRequest(message="hi"), request, tasks
        )
    )
    assert sent["assistant_message_id"]
    assert tasks.tasks[0].kwargs.get("credential_source") == "user"

    override = ChatMessageRequest(
        message="hi", ai_provider="openai", ai_model="different"
    )
    with pytest.raises(HTTPException) as exc:
        if admin:
            await main.send_admin_chat_message(override, request, BackgroundTasks())
        else:
            await main.send_chat_message(job_id, override, request, BackgroundTasks())
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_send_after_user_key_removed_requires_new_start(
    monkeypatch, tmp_path, admin
):
    from rootcoz.storage import _connect_db, encrypt_value

    await _init_db(monkeypatch, tmp_path, "send-switch.db", admin=admin)
    if not admin:
        # Grant server access so the fallback path would be permitted if pinning failed.
        await storage.set_user_can_use_server_providers("alice", True)
    await storage.update_user_ai_credential("alice", "openai", "old-key")
    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    if not admin:
        await storage.save_result(
            job_id, "", "completed", {"status": "completed", "result": {}}
        )
    await storage.save_ai_session_source("sid", "alice", "openai", "user")
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username="alice",
        ai_provider="openai",
        ai_model="m",
        session_id="sid",
    )
    monkeypatch.setattr(
        ai_client,
        "_get_model_catalog",
        AsyncMock(return_value=[{"provider": "openai", "id": "m"}]),
    )
    monkeypatch.setattr(
        ai_client, "supported_key_providers", AsyncMock(return_value=["openai"])
    )
    # Simulate a lost key without clearing the session marker through rotation.
    async with _connect_db() as db:
        await db.execute(
            "UPDATE users SET ai_credentials_enc = ? WHERE username = ?",
            (encrypt_value("{}"), "alice"),
        )
        await db.commit()
    request = _start_request(admin=admin)
    with pytest.raises(HTTPException) as exc:
        if admin:
            await main.send_admin_chat_message(
                ChatMessageRequest(message="hi"), request, BackgroundTasks()
            )
        else:
            await main.send_chat_message(
                job_id, ChatMessageRequest(message="hi"), request, BackgroundTasks()
            )
    assert exc.value.status_code == 409
    assert "Start" in str(exc.value.detail)
    assert await storage.count_chat_messages(job_id, username="alice") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["server_grant", "user_key"])
async def test_revoked_grant_or_key_cannot_resume_or_fall_back(
    monkeypatch, tmp_path, mode
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "chat.db")
    await storage.init_db()
    if mode == "server_grant":
        await storage.create_user(
            "alice", role="reviewer", can_use_server_providers=True
        )
        await storage.save_ai_session_source("sid", "alice", "openai", "server")
    else:
        await storage.create_admin_user("alice")
        await storage.update_user_ai_credential("alice", "openai", "old-key")
        await storage.save_ai_session_source("sid", "alice", "openai", "user")
    await storage.add_chat_message(
        "job",
        "assistant",
        "",
        username="alice",
        ai_provider="openai",
        ai_model="m",
        session_id="sid",
    )
    if mode == "server_grant":
        token = ai_client.ai_username.set("alice")
        try:
            assert (await main._current_chat_choice("job", "alice"))[1] == "server"
            await storage.set_user_can_use_server_providers("alice", False)
            with pytest.raises(ValueError, match="grant"):
                await ai_client.require_server_provider_grant()
        finally:
            ai_client.ai_username.reset(token)
    else:
        await storage.update_user_ai_credential("alice", "openai", "new-key")
        with pytest.raises(HTTPException) as exc:
            await main._current_chat_choice("job", "alice")
        assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_chat_selection_enforces_server_grant(monkeypatch, tmp_path, granted):
    await _init_db(monkeypatch, tmp_path, "choice.db")
    await storage.save_result(
        "job", "", "completed", {"status": "completed", "request_params": {}}
    )
    monkeypatch.setattr(
        ai_client,
        "_get_model_catalog",
        AsyncMock(return_value=[{"provider": "openai", "id": "m"}]),
    )
    body = ChatInitRequest(ai_provider="openai", ai_model="m")
    if granted:
        selection = await main._validate_chat_selection(body, "alice")
        assert selection == ai_catalog.ResolvedAiSelection("openai", "m", "server")
    else:
        await storage.create_user(
            "bob", role="reviewer", can_use_server_providers=False
        )
        request = SimpleNamespace(
            state=principal_state(username="bob", is_admin=False, role="reviewer")
        )
        with pytest.raises(HTTPException) as exc:
            await main.init_chat("job", request, body)
        assert exc.value.status_code == 422
        assert await storage.count_chat_messages("job", username="bob") == 0


@pytest.mark.asyncio
async def test_new_session_replaces_stale_welcome_but_keeps_replies(
    monkeypatch, tmp_path
):
    """A dead session's welcome is chrome and must not stack up in history."""
    from rootcoz.engine import chat
    from rootcoz.sources import chat_workspace

    await _init_db(monkeypatch, tmp_path)
    await storage.update_user_ai_credential("alice", "openai", "user-key")
    await storage.save_result("job", "", "completed", {"result": {}})
    monkeypatch.setattr(main, "get_settings", lambda: Settings(ai_call_timeout=30))
    monkeypatch.setattr(chat, "ensure_chat_workspace", lambda *a, **k: tmp_path)
    monkeypatch.setattr(chat, "clone_chat_repos", AsyncMock(return_value=False))
    monkeypatch.setattr(
        chat_workspace, "setup_ci_build_workspace", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        main,
        "_resolve_chat_credentials",
        AsyncMock(return_value=("", "", None, "", "")),
    )
    monkeypatch.setattr(main, "_create_ai_auth_header", AsyncMock(return_value=""))

    async def validate(p, m, *, username=None):
        return ai_catalog.ResolvedAiSelection(p, m, "user")

    monkeypatch.setattr(main, "_validate_catalog_selection", validate)
    sessions = iter(["sid-1", "sid-2"])

    async def create(**kwargs):
        sid = next(sessions)
        await storage.save_ai_session_source(sid, "alice", "openai", "user")
        return sid

    monkeypatch.setattr(chat, "init_chat_session", create)
    request = _start_request(admin=True)
    body = ChatInitRequest(ai_provider="openai", ai_model="chosen")
    await main.init_chat("job", request, body)
    await _settle()

    await storage.add_chat_message_pair(
        "job", "hello", username="alice", ai_provider="openai", ai_model="chosen"
    )
    await storage.update_user_ai_credential("alice", "openai", None)
    await main.init_chat("job", request, body)
    await _settle()

    messages = await storage.get_chat_messages("job", username="alice")
    assert sum(1 for m in messages if (m["content"] or "").startswith("👋")) == 1
    assert any((m["content"] or "") == "hello" for m in messages)


# -- Refusal & transient status mapping (#423, #511) -------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("admin", "credential_source", "stored_server_key"),
    [
        (False, "server", True),
        (False, "server", False),
        (False, "user", False),
        (True, "server", True),
    ],
)
async def test_chat_init_maps_sidecar_refusal(
    monkeypatch,
    refusing_sidecar,
    install_start_rig,
    refusal_secret_key,
    admin,
    credential_source,
    stored_server_key,
):
    client = refusing_sidecar(
        400, json_body={"error": ai_client._SIDECAR_LIMITS_REFUSAL}
    )
    job_id = (
        main.ADMIN_CHAT_JOB_ID
        if admin
        else f"refusal-{credential_source}-{stored_server_key}"
    )
    await install_start_rig(
        credential_source=credential_source,
        client=client,
        job_id=job_id,
        admin=admin,
    )
    if not stored_server_key and credential_source == "server":
        monkeypatch.setattr(
            ai_client,
            "server_provider_key_with_generation",
            AsyncMock(return_value=(None, None)),
        )
    body = ChatInitRequest(ai_provider="openai", ai_model="undeclared")
    expected = (
        f"{ai_client.SESSION_REFUSAL_MARKER}: {ai_client._SIDECAR_LIMITS_REFUSAL}"
    )
    if admin:
        with pytest.raises(HTTPException) as exc:
            await main.init_admin_chat(_start_request(admin=True), body)
        assert exc.value.status_code == 422
        assert exc.value.detail == expected
        assert "session_id" not in repr(exc.value)
    else:
        response = await main.init_chat(job_id, _start_request(admin=False), body)
        assert response["ready"] is False
        await _settle(job_id)
        rows = _error_rows(await storage.get_chat_messages(job_id, username="alice"))
        assert [r["content"] for r in rows] == [expected]
        assert "models.json" in rows[0]["content"]
        assert refusal_secret_key not in rows[0]["content"]


@pytest.mark.asyncio
async def test_refusal_exception_carries_no_body_and_no_context(
    caplog, refusing_sidecar, install_start_rig, refusal_secret_key
):
    caplog.set_level(logging.DEBUG)
    client = refusing_sidecar(
        400, raw_text=f"upstream said no for {refusal_secret_key}"
    )
    await install_start_rig(
        credential_source="server", client=client, job_id="refusal-body", admin=False
    )
    with capture_main_logs(caplog, logging.DEBUG, logger=ai_client.logger):
        with pytest.raises(ai_client.SessionCreationRefused) as exc:
            await ai_client.create_session_safely(
                client,
                provider="openai",
                model="undeclared",
                system_prompt="hi",
                tools=[],
                server_api_key=refusal_secret_key,
            )
        ai_client.logger.debug("capture control reached caplog")
    sentence = str(exc.value)
    assert sentence.startswith(f"{ai_client.SESSION_REFUSAL_MARKER}: ")
    assert "could not be created for openai/undeclared" in sentence
    assert "upstream said no" not in sentence
    assert exc.value.__context__ is None
    assert "capture control reached caplog" in caplog.text
    assert refusal_secret_key not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("admin", "status"), [(False, 408), (False, 425), (False, 429), (True, 429)]
)
async def test_chat_init_maps_transient_creation_status_to_retry(
    refusing_sidecar, install_start_rig, admin, status
):
    client = refusing_sidecar(status, raw_text="slow down")
    job_id = main.ADMIN_CHAT_JOB_ID if admin else f"transient-{status}"
    await install_start_rig(
        credential_source="server", client=client, job_id=job_id, admin=admin
    )
    body = ChatInitRequest(ai_provider="openai", ai_model="undeclared")
    if admin:
        with pytest.raises(HTTPException) as exc:
            await main.init_admin_chat(_start_request(admin=True), body)
        assert exc.value.status_code == 503
        assert exc.value.detail == main._TRANSIENT_CHAT_START_DETAIL
    else:
        response = await main.init_chat(job_id, _start_request(admin=False), body)
        assert response["ready"] is False
        await _settle(job_id)
        rows = _error_rows(await storage.get_chat_messages(job_id, username="alice"))
        assert [r["content"] for r in rows] == [main._TRANSIENT_CHAT_START_DETAIL]
        assert ai_client.SESSION_REFUSAL_MARKER not in rows[0]["content"]


# -- SQLite lock-retry & storage-fault injection (#526, #534, #540) ----------


_WRITE_KEYWORDS = ("insert", "update", "delete", "replace")


def _is_lock_statement(sql: str) -> bool:
    words = sql.lstrip().split(None, 2)
    keyword = words[0].lower() if words else ""
    return keyword in _WRITE_KEYWORDS or (
        keyword == "begin" and len(words) > 1 and words[1].lower() == "immediate"
    )


class _HeldLock:
    """Fail the first attempt of every write statement once, letting retries pass."""

    def __init__(self, message: str = "database is locked") -> None:
        self.exc = sqlite3.OperationalError(message)
        self.awaiting_retry: set[str] = set()
        self.contended = 0

    def wrap(self, db):
        return _FaultedWrite(db, self)

    def should_fail(self, sql: str) -> str:
        if not _is_lock_statement(sql):
            return "pass"
        if sql in self.awaiting_retry:
            self.awaiting_retry.discard(sql)
            return "retry"
        self.awaiting_retry.add(sql)
        self.contended += 1
        return "fail"


class _FragmentFault:
    """Fail statements matching a SQL fragment up to ``times`` (``None`` = always)."""

    def __init__(self, sql: str, exc: BaseException, times: int | None = 1) -> None:
        self.sql = sql.lower()
        self.exc = exc
        self.times = times
        self.attempts = 0

    def wrap(self, db):
        return _FaultedWrite(db, self)

    def should_fail(self, sql: str) -> str:
        if self.sql not in sql.lower():
            return "pass"
        if self.times is not None and self.attempts >= self.times:
            return "pass"
        self.attempts += 1
        return "fail"


class _FaultedWrite:
    def __init__(self, db, holder) -> None:
        self._db = db
        self._holder = holder
        self._retried = False

    def __getattr__(self, name):
        return getattr(self._db, name)

    async def execute(self, sql, *args, **kwargs):
        self._gate(sql)
        return await self._db.execute(sql, *args, **kwargs)

    async def executemany(self, sql, *args, **kwargs):
        self._gate(sql)
        return await self._db.executemany(sql, *args, **kwargs)

    def _gate(self, sql: str) -> None:
        if self._retried:
            return
        verdict = self._holder.should_fail(sql)
        if verdict == "fail":
            raise self._holder.exc
        if verdict == "retry":
            self._retried = True


@contextlib.contextmanager
def _wrapped_connections(monkeypatch, holder):
    real_connect = storage._connect_db

    @contextlib.asynccontextmanager
    async def wrapped(*args, **kwargs):  # type: ignore[no-untyped-def]
        async with real_connect(*args, **kwargs) as db:
            yield holder.wrap(db)

    monkeypatch.setattr(storage, "_connect_db", wrapped)
    monkeypatch.setattr(storage, "_LOCK_RETRY_BACKOFF_SECONDS", 0)
    yield holder


def _recording_sidecar(created: list[dict]) -> SimpleNamespace:
    class _Http:
        async def post(self, url, json=None):  # type: ignore[no-untyped-def]
            created.append(dict(json or {}))
            return httpx.Response(
                200,
                json={"session_id": f"sess-{len(created)}"},
                request=httpx.Request("POST", f"http://sidecar.test{url}"),
            )

    async def create_session(**kwargs):
        created.append(kwargs)
        return f"sess-{len(created)}"

    return SimpleNamespace(
        _client=_Http(), create_session=create_session, delete_session=AsyncMock()
    )


def _capture_header() -> tuple[list[str], object]:
    headers: list[str] = []
    real_header = main._create_ai_auth_header

    async def capture(username: str, is_admin: bool = False, **kwargs: object) -> str:
        value = await real_header(username, is_admin, **kwargs)
        headers.append(value)
        return value

    return headers, capture


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["database is locked", "database is busy"])
async def test_the_whole_preparation_survives_a_lock_on_every_write(
    monkeypatch, install_start_rig, message
):
    """Every write on chat preparation (session, source, marker, welcome prune/insert) retries once."""
    created: list[dict] = []
    headers, capture_header = _capture_header()
    await install_start_rig(
        credential_source="server",
        client=_recording_sidecar(created),
        job_id="job",
        admin=False,
        header=capture_header,
    )
    # Seed a stale welcome so delete_chat_welcome_messages is exercised under contention too.
    await storage.add_chat_message(
        "job", "assistant", "stale welcome", username="alice"
    )

    held = _HeldLock(message)
    with _wrapped_connections(monkeypatch, held):
        started = await main.init_chat(
            "job",
            _start_request(admin=False),
            ChatInitRequest(ai_provider="openai", ai_model="undeclared"),
        )
        assert started["ready"] is False
        await _settle("job")

    active = await storage.get_latest_chat_session("job", "alice")
    assert active is not None and active["session_id"] == "sess-1"
    assert headers and headers[0].startswith("Bearer ")
    assert await storage.get_ai_session_source("sess-1", "alice", "openai") == "server"
    contents = [m["content"] for m in await storage.get_chat_messages("job")]
    assert "stale welcome" not in contents
    assert any(c.startswith("👋 Welcome!") for c in contents)
    assert not _error_rows(await storage.get_chat_messages("job", username="alice"))
    assert held.contended >= 5


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_storage_fault_minting_internal_tools_refuses_start(
    monkeypatch, caplog, install_start_rig, admin
):
    """#534/#540: a non-transient storage fault refuses Start without retrying; retry succeeds."""
    created: list[dict] = []
    headers, capture = _capture_header()
    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    await install_start_rig(
        credential_source="server",
        client=_recording_sidecar(created),
        job_id=job_id,
        admin=admin,
        header=capture,
    )
    fault = _FragmentFault(
        "insert into sessions",
        sqlite3.OperationalError("no such table: sessions"),
        times=1,
    )
    request = _start_request(admin=admin)
    body = ChatInitRequest(ai_provider="openai", ai_model="undeclared")

    with _wrapped_connections(monkeypatch, fault):
        with capture_main_logs(caplog), record_chat_pushes(monkeypatch) as pushes:
            caplog.clear()
            if admin:
                with pytest.raises(HTTPException) as refused:
                    await main.init_admin_chat(request, body)
                assert refused.value.status_code == 500
                assert refused.value.detail == main._CHAT_PREP_FAILED_DETAIL
                assert (
                    "Admin chat init: internal tools token failed for alice: "
                    "OperationalError: no such table: sessions" in caplog.text
                )
            else:
                started = await main.init_chat(job_id, request, body)
                assert started["ready"] is False and started["preparing"]
                await _settle(job_id)
                rows = _error_rows(
                    await storage.get_chat_messages(job_id, username="alice")
                )
                assert [r["content"] for r in rows] == [main._CHAT_PREP_FAILED_DETAIL]
                assert any(gone for gone, _ in pushes)
                assert (
                    "Chat preparation failed for job job, user alice: "
                    "OperationalError: no such table: sessions" in caplog.text
                )
                history = await main.get_chat_history(
                    job_id, request, limit=200, offset=0
                )
                assert history["preparing"] is None
                with pytest.raises(HTTPException) as no_session:
                    await asyncio.wait_for(
                        main.send_chat_message(
                            job_id,
                            ChatMessageRequest(message="hi"),
                            request,
                            BackgroundTasks(),
                        ),
                        1,
                    )
                assert no_session.value.status_code == 409

        assert fault.attempts == 1
        assert created == []
        assert await storage.get_latest_chat_session(job_id, "alice") is None
        assert main._chat_lock_refs.get(f"{job_id}:alice") is None
        if not admin:
            assert main._chat_prep_tasks.get("job:alice") is None
            assert main._chat_prep_phases.get("job:alice") is None
            assert main._chat_job_tasks.get("job") is None

        # Retry once the fault clears: internal tools come back.
        fault.times = 0
        headers.clear()
        if admin:
            # Demoted admin still answers 403 without reaching the mint.
            with monkeypatch.context() as mp:
                mp.setattr(
                    main, "_ai_admin_role_current", AsyncMock(return_value=False)
                )
                fault.attempts = 0
                fault.times = None
                with pytest.raises(HTTPException) as demoted:
                    await main.init_admin_chat(request, body)
                assert demoted.value.status_code == 403
                assert fault.attempts == 0
            headers.clear()
            fault.times = 0
            answer = await main.init_admin_chat(request, body)
            assert answer == {"ready": True, "session_id": "sess-1"}
            tool_names = {t["name"] for t in created[0]["custom_tools"]}
            assert {"db_schema", "db_query", "save_report"} <= tool_names
            assert len(headers) == 1 and headers[0].startswith("Bearer ")
        else:
            retried = await main.init_chat(job_id, request, body)
            assert retried["ready"] is False
            await _settle(job_id)
            active = await storage.get_latest_chat_session(job_id, "alice")
            assert active is not None and active["session_id"] == "sess-1"
            assert "get_job_result" in [t["name"] for t in created[0]["custom_tools"]]
            assert len(headers) == 1 and headers[0].startswith("Bearer ")
            assert not _error_rows(
                await storage.get_chat_messages(job_id, username="alice")
            )
            # Re-Start with an existing session must not hit the mint or fail.
            headers.clear()
            fault.attempts = 0
            fault.times = None
            restarted = await main.init_chat(job_id, request, body)
            assert restarted["ready"] is False
            await _settle(job_id)
            assert fault.attempts == 0
            assert headers == []
            assert (await storage.get_latest_chat_session(job_id, "alice"))[
                "session_id"
            ] == "sess-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("message", ["database is locked", "database is busy"])
async def test_exhausted_lock_still_starts_chat_without_internal_tools(
    monkeypatch, caplog, install_start_rig, admin, message
):
    """A lock that outlasts the retry budget degrades instead of failing Start."""
    created: list[dict] = []
    headers, capture_header = _capture_header()
    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    await install_start_rig(
        credential_source="server",
        client=_recording_sidecar(created),
        job_id=job_id,
        admin=admin,
        header=capture_header,
    )
    lock = _FragmentFault(
        "insert into sessions", sqlite3.OperationalError(message), times=None
    )
    body = ChatInitRequest(ai_provider="openai", ai_model="undeclared")
    with _wrapped_connections(monkeypatch, lock), capture_main_logs(caplog):
        caplog.clear()
        if admin:
            answer = await main.init_admin_chat(_start_request(admin=True), body)
            assert answer["ready"] is True and answer["session_id"]
            assert "Admin chat init: no auth token for alice" in caplog.text
            tool_names = {t["name"] for t in created[0].get("custom_tools") or []}
            assert not ({"db_schema", "db_query", "save_report"} & tool_names)
        else:
            started = await main.init_chat(job_id, _start_request(admin=False), body)
            assert started["ready"] is False
            await _settle(job_id)
            assert "internal tools token unavailable for alice" in caplog.text
            assert not _error_rows(
                await storage.get_chat_messages(job_id, username="alice")
            )
            assert await storage.get_latest_chat_session(job_id, "alice") is not None
            assert "custom_tools" not in created[0]

    assert headers == [""]
    assert lock.attempts == storage._LOCK_RETRY_ATTEMPTS


@pytest.mark.asyncio
async def test_the_internal_tools_token_is_optional_except_for_storage_faults(
    monkeypatch, tmp_path, caplog
):
    """Default keeps degrading; only non-transient faults with refuse_storage_fault=True raise."""
    await _init_db(monkeypatch, tmp_path)
    with capture_main_logs(caplog):
        caplog.clear()
        assert await main._create_ai_auth_header("", refuse_storage_fault=True) == ""
        assert caplog.records == []

    def fail(exc: BaseException) -> None:
        async def create_session(*args, **kwargs):
            raise exc

        monkeypatch.setattr(storage, "create_session", create_session)

    for exc in (
        sqlite3.OperationalError("database is locked"),
        sqlite3.OperationalError("database is busy"),
    ):
        for flag in (False, True):
            fail(exc)
            with capture_main_logs(caplog):
                caplog.clear()
                assert (
                    await main._create_ai_auth_header(
                        "alice", refuse_storage_fault=flag
                    )
                    == ""
                )
                assert len(caplog.records) == 1

    fault = sqlite3.OperationalError("no such table: sessions")
    for flag, raises in ((False, False), (True, True)):
        fail(fault)
        with capture_main_logs(caplog):
            caplog.clear()
            if raises:
                with pytest.raises(sqlite3.OperationalError):
                    await main._create_ai_auth_header(
                        "alice", refuse_storage_fault=True
                    )
            else:
                assert await main._create_ai_auth_header("alice") == ""
            msg = caplog.records[-1].getMessage()
            assert "Failed to create AI session" in msg
            assert "for history access" not in msg

    for non_lock in (
        OSError(errno.EBUSY, "Device or resource busy"),
        sqlite3.IntegrityError("injected fault"),
    ):
        fail(non_lock)
        with capture_main_logs(caplog), pytest.raises(type(non_lock)):
            await main._create_ai_auth_header("alice", refuse_storage_fault=True)

    monkeypatch.setattr(main, "_ai_admin_role_current", AsyncMock(return_value=False))
    fail(fault)
    assert (
        await main._create_ai_auth_header(
            "alice", is_admin=True, refuse_storage_fault=True
        )
        == ""
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_a_chat_turn_is_unaffected_by_a_failed_internal_tools_mint(
    monkeypatch, tmp_path, install_turn_rig, admin
):
    from rootcoz.engine import chat

    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    await _init_db(monkeypatch, tmp_path, f"{job_id}-turn.db")
    if not admin:
        await storage.save_result(
            job_id, "", "completed", {"status": "completed", "result": {}}
        )
    await storage.save_ai_session_source("sid", "alice", "openai", "server")
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username="alice",
        ai_provider="openai",
        ai_model="m",
        session_id="sid",
    )
    headers, capture_header = _capture_header()
    await install_turn_rig(
        admin=admin, header=capture_header, credential_source="server"
    )
    user_id, assistant_id = await storage.add_chat_message_pair(
        job_id, "hello", username="alice", ai_provider="openai", ai_model="m"
    )
    monkeypatch.setattr(
        chat,
        "admin_chat_with_ai" if admin else "chat_with_ai",
        AsyncMock(return_value=(True, "the answer", "sid")),
    )
    fault = _FragmentFault(
        "insert into sessions",
        sqlite3.OperationalError("no such table: sessions"),
        times=None,
    )
    with _wrapped_connections(monkeypatch, fault):
        process = (
            main._process_admin_chat_message if admin else main._process_chat_message
        )
        await process(
            **({} if admin else {"job_id": job_id}),
            user_msg_id=user_id,
            assistant_msg_id=assistant_id,
            message="hello",
            ai_provider_override="openai",
            ai_model_override="m",
            username="alice",
            credential_source="server",
        )

    assert headers == [""]
    assert fault.attempts == 1
    answer_row = next(
        m
        for m in await storage.get_chat_messages(job_id, username="alice")
        if m["id"] == assistant_id
    )
    assert (answer_row["content"], answer_row["status"]) == ("the answer", "completed")


@pytest.mark.parametrize("admin", [False, True])
def test_cli_reports_reused_session_as_ready(admin, monkeypatch):
    monkeypatch.setenv("ROOTCOZ_SERVER", "http://test-server:8000")
    label = "Admin chat" if admin else "Chat"
    args = ["admin-chat", "init"] if admin else ["chat", "init", "job"]
    args.extend(["--provider", "openai", "--model", "m"])
    with (
        patch(
            "rootcoz.cli.main.get_server_config",
            return_value=ServerConfig(url="http://test-server:8000"),
        ),
        patch("rootcoz.cli.main._get_client") as get_client,
    ):
        client = MagicMock()
        get_client.return_value = client
        if admin:
            client.init_admin_chat.return_value = {
                "ready": True,
                "session_id": "session-123",
            }
        else:
            client.init_chat.return_value = {
                "ready": False,
                "preparing": {"phase": "preparing", "detail": ""},
            }
            client.get_chat_history.return_value = {
                "messages": [],
                "total": 0,
                "preparing": None,
                "active_session": {
                    "ai_provider": "openai",
                    "ai_model": "m",
                    "credential_source": "server",
                },
            }
        with patch("time.sleep"):
            result = CliRunner().invoke(app, args)
            assert result.exit_code == 0
            assert f"{label} started" in result.output
            assert "Ready: True" in result.output
            assert "session-123" not in result.output
            json_result = CliRunner().invoke(app, ["--json", *args])
        assert json_result.exit_code == 0
        payload = json.loads(json_result.output)
        assert payload["ready"] is True
        if admin:
            assert payload["session_id"] == "session-123"
        else:
            assert (payload["ai_provider"], payload["ai_model"]) == ("openai", "m")
            assert payload["error"] is None
            assert "session-123" not in json_result.output
