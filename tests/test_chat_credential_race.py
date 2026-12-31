"""In-flight chat results cannot restore a session after credential rotation."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from pi_sidecar_client import AIResult

from rootcoz import ai_catalog, ai_client, config, main, storage
from rootcoz.ai_client import call_ai as real_call_ai
from rootcoz.engine import chat
from rootcoz.models import ChatInitRequest, ChatMessageRequest
from rootcoz.sources import chat_workspace
from tests.conftest import capture_main_logs, principal_state


@pytest.fixture
def setup_admin_chat(tmp_path, monkeypatch):
    """Initialize DB, admin user ``alice``, and optional seeded admin chat session."""

    async def _setup(
        *,
        seed_session: bool = True,
        credential_source: str = "server",
        can_use_server_providers: bool = False,
        add_pending: bool = False,
    ) -> tuple[int, int]:
        db_path = tmp_path / "admin-race.db"
        monkeypatch.setattr(storage, "DB_PATH", db_path)
        monkeypatch.setattr(main, "DB_PATH", db_path)
        await storage.init_db()
        await storage.create_admin_user(
            "alice", can_use_server_providers=can_use_server_providers
        )
        if seed_session:
            monkeypatch.setattr(
                chat, "ensure_chat_workspace", lambda *a, **kw: tmp_path
            )
            await storage.save_ai_session_source("sid", "alice", "p", credential_source)
            await storage.add_chat_message(
                main.ADMIN_CHAT_JOB_ID,
                "assistant",
                "",
                username="alice",
                ai_provider="p",
                ai_model="m",
                session_id="sid",
            )
        if add_pending:
            return await storage.add_chat_message_pair(
                main.ADMIN_CHAT_JOB_ID,
                "hi",
                username="alice",
                ai_provider="p",
                ai_model="m",
            )
        return (0, 0)

    return _setup


async def _setup_chat_workspace(
    monkeypatch,
    tmp_path,
    *,
    job_id: str | None = None,
    result_payload: dict | None = None,
) -> None:
    """Stub chat workspace / repo cloning / auth header for job or admin turns."""
    if job_id is not None:
        await storage.save_result(
            job_id,
            "",
            "completed",
            result_payload
            or {"status": "completed", "summary": "test", "failures": []},
        )
        monkeypatch.setattr(chat, "clone_chat_repos", AsyncMock(return_value=False))
        monkeypatch.setattr(
            chat_workspace, "setup_ci_build_workspace", AsyncMock(return_value=False)
        )
        monkeypatch.setattr(
            main,
            "_resolve_chat_credentials",
            AsyncMock(return_value=("", "", None, "", "")),
        )
    monkeypatch.setattr(chat, "ensure_chat_workspace", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(main, "_create_ai_auth_header", AsyncMock(return_value=""))


@pytest.mark.asyncio
async def test_queued_admin_chat_demotion_cannot_mint_admin_token_or_call_ai(
    setup_admin_chat, monkeypatch
):
    await setup_admin_chat()

    async def validate(provider, model, **kwargs):
        return ai_catalog.ResolvedAiSelection(provider, model, "server")

    monkeypatch.setattr(main, "_normalize_and_validate_ai_params", validate)
    tools = []
    monkeypatch.setattr(chat, "build_admin_custom_tools", lambda **kw: tools.append(kw))
    minted = []
    create_session = storage.create_session

    async def track_session(*args, **kwargs):
        token = await create_session(*args, **kwargs)
        minted.append(token)
        return token

    monkeypatch.setattr(storage, "create_session", track_session)
    ai = AsyncMock(return_value=(True, "reply", "sid"))
    monkeypatch.setattr(chat, "admin_chat_with_ai", ai)
    request = SimpleNamespace(state=principal_state(username="alice", is_admin=True))
    tasks = BackgroundTasks()
    queued = await main.send_admin_chat_message(
        ChatMessageRequest(message="hello"), request, tasks
    )
    await storage.change_user_role("alice", "reviewer")
    await tasks()

    msg = (await storage.get_chat_messages(main.ADMIN_CHAT_JOB_ID, username="alice"))[
        -1
    ]
    assert msg["id"] == queued["assistant_message_id"]
    # If the worker minted a token, it must not grant the demoted user schema access.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        for token in minted:
            response = await client.get(
                "/api/admin/db/schema", headers={"Authorization": f"Bearer {token}"}
            )
            assert response.status_code == 403
    assert not minted
    assert msg["status"] == "failed" and msg["content"]
    assert msg["session_id"] == ""
    ai.assert_not_awaited()
    assert not tools
    assert await main._create_ai_auth_header("alice", is_admin=True) == ""


async def _run_admin_demotion_race(
    user_id: int,
    pending: int,
    reached: asyncio.Event,
    resume: asyncio.Event,
    *,
    credential_source: str = "server",
) -> dict:
    """Start an admin turn, demote ``alice`` at ``reached``, and return settled row."""
    task = asyncio.create_task(
        main._process_admin_chat_message(
            user_msg_id=user_id,
            assistant_msg_id=pending,
            message="hi",
            ai_provider_override="p",
            ai_model_override="m",
            username="alice",
            credential_source=credential_source,
        )
    )
    try:
        await asyncio.wait_for(reached.wait(), 10)
        await storage.change_user_role("alice", "reviewer")
    finally:
        resume.set()
        await task
    return (await storage.get_chat_messages(main.ADMIN_CHAT_JOB_ID, username="alice"))[
        -1
    ]


@pytest.mark.asyncio
async def test_admin_chat_demotion_during_ai_discards_reply(
    setup_admin_chat, monkeypatch
):
    user_id, pending = await setup_admin_chat(add_pending=True)
    monkeypatch.setattr(chat, "build_admin_custom_tools", lambda **kw: [])
    reached, resume = asyncio.Event(), asyncio.Event()

    async def delayed_ai(**kwargs):
        reached.set()
        await resume.wait()
        return True, "privileged reply", "new-session"

    monkeypatch.setattr(chat, "admin_chat_with_ai", delayed_ai)
    message = await _run_admin_demotion_race(user_id, pending, reached, resume)
    assert message["status"] == "failed"
    assert "privileged reply" not in message["content"]
    assert message["session_id"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("credential_source", ["user", "server"])
async def test_admin_chat_demotion_after_role_check_cannot_commit_reply(
    setup_admin_chat, monkeypatch, credential_source
):
    _, pending = await setup_admin_chat(
        credential_source=credential_source,
        can_use_server_providers=True,
        add_pending=True,
    )
    monkeypatch.setattr(chat, "build_admin_custom_tools", lambda **kw: [])
    monkeypatch.setattr(
        chat,
        "admin_chat_with_ai",
        AsyncMock(return_value=(True, "secret reply", "new-sid")),
    )
    reached, resume = asyncio.Event(), asyncio.Event()
    complete = storage.complete_chat_message_if_generation

    async def delayed_complete(*args, **kwargs):
        reached.set()
        await resume.wait()
        return await complete(*args, **kwargs)

    monkeypatch.setattr(
        storage, "complete_chat_message_if_generation", delayed_complete
    )
    message = await _run_admin_demotion_race(
        0, pending, reached, resume, credential_source=credential_source
    )
    assert message["status"] == "failed"
    assert "secret reply" not in message["content"]
    assert message["session_id"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_id,username,server_source,allowed",
    [
        ("job", "alice", False, True),
        (main.ADMIN_CHAT_JOB_ID, "alice", False, False),
        (main.ADMIN_CHAT_JOB_ID, "alice", True, False),
        (main.ADMIN_CHAT_JOB_ID, "admin", False, True),
    ],
)
async def test_completion_role_gate_only_affects_managed_admin_chat(
    tmp_path, monkeypatch, job_id, username, server_source, allowed
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "roles.db")
    await storage.init_db()
    await storage.create_admin_user("alice", can_use_server_providers=True)
    _, pending = await storage.add_chat_message_pair(job_id, "hi", username=username)
    if username == "alice":
        await storage.change_user_role("alice", "reviewer")
    saved = await storage.complete_chat_message_if_generation(
        pending,
        content="reply",
        ai_provider="p",
        ai_model="m",
        session_id="sid",
        credential_generation=None,
        server_source=server_source,
    )
    message = (await storage.get_chat_messages(job_id, username=username))[-1]
    assert saved is allowed
    assert message["status"] == ("completed" if allowed else "pending")
    assert message["content"] == ("reply" if allowed else "")


@pytest.mark.asyncio
async def test_admin_db_query_demotion_while_reading_body_rejects_sql(setup_admin_chat):
    await setup_admin_chat(seed_session=False)
    reading = asyncio.Event()
    resume = asyncio.Event()

    async def delayed_json():
        reading.set()
        await resume.wait()
        return {"sql": "SELECT 1 AS result"}

    request = SimpleNamespace(
        state=principal_state(username="alice", is_admin=True), json=delayed_json
    )
    task = asyncio.create_task(main.admin_db_query(request))
    try:
        await asyncio.wait_for(reading.wait(), 10)
        await storage.change_user_role("alice", "reviewer")
    finally:
        resume.set()
    with pytest.raises(HTTPException) as exc:
        await task
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_db_query_still_allows_bootstrap_and_live_admin(setup_admin_chat):
    await setup_admin_chat(seed_session=False)

    async def body():
        return {"sql": "SELECT 1 AS result"}

    for username in ("alice", "admin"):
        request = SimpleNamespace(
            state=principal_state(username=username, is_admin=True), json=body
        )
        assert (await main.admin_db_query(request))["rows"] == [{"result": 1}]


@pytest.mark.asyncio
async def test_admin_chat_demotion_while_preparing_tools_stops_ai(
    setup_admin_chat, monkeypatch
):
    user_id, pending = await setup_admin_chat(add_pending=True)
    tools = []
    monkeypatch.setattr(
        chat, "build_admin_custom_tools", lambda **kw: tools.append(kw) or []
    )
    ai = AsyncMock()
    monkeypatch.setattr(chat, "admin_chat_with_ai", ai)
    created, resume = asyncio.Event(), asyncio.Event()
    create = main._create_ai_auth_header

    async def paused_header(*args, **kwargs):
        header = await create(*args, **kwargs)
        created.set()
        await resume.wait()
        return header

    monkeypatch.setattr(main, "_create_ai_auth_header", paused_header)
    message = await _run_admin_demotion_race(user_id, pending, created, resume)
    assert message["status"] == "failed"
    assert message["session_id"] == ""
    ai.assert_not_awaited()
    assert not tools


@pytest.mark.asyncio
async def test_admin_token_revoked_if_demoted_while_minting(
    setup_admin_chat, monkeypatch
):
    await setup_admin_chat(seed_session=False)
    minted = []
    create = storage.create_session

    async def demote_before_insert(*args, **kwargs):
        await storage.change_user_role("alice", "reviewer")
        token = await create(*args, **kwargs)
        minted.append(token)
        return token

    monkeypatch.setattr(storage, "create_session", demote_before_insert)
    assert await main._create_ai_auth_header("alice", is_admin=True) == ""
    assert len(minted) == 1
    assert await storage.get_session(minted[0]) is None


@pytest.mark.asyncio
async def test_current_admin_chat_auth_token_can_read_schema(setup_admin_chat):
    await setup_admin_chat(seed_session=False)
    header = await main._create_ai_auth_header("alice", is_admin=True)
    assert header.startswith("Bearer ")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/api/admin/db/schema", headers={"Authorization": header}
        )
    assert response.status_code == 200


async def _start_user_chat(job_id: str) -> None:
    await storage.save_ai_session_source("old-session", "alice", "p", "user")
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username="alice",
        ai_provider="p",
        ai_model="m",
        session_id="old-session",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("job_id", ["job", "__admin_chat__"])
@pytest.mark.parametrize("replacement", ["new-key", None])
async def test_in_flight_chat_cannot_restore_revoked_session(
    tmp_path, monkeypatch, job_id, replacement
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "chat.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "p", "old-key")
    generation = await storage.get_user_ai_credential_generation("alice", "p")
    await storage.save_ai_session_source("old-session", "alice", "p", "user")
    await storage.add_chat_message(
        job_id=job_id,
        role="assistant",
        content="old",
        username="alice",
        ai_provider="p",
        ai_model="m",
        session_id="old-session",
    )
    _, pending = await storage.add_chat_message_pair(
        job_id, "hello", username="alice", ai_provider="p", ai_model="m"
    )
    assert await storage.update_user_ai_credential("alice", "p", replacement) == [
        "old-session"
    ]
    await storage.update_chat_message_status(pending, "completed")
    assert not await storage.update_chat_message_ai_fields(
        pending,
        ai_provider="p",
        ai_model="m",
        session_id="old-session",
        credential_generation=generation,
    )
    assert all(
        not msg["session_id"]
        for msg in await storage.get_chat_messages(job_id, username="alice")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "generation_case,server_source,expected_saved",
    [
        ("current", False, True),
        ("rotated", False, False),
        ("none", False, True),
        ("rotated", True, True),
    ],
)
async def test_complete_chat_message_is_atomic_and_generation_gated(
    tmp_path, monkeypatch, generation_case, server_source, expected_saved
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "complete.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    if server_source:
        assert await storage.can_user_use_server_providers("alice")
    await storage.update_user_ai_credential("alice", "p", "old-key")
    _, pending = await storage.add_chat_message_pair("job", "hello", username="alice")
    generation = await storage.get_user_ai_credential_generation("alice", "p")
    if generation_case == "rotated":
        await storage.update_user_ai_credential("alice", "p", "new-key")
    if generation_case == "none":
        generation = None

    saved = await storage.complete_chat_message_if_generation(
        pending,
        content="reply",
        ai_provider="p",
        ai_model="m",
        session_id="session",
        credential_generation=generation,
        server_source=server_source,
    )
    message = (await storage.get_chat_messages("job", username="alice"))[-1]
    assert saved is expected_saved
    assert (
        message["content"],
        message["status"],
        message["ai_provider"],
        message["ai_model"],
        message["session_id"],
    ) == (
        ("reply", "completed", "p", "m", "session")
        if saved
        else ("", "pending", "", "", "")
    )
    assert not await storage.complete_chat_message_if_generation(
        -1,
        content="reply",
        ai_provider="p",
        ai_model="m",
        session_id="session",
        credential_generation=generation,
        server_source=server_source,
    )


@pytest.mark.asyncio
async def test_rotating_user_key_only_invalidates_own_user_sessions(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "rotation.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.create_user("bob", role="reviewer")
    await storage.update_user_ai_credential("alice", "p", "old-key")
    for job, sid, owner, source in (
        ("job-user", "user-sid", "alice", "user"),
        ("job-server", "server-sid", "alice", "server"),
        ("job-legacy", "legacy-sid", "alice", None),
        ("job-other", "other-sid", "alice", None),
        ("job-foreign", "foreign-sid", "bob", "server"),
    ):
        if source:
            await storage.save_ai_session_source(sid, owner, "p", source)
        await storage.add_chat_message(
            job,
            "assistant",
            "",
            username="alice",
            ai_provider="other" if job == "job-other" else "p",
            ai_model="m",
            session_id=sid,
        )
    assert set(await storage.update_user_ai_credential("alice", "p", "new-key")) == {
        "user-sid",
        "legacy-sid",
    }
    assert await storage.get_latest_chat_session("job-user", "alice") is None
    assert await storage.get_latest_chat_session("job-legacy", "alice") is None
    assert (await storage.get_latest_chat_session("job-server", "alice"))[
        "session_id"
    ] == "server-sid"
    assert (await storage.get_latest_chat_session("job-other", "alice"))[
        "session_id"
    ] == "other-sid"
    assert await storage.get_ai_session_source("server-sid", "alice", "p") == "server"
    assert await storage.get_ai_session_source("foreign-sid", "bob", "p") == "server"
    for sid in ("user-sid", "legacy-sid"):
        with pytest.raises(ValueError, match="revoked"):
            await storage.get_ai_session_source(sid, "alice", "p")
    delete = AsyncMock()
    assert await storage.delete_revoked_ai_session("legacy-sid", delete)
    delete.assert_awaited_once_with("legacy-sid")


@pytest.mark.asyncio
async def test_rotated_latest_start_blocks_older_server_but_not_other_chats(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "latest.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "p", "old-key")
    for job, sid, source in (
        ("same-job", "earlier-server", "server"),
        ("other-job", "other-server", "server"),
        ("same-job", "newer-user", "user"),
    ):
        await storage.save_ai_session_source(sid, "alice", "p", source)
        await storage.add_chat_message(
            job,
            "assistant",
            "",
            username="alice",
            ai_provider="p",
            ai_model="m",
            session_id=sid,
        )
    await storage.update_user_ai_credential("alice", "p", "new-key")
    assert await storage.get_latest_chat_session("same-job", "alice") is None
    assert (await storage.get_latest_chat_session("other-job", "alice"))[
        "session_id"
    ] == "other-server"
    assert (
        await storage.get_ai_session_source("earlier-server", "alice", "p") == "server"
    )
    await storage.save_ai_session_source("fresh-server", "alice", "p", "server")
    await storage.add_chat_message(
        "same-job",
        "assistant",
        "",
        username="alice",
        ai_provider="p",
        ai_model="m",
        session_id="fresh-server",
    )
    assert (await storage.get_latest_chat_session("same-job", "alice"))[
        "session_id"
    ] == "fresh-server"


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("change", ["revoke", "replace", "other", "same", "absent"])
async def test_mid_flight_user_key_change_isolation(
    tmp_path, monkeypatch, admin, change
):
    """Rotating/deleting the active user key discards the reply; unrelated/noop edits do not."""
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "mid-flight-key.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "p", "old-key")
    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    await _setup_chat_workspace(monkeypatch, tmp_path, job_id=None if admin else job_id)
    invalidates = change in {"revoke", "replace"}

    async def change_during_call(**kwargs):
        mutations = {
            "revoke": ("p", None),
            "replace": ("p", "rotated-key"),
            "other": ("other", "other-key"),
            "same": ("p", "old-key"),
            "absent": ("other", None),
        }
        provider, key = mutations[change]
        await storage.update_user_ai_credential("alice", provider, key)
        return True, "reply", "stale-session" if invalidates else "new-session"

    monkeypatch.setattr(
        chat, "admin_chat_with_ai" if admin else "chat_with_ai", change_during_call
    )
    await _start_user_chat(job_id)
    user_id, assistant_id = await storage.add_chat_message_pair(
        job_id, "hello", username="alice", ai_provider="p", ai_model="m"
    )
    discarded, revoked = AsyncMock(), AsyncMock()
    monkeypatch.setattr(main, "_discard_unsaved_ai_session", discarded)
    monkeypatch.setattr(main, "_revoke_ai_sessions", revoked)
    process = main._process_admin_chat_message if admin else main._process_chat_message
    await process(
        **({} if admin else {"job_id": job_id}),
        user_msg_id=user_id,
        assistant_msg_id=assistant_id,
        message="hello",
        ai_provider_override="p",
        ai_model_override="m",
        username="alice",
    )
    message = (await storage.get_chat_messages(job_id, username="alice"))[-1]
    if invalidates:
        assert message["status"] == "failed" and message["content"] != "reply"
        assert message["session_id"] == ""
        assert await storage.get_latest_chat_session(job_id, "alice") is None
        discarded.assert_awaited_once_with("stale-session", "alice", "p")
    else:
        assert (message["status"], message["content"], message["session_id"]) == (
            "completed",
            "reply",
            "new-session",
        )
        discarded.assert_not_awaited()
        revoked.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_revoked_server_grant_mid_call_does_not_publish_reply(
    tmp_path, monkeypatch, admin
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "grant.db")
    await storage.init_db()
    username = "admin" if admin else "alice"
    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    if not admin:
        await storage.create_user(
            username, role="reviewer", can_use_server_providers=True
        )
    await _setup_chat_workspace(monkeypatch, tmp_path, job_id=None if admin else job_id)
    await storage.save_ai_session_source("server-sid", username, "p", "server")
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username=username,
        ai_provider="p",
        ai_model="m",
        session_id="server-sid",
    )
    _, pending = await storage.add_chat_message_pair(
        job_id, "hello", username=username, ai_provider="p", ai_model="m"
    )

    async def revoke(**kwargs):
        if not admin:
            await storage.set_user_can_use_server_providers(username, False)
        return True, "SECRET REPLY", "server-sid"

    monkeypatch.setattr(chat, "admin_chat_with_ai" if admin else "chat_with_ai", revoke)
    process = main._process_admin_chat_message if admin else main._process_chat_message
    await process(
        **({} if admin else {"job_id": job_id}),
        user_msg_id=1,
        assistant_msg_id=pending,
        message="hello",
        ai_provider_override="p",
        ai_model_override="m",
        username=username,
        credential_source="server",
    )
    msg = (await storage.get_chat_messages(job_id, username=username))[-1]
    if admin:
        assert msg["content"] == "SECRET REPLY" and msg["status"] == "completed"
    else:
        assert msg["status"] == "failed"
        assert "SECRET REPLY" not in msg["content"]


# -- The completion guard asks the same question as Start (#582) ------------
#
# A server-credential chat session without the full grant can only exist on an
# admin-declared free pair, so the completion recheck must use the canonical
# predicate (full grant, or the free grant for a pair still declared free)
# instead of the full grant alone — the defect that failed every free turn.

_FREE_PAIR = ("p", "m")


async def _run_turn(
    tmp_path,
    monkeypatch,
    *,
    admin: bool = False,
    full_grant: bool = False,
    free_pair: bool = False,
    free_models: bool = True,
    source: str = "server",
    during_call=None,
) -> dict:
    """Run one chat turn as ``alice`` and return the assistant row it settled."""
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "free-pair-turn.db")
    await storage.init_db()
    if admin:
        await storage.create_admin_user("alice")
    else:
        await storage.create_user(
            "alice", role="reviewer", can_use_server_providers=full_grant
        )
        await storage.update_user_ai_credential("alice", "p", "user-key")

    class _Settings:
        enable_free_models = free_models
        active_server_providers = ""

    monkeypatch.setattr(config, "get_settings", lambda: _Settings())
    if free_pair:
        await storage.set_free_ai_models([_FREE_PAIR], "admin")

    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    await _setup_chat_workspace(monkeypatch, tmp_path, job_id=None if admin else job_id)
    await storage.save_ai_session_source("turn-sid", "alice", "p", source)
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username="alice",
        ai_provider="p",
        ai_model="m",
        session_id="turn-sid",
    )
    _, pending = await storage.add_chat_message_pair(
        job_id, "hello", username="alice", ai_provider="p", ai_model="m"
    )

    async def ai_call(**kwargs):
        if during_call:
            await during_call()
        return True, "the answer", "turn-sid"

    monkeypatch.setattr(
        chat, "admin_chat_with_ai" if admin else "chat_with_ai", ai_call
    )
    process = main._process_admin_chat_message if admin else main._process_chat_message
    await process(
        **({} if admin else {"job_id": job_id}),
        user_msg_id=1,
        assistant_msg_id=pending,
        message="hello",
        ai_provider_override="p",
        ai_model_override="m",
        username="alice",
        credential_source=source,
    )
    return (await storage.get_chat_messages(job_id, username="alice"))[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turn_kwargs,expected_status,expected_content",
    [
        ({"free_pair": True}, "completed", "the answer"),
        (
            {"free_pair": False},
            "failed",
            "Server provider access requires an administrator grant",
        ),
        ({"free_pair": True, "free_models": False}, "failed", ""),
        ({"source": "user"}, "completed", "the answer"),
        ({"full_grant": True}, "completed", "the answer"),
    ],
    ids=[
        "free-pair-succeeds",
        "undeclared-pair-refused",
        "free-models-disabled-refused",
        "user-source-unaffected",
        "full-grant-unaffected",
    ],
)
async def test_completion_guard_grant_matrix(
    tmp_path, monkeypatch, caplog, turn_kwargs, expected_status, expected_content
):
    caplog.set_level(logging.INFO)
    with capture_main_logs(caplog, logging.INFO):
        msg = await _run_turn(tmp_path, monkeypatch, **turn_kwargs)
    assert msg["status"] == expected_status
    if expected_status == "completed":
        assert msg["content"] == expected_content
    else:
        assert "the answer" not in msg["content"]
        if expected_content:
            assert msg["content"] == expected_content
            logs = "\n".join(record.getMessage() for record in caplog.records)
            assert "p/m" in logs and "revoked" not in logs


@pytest.mark.asyncio
async def test_admin_chat_completion_uses_the_same_predicate(tmp_path, monkeypatch):
    """Admin chat shares the predicate: a pair deselected mid-call is refused."""

    async def deselect() -> None:
        await storage.set_server_provider_models(
            "p", [{"id": "other", "included": True}], "admin"
        )

    msg = await _run_turn(tmp_path, monkeypatch, admin=True, during_call=deselect)
    assert msg["status"] == "failed"
    assert "the answer" not in msg["content"]
    assert "excluded from server credentials" in msg["content"]


@pytest.mark.asyncio
async def test_credential_rotation_preserves_server_reply_in_flight(
    tmp_path, monkeypatch
):
    async def rotate() -> None:
        await storage.update_user_ai_credential("alice", "p", "new-key")

    msg = await _run_turn(tmp_path, monkeypatch, full_grant=True, during_call=rotate)
    assert (msg["status"], msg["content"], msg["session_id"]) == (
        "completed",
        "the answer",
        "turn-sid",
    )


@pytest.mark.asyncio
async def test_server_grant_revoked_while_completion_waits(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "grant-commit.db")
    await storage.init_db()
    await storage.create_user("alice", role="reviewer", can_use_server_providers=True)
    _, pending = await storage.add_chat_message_pair("job", "hi", username="alice")
    await storage.set_user_can_use_server_providers("alice", False)
    assert not await storage.complete_chat_message_if_generation(
        pending,
        content="SECRET REPLY",
        ai_provider="p",
        ai_model="m",
        session_id="sid",
        credential_generation=None,
        server_source=True,
    )
    assert (
        "SECRET REPLY"
        not in (await storage.get_chat_messages("job", username="alice"))[-1]["content"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retired", [False, True])
async def test_free_pair_reply_publishes_only_while_the_pair_stays_free(
    tmp_path, monkeypatch, retired
):
    """The commit mirrors the free-pair half of the grant predicate (#582)."""

    class _Settings:
        enable_free_models = True

    monkeypatch.setattr(config, "get_settings", lambda: _Settings())
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "free-commit.db")
    await storage.init_db()
    await storage.create_user("alice", role="reviewer")
    await storage.set_free_ai_models([("p", "m")], "admin")
    _, pending = await storage.add_chat_message_pair("job", "hi", username="alice")
    if retired:
        await storage.set_free_ai_models([], "admin")
    saved = await storage.complete_chat_message_if_generation(
        pending,
        content="FREE REPLY",
        ai_provider="p",
        ai_model="m",
        session_id="sid",
        credential_generation=None,
        server_source=True,
    )
    assert saved is not retired
    message = (await storage.get_chat_messages("job", username="alice"))[-1]
    assert (message["content"], message["status"]) == (
        ("", "pending") if retired else ("FREE REPLY", "completed")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_id,label", [("job", "Chat"), (main.ADMIN_CHAT_JOB_ID, "Admin chat")]
)
async def test_discard_notifies_only_pending_placeholder(
    tmp_path, monkeypatch, job_id, label
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "discard.db")
    await storage.init_db()
    _, pending = await storage.add_chat_message_pair(job_id, "hello", username="alice")
    monkeypatch.setattr(main, "_discard_unsaved_ai_session", revoked := AsyncMock())
    notifications = []
    monkeypatch.setattr(
        main,
        "notify_chat_changed",
        lambda job_id, *, username: notifications.append((job_id, username)),
    )
    await main._discard_unsaved_chat_response(
        pending, job_id, "alice", "p", "sid", label
    )
    revoked.assert_awaited_once_with("sid", "alice", "p")
    assert notifications == [(job_id, "alice")]
    await main._discard_unsaved_chat_response(
        pending, job_id, "alice", "p", None, label
    )
    assert notifications == [(job_id, "alice")]
    revoked.assert_awaited_once()


async def test_credential_failure_only_changes_pending_message(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "pending-only.db")
    await storage.init_db()
    _, pending = await storage.add_chat_message_pair("job", "hello", username="alice")
    assert await storage.fail_pending_chat_message(pending, "Aborted by user.")
    assert not await storage.fail_pending_chat_message(pending, "Credentials changed")
    message = (await storage.get_chat_messages("job", username="alice"))[-1]
    assert (message["content"], message["status"]) == ("Aborted by user.", "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_abort_between_status_check_and_completion_preserves_reason(
    tmp_path, monkeypatch, admin
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "abort.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    job_id = main.ADMIN_CHAT_JOB_ID if admin else "job"
    await _setup_chat_workspace(monkeypatch, tmp_path, job_id=None if admin else job_id)
    monkeypatch.setattr(
        chat,
        "admin_chat_with_ai" if admin else "chat_with_ai",
        AsyncMock(return_value=(True, "reply", "new-session")),
    )
    await _start_user_chat(job_id)
    user_id, assistant_id = await storage.add_chat_message_pair(
        job_id, "hello", username="alice", ai_provider="p", ai_model="m"
    )
    reached = asyncio.Event()
    resume = asyncio.Event()
    complete = storage.complete_chat_message_if_generation

    async def paused_complete(*args, **kwargs):
        reached.set()
        await resume.wait()
        return await complete(*args, **kwargs)

    monkeypatch.setattr(storage, "complete_chat_message_if_generation", paused_complete)
    monkeypatch.setattr(main, "_discard_unsaved_ai_session", revoked := AsyncMock())
    process = main._process_admin_chat_message if admin else main._process_chat_message
    task = asyncio.create_task(
        process(
            **({} if admin else {"job_id": job_id}),
            user_msg_id=user_id,
            assistant_msg_id=assistant_id,
            message="hello",
            ai_provider_override="p",
            ai_model_override="m",
            username="alice",
        )
    )
    try:
        await asyncio.wait_for(reached.wait(), 10)
        # The abort request wins after the handler's status read but before its UPDATE.
        await storage.update_chat_message_content(assistant_id, "Aborted by user.")
        await storage.update_chat_message_status(assistant_id, "failed")
    finally:
        resume.set()
        await task
    message = (await storage.get_chat_messages(job_id, username="alice"))[-1]
    assert (message["status"], message["content"], message["session_id"]) == (
        "failed",
        "Aborted by user.",
        "",
    )
    revoked.assert_awaited_once_with("new-session", "alice", "p")


@pytest.mark.asyncio
async def test_initial_session_rotation_discards_and_revokes(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "init.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    generation = await storage.get_user_ai_credential_generation("alice", "p")
    await storage.update_user_ai_credential("alice", "p", "rotated")
    assert not await storage.add_chat_message(
        job_id="job",
        role="assistant",
        content="",
        username="alice",
        ai_provider="p",
        ai_model="m",
        session_id="stale",
        credential_generation=generation,
    )
    assert await storage.get_chat_messages("job", username="alice") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_initial_chat_handler_revokes_session_rotated_before_insert(
    tmp_path, monkeypatch, admin
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "init-handler.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "p", "old-key")

    async def validate(provider, model, *, username=None):
        return ai_catalog.ResolvedAiSelection(provider, model, "user")

    monkeypatch.setattr(main, "_validate_catalog_selection", validate)
    deleted = AsyncMock(side_effect=OSError("sidecar offline"))
    monkeypatch.setattr(
        "pi_sidecar_client.get_sidecar_client",
        lambda: SimpleNamespace(delete_session=deleted),
    )

    async def rotate_during_init(**_kwargs):
        await storage.save_ai_session_source("stale-session", "alice", "p", "user")
        await storage.update_user_ai_credential("alice", "p", "new-key")
        return "stale-session"

    if admin:
        job_id = main.ADMIN_CHAT_JOB_ID
        await _setup_chat_workspace(monkeypatch, tmp_path)
        monkeypatch.setattr(chat, "init_admin_chat_session", rotate_during_init)
        monkeypatch.setattr(
            main,
            "get_settings",
            lambda: SimpleNamespace(
                ai_provider="p",
                ai_model="m",
                enable_github_issues=False,
                enable_gitlab_issues=False,
                enable_jira_issues=False,
                gitlab_url="",
                tests_repo_url="",
            ),
        )
        result = await main.init_admin_chat(
            SimpleNamespace(state=principal_state(username="alice", is_admin=True)),
            ChatInitRequest(ai_provider="p", ai_model="m"),
        )
    else:
        job_id = "job"
        await _setup_chat_workspace(
            monkeypatch,
            tmp_path,
            job_id=job_id,
            result_payload={
                "status": "completed",
                "summary": "test",
                "failures": [],
                "ai_provider": "p",
                "ai_model": "m",
            },
        )
        monkeypatch.setattr(chat, "init_chat_session", rotate_during_init)
        result = await main._init_chat_under_barrier(
            job_id,
            "alice",
            ChatInitRequest(ai_provider="p", ai_model="m"),
        )

    assert result["session_id"] == ""
    assert all(
        not msg["session_id"]
        for msg in await storage.get_chat_messages(job_id, username="alice")
    )
    assert await storage.list_revoked_ai_sessions() == ["stale-session"]
    with pytest.raises(ValueError, match="revoked"):
        await storage.get_ai_session_source("stale-session", "alice", "p")
    deleted.assert_awaited_once_with("stale-session")


# -- Credential source pinning invariants (folded from test_chat_source_pinning.py) --


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["sid", None], ids=["resumed", "new-direct"])
async def test_pinned_call_ai_rejects_source_switch(tmp_path, monkeypatch, session_id):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "source-pin.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    if session_id:
        await storage.update_user_ai_credential("alice", "openai", "user-key")
        await storage.save_ai_session_source(session_id, "alice", "openai", "server")
    monkeypatch.setattr(
        ai_catalog,
        "resolve_ai_selection",
        AsyncMock(return_value=ai_catalog.ResolvedAiSelection("openai", "m", "user")),
    )
    monkeypatch.setattr(
        ai_client,
        "session_key",
        AsyncMock(return_value="user-key" if session_id else None),
    )
    call = AsyncMock(return_value=AIResult(success=True, text="SERVER REPLY"))
    monkeypatch.setattr(ai_client, "_call_with_safe_error", call)
    user = ai_client.ai_username.set("alice")
    try:
        result = await real_call_ai(
            "hello",
            ai_provider="openai",
            ai_model="m",
            session_id=session_id,
            pinned_credential_source="user",
        )
        assert not result.success
        call.assert_not_awaited()
    finally:
        ai_client.ai_username.reset(user)


@pytest.mark.asyncio
async def test_lost_user_session_never_retries_on_server_after_key_removed(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "lost-user-retry.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    await storage.update_user_ai_credential("alice", "openai", "user-key")
    await storage.save_ai_session_source("sid", "alice", "openai", "user")
    monkeypatch.setattr(
        ai_catalog,
        "resolve_ai_selection",
        AsyncMock(return_value=ai_catalog.ResolvedAiSelection("openai", "m", "user")),
    )
    monkeypatch.setattr(
        ai_client, "supported_key_providers", AsyncMock(return_value=["openai"])
    )
    monkeypatch.setattr(chat, "call_ai", real_call_ai)
    calls = []

    async def safe_call(sidecar, *args, **kwargs):
        calls.append(sidecar)
        if kwargs.get("session_id"):
            await storage.update_user_ai_credential("alice", "openai", None)
            return AIResult(success=False, text="session not found")
        return AIResult(success=True, text="SERVER REPLY")

    monkeypatch.setattr(ai_client, "_call_with_safe_error", safe_call)
    user = ai_client.ai_username.set("alice")
    try:
        success, text, _ = await chat._chat_with_ai_impl(
            message="hi",
            history=[],
            ai_provider="openai",
            ai_model="m",
            build_prompt_fn=lambda: "prompt",
            session_id="sid",
            pinned_credential_source="user",
        )
        assert not success
        assert "SERVER REPLY" not in text
        assert len(calls) == 1
    finally:
        ai_client.ai_username.reset(user)


@pytest.mark.asyncio
async def test_direct_server_call_discards_reply_after_grant_revoked(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "grant-direct.db")
    await storage.init_db()
    await storage.create_user("alice", role="reviewer", can_use_server_providers=True)
    await storage.save_ai_session_source("sid", "alice", "openai", "server")
    await storage.add_chat_message(
        "job",
        "assistant",
        "",
        username="alice",
        ai_provider="openai",
        ai_model="m",
        session_id="sid",
    )
    # Pinned server session choice stays valid without re-resolving stale catalog state.
    assert await main._check_chat_session_choice(
        "job", "alice", "openai", "m", "server"
    ) == ("sid", "server")

    monkeypatch.setattr(
        ai_catalog,
        "resolve_ai_selection",
        AsyncMock(return_value=ai_catalog.ResolvedAiSelection("openai", "m", "server")),
    )

    async def revoke(*args, **kwargs):
        await storage.set_user_can_use_server_providers("alice", False)
        return AIResult(success=True, text="SECRET REPLY")

    monkeypatch.setattr(ai_client, "_call_with_safe_error", revoke)
    user = ai_client.ai_username.set("alice")
    try:
        result = await real_call_ai(
            "hi",
            ai_provider="openai",
            ai_model="m",
            pinned_credential_source="server",
        )
        assert not result.success
        assert "SECRET REPLY" not in result.text
    finally:
        ai_client.ai_username.reset(user)


# -- Free-model thinking_level cap retirement & re-init reuse ----------------


@pytest.mark.asyncio
async def test_lowered_free_cap_retires_open_chat_session_and_reinit_without_flag_reuses(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "chat_cap.db"
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_FREE_MODELS", "true")
    monkeypatch.setenv("FREE_MODELS_MAX_THINKING_LEVEL", "high")
    config.clear_settings_cache()
    config.clear_db_settings_cache()
    try:
        await storage.init_db()
        await storage.create_user("freeuser", role="reviewer")
        await storage.set_free_ai_models([("openai", "o3")], "admin")
        await storage.add_chat_message(
            "job-cap",
            "assistant",
            "",
            username="freeuser",
            ai_provider="openai",
            ai_model="o3",
            session_id="sess-high",
            status="completed",
            thinking_level="high",
        )
        await storage.save_ai_session_source(
            "sess-high",
            "freeuser",
            "openai",
            "server",
            thinking_level="high",
            backup_models_locked=True,
        )
        runtime = main._chat_runtime
        # Re-init omitting thinking_level reuses open session; explicit mismatch raises 409.
        await runtime._check_chat_thinking_level(
            "job-cap", "freeuser", "openai", "o3", "server", None
        )
        with pytest.raises(HTTPException) as exc:
            await runtime._check_chat_thinking_level(
                "job-cap", "freeuser", "openai", "o3", "server", "low"
            )
        assert exc.value.status_code == 409

        active = await runtime.available_chat_session("job-cap", "freeuser")
        assert active is not None and active["thinking_level"] == "high"

        # Lowering cap retires open higher-effort session.
        monkeypatch.setenv("FREE_MODELS_MAX_THINKING_LEVEL", "off")
        config.clear_settings_cache()
        assert await runtime.available_chat_session("job-cap", "freeuser") is None

        # Pre-upgrade legacy session without backup_models_locked=True is retired at Start.
        await storage.add_chat_message(
            "job-legacy",
            "assistant",
            "",
            username="freeuser",
            ai_provider="openai",
            ai_model="o3",
            session_id="sess-legacy",
            status="completed",
            thinking_level="off",
        )
        await storage.save_ai_session_source(
            "sess-legacy", "freeuser", "openai", "server"
        )
        assert await runtime.available_chat_session("job-legacy", "freeuser") is None
    finally:
        config.clear_settings_cache()
        config.clear_db_settings_cache()
