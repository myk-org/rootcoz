"""Tests for admin approval of new user registrations (issue #54)."""

import asyncio
import contextlib
import os
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from rootcoz import storage
from rootcoz.config import Settings, clear_settings_cache
from tests.conftest import make_app_client, principal_state

_ADMIN_HEADERS = {
    "Authorization": "Bearer test-admin-key-16chars"  # pragma: allowlist secret
}


@pytest.fixture
def _init_db(temp_db_path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield


@contextlib.contextmanager
def _client(temp_db_path, **env_overrides: str):
    yield from make_app_client(temp_db_path, env_overrides)


@pytest.fixture
def client_approval_on(_init_db, temp_db_path):
    with _client(temp_db_path, REQUIRE_APPROVAL="true") as client:
        yield client


class TestRegistrationAndApproval:
    """Registration gating and admin approval/rejection flows."""

    def test_require_approval_defaults_true_when_unset(self, _init_db, temp_db_path):
        """Leaving REQUIRE_APPROVAL unset must default-close new registrations."""
        env = {k: v for k, v in os.environ.items() if k != "REQUIRE_APPROVAL"}
        with patch.dict(os.environ, env, clear=True):
            clear_settings_cache()
            assert Settings().require_approval is True
        clear_settings_cache()

        # Also verify the live app registers as pending when REQUIRE_APPROVAL is omitted.
        with (
            _client(temp_db_path) as client,
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("REQUIRE_APPROVAL", None)
            clear_settings_cache()
            reg = client.post("/api/auth/register", json={"username": "defaultpending"})
            assert reg.status_code == 200
            data = reg.json()
            assert data["status"] == "pending"
            resp = client.get(
                "/api/dashboard",
                headers={"Authorization": f"Bearer {data['api_key']}"},
            )
            assert resp.status_code == 403
        clear_settings_cache()

    @pytest.mark.parametrize(
        ("require_approval", "expected_status", "expected_access"),
        [("true", "pending", 403), ("false", "active", 200)],
    )
    def test_register_and_access_gate(
        self, _init_db, temp_db_path, require_approval, expected_status, expected_access
    ):
        with _client(temp_db_path, REQUIRE_APPROVAL=require_approval) as client:
            reg = client.post("/api/auth/register", json={"username": "newuser01"})
            assert reg.status_code == 200
            data = reg.json()
            assert data["status"] == expected_status
            assert data["username"] == "newuser01"
            assert "api_key" in data
            if require_approval == "true":
                assert "awaiting admin approval" in data["message"].lower()

            resp = client.get(
                "/api/dashboard",
                headers={"Authorization": f"Bearer {data['api_key']}"},
            )
            assert resp.status_code == expected_access
            if expected_access == 403:
                assert "awaiting admin approval" in resp.json()["detail"].lower()

            # Bootstrap admin always bypasses the pending gate.
            assert (
                client.get("/api/dashboard", headers=_ADMIN_HEADERS).status_code == 200
            )

    @pytest.mark.parametrize(
        ("action", "expected_status", "expected_access", "detail_needle"),
        [("approve", "active", 200, None), ("reject", "rejected", 403, "rejected")],
    )
    def test_admin_pending_list_and_decision_flows(
        self,
        client_approval_on,
        action,
        expected_status,
        expected_access,
        detail_needle,
    ):
        user = f"user_{action}"
        api_key = client_approval_on.post(
            "/api/auth/register", json={"username": user}
        ).json()["api_key"]
        client_approval_on.post("/api/auth/register", json={"username": "other_pend"})

        pending = client_approval_on.get(
            "/api/admin/users/pending", headers=_ADMIN_HEADERS
        )
        assert pending.status_code == 200
        names = [u["username"] for u in pending.json()["users"]]
        assert user in names and "other_pend" in names

        decision = client_approval_on.post(
            f"/api/admin/users/{user}/{action}", headers=_ADMIN_HEADERS
        )
        assert decision.status_code == 200
        assert decision.json()["status"] == expected_status

        access = client_approval_on.get(
            "/api/dashboard", headers={"Authorization": f"Bearer {api_key}"}
        )
        assert access.status_code == expected_access
        if detail_needle:
            assert detail_needle in access.json()["detail"].lower()

    @pytest.mark.parametrize(
        ("setup_active", "method", "path", "use_admin", "expected_statuses", "needle"),
        [
            (False, "POST", "/api/admin/users/ghostuser/approve", True, (404,), None),
            (
                True,
                "POST",
                "/api/admin/users/activeone/approve",
                True,
                (400,),
                "not pending",
            ),
            (True, "POST", "/api/admin/users/activeone/reject", True, (400,), None),
            (
                False,
                "POST",
                "/api/admin/users/someuser/approve",
                False,
                (401, 403),
                None,
            ),
            (False, "GET", "/api/admin/users/pending", False, (401, 403), None),
        ],
    )
    def test_admin_approval_errors_and_auth(
        self,
        client_approval_on,
        setup_active,
        method,
        path,
        use_admin,
        expected_statuses,
        needle,
    ):
        if setup_active:
            client_approval_on.post(
                "/api/auth/register", json={"username": "activeone"}
            )
            client_approval_on.post(
                "/api/admin/users/activeone/approve", headers=_ADMIN_HEADERS
            )
        resp = client_approval_on.request(
            method, path, headers=_ADMIN_HEADERS if use_admin else {}
        )
        assert resp.status_code in expected_statuses
        if needle:
            assert needle in resp.json()["detail"].lower()


class TestStorageFunctions:
    """Storage-level user status lifecycle and validation."""

    @pytest.mark.asyncio
    async def test_user_status_storage_lifecycle(self, initialized_db, monkeypatch):
        monkeypatch.setenv(
            "ROOTCOZ_ENCRYPTION_KEY",
            "test-encryption-key-for-hmac",  # pragma: allowlist secret
        )
        assert await storage.get_user_status("noone") is None

        # Legacy users created via create_user default to active.
        await storage.create_user("legacyuser")
        assert await storage.get_user_status("legacyuser") == "active"

        assert (
            await storage.register_user_with_status("pend01", "h1", status="pending")
            > 0
        )
        await storage.register_user_with_status("pend02", "h2", status="pending")
        await storage.register_user_with_status("active01", "h3", status="active")
        assert await storage.get_user_status("pend01") == "pending"

        pending_names = [u["username"] for u in await storage.list_pending_users()]
        assert "pend01" in pending_names and "pend02" in pending_names
        assert "active01" not in pending_names

        assert await storage.set_user_status("pend01", "active") is True
        assert await storage.get_user_status("pend01") == "active"

        with pytest.raises(ValueError, match="Invalid status"):
            await storage.set_user_status("anyone", "bogus")


class TestAdminWaitApproveMsg:
    """Tests for the ADMIN_WAIT_APPROVE_MSG feature (issue #90)."""

    @pytest.mark.parametrize("custom_msg", ["Contact @admin in Slack", ""])
    def test_pending_status_and_gate_custom_message(
        self, _init_db, temp_db_path, custom_msg
    ):
        with _client(
            temp_db_path, REQUIRE_APPROVAL="true", ADMIN_WAIT_APPROVE_MSG=custom_msg
        ) as client:
            status_resp = client.get("/api/auth/pending-status")
            assert status_resp.status_code == 200
            status_data = status_resp.json()
            assert status_data["status"] == "pending"

            api_key = client.post(
                "/api/auth/register", json={"username": "custmsguser"}
            ).json()["api_key"]
            gate_resp = client.get(
                "/api/dashboard", headers={"Authorization": f"Bearer {api_key}"}
            )
            assert gate_resp.status_code == 403
            gate_data = gate_resp.json()
            assert gate_data["status"] == "pending"

            if custom_msg:
                assert status_data["custom_message"] == custom_msg
                assert gate_data["custom_message"] == custom_msg
            else:
                assert "custom_message" not in status_data
                assert "custom_message" not in gate_data


class _StubRequest:
    """Minimal Request stand-in for driving the navbar SSE generators."""

    def __init__(self, username: str | None = None, is_admin: bool = False):
        self.state = principal_state(username=username, is_admin=is_admin)

    async def is_disconnected(self) -> bool:
        return False


def _maybe_fail(fail: dict[str, BaseException], key: str, value):
    def _side_effect(*_args):
        if key in fail:
            raise fail[key]
        return value() if callable(value) else value

    return AsyncMock(side_effect=_side_effect)


@contextlib.contextmanager
def _navbar_storage(
    pending: list[str],
    role: str = "admin",
    *,
    fail: dict[str, BaseException] | None = None,
):
    from rootcoz import main

    fail = fail if fail is not None else {}
    with (
        patch.object(main.storage, "count_active_analyses", AsyncMock(return_value=0)),
        patch.object(
            main.storage, "get_unread_mention_count", AsyncMock(return_value=0)
        ),
        patch.object(
            main.storage,
            "list_pending_users",
            _maybe_fail(fail, "count", lambda: [{"username": u} for u in pending]),
        ),
        patch.object(
            main.storage,
            "get_user_by_username",
            _maybe_fail(fail, "role", {"username": "boss", "role": role}),
        ),
        patch.object(main, "_check_allow_list"),
    ):
        yield main


@contextlib.asynccontextmanager
async def _navbar_stream(
    main, endpoint: str, *, username: str, is_admin: bool, topics: str = "navbar"
):
    request = _StubRequest(username=username, is_admin=is_admin)
    resp = (
        await main.stream_multiplexed(request, topics=topics)
        if endpoint == "multiplexed"
        else await main.stream_navbar_counts(request)
    )
    stream = resp.body_iterator
    try:
        yield stream
    finally:
        await stream.aclose()


async def _next_or_timeout(stream, timeout: float = 0.5):
    return await asyncio.wait_for(stream.__anext__(), timeout=timeout)


@contextlib.asynccontextmanager
async def _background(*coros):
    tasks = tuple(asyncio.create_task(coro) for coro in coros)
    try:
        yield tasks
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _wait_for_chunk(
    event: asyncio.Event, drain: asyncio.Task[None], timeout: float = 30
) -> None:
    """Wait for ``event``, re-raising the drain's own death instead of a timeout."""
    waiter = asyncio.create_task(event.wait())
    done, _ = await asyncio.wait(
        {waiter, drain}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
    )
    waiter.cancel()
    if drain in done:
        drain.result()
    assert event.is_set(), f"the stream produced nothing in {timeout}s"


async def _notify_every(listeners: set[asyncio.Event], interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        for event in list(listeners):
            event.set()


async def _drain_watching(
    stream, sink: list[str], watches: dict[str, asyncio.Event]
) -> None:
    while True:
        chunk = await stream.__anext__()
        sink.append(chunk)
        for needle, seen in watches.items():
            if needle in chunk:
                seen.set()


_PENDING_EVENT = {"multiplexed": "navbar:pending-count", "standalone": "pending-count"}


class TestServerStatusSseClientCount:
    """The Activity card's SSE count: one per connection, not per topic."""

    @pytest.mark.asyncio
    async def test_a_multiplexed_connection_counts_once(self):
        with _navbar_storage([]) as main:
            before = main._sse_client_count()
            async with _navbar_stream(
                main,
                "multiplexed",
                username="boss",
                is_admin=True,
                topics="navbar,dashboard,settings",
            ) as stream:
                await stream.__anext__()
                assert main._sse_client_count() == before + 1
            assert main._sse_client_count() == before


class TestNavbarPendingCountStream:
    """The navbar SSE streams carry pending-count for admins (issue #227)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("endpoint", ["multiplexed", "standalone"])
    async def test_admin_gets_initial_and_updated_pending_count(self, endpoint):
        pending = ["p1", "p2"]
        event = _PENDING_EVENT[endpoint]
        with _navbar_storage(pending) as main:
            async with _navbar_stream(
                main, endpoint, username="boss", is_admin=True
            ) as stream:
                initial = [await stream.__anext__() for _ in range(3)]
                if endpoint == "multiplexed":
                    assert initial[0].startswith("event: navbar:active-count")
                    assert initial[1].startswith("event: navbar:unread-count")
                assert initial[2] == f"event: {event}\ndata: 2\n\n"
                assert main._pending_count_listeners

                pending.remove("p2")
                main.notify_pending_count_changed()
                assert await _next_or_timeout(stream) == f"event: {event}\ndata: 1\n\n"

                pending.clear()
                main.notify_pending_count_changed()
                assert await _next_or_timeout(stream) == f"event: {event}\ndata: 0\n\n"
            assert not main._pending_count_listeners

    @pytest.mark.asyncio
    @pytest.mark.parametrize("endpoint", ["multiplexed", "standalone"])
    async def test_non_admin_never_receives_pending_count(self, endpoint):
        with _navbar_storage(["p1"]) as main:
            async with _navbar_stream(
                main, endpoint, username="bob", is_admin=False
            ) as stream:
                initial = [await stream.__anext__() for _ in range(2)]
                assert not any("pending-count" in chunk for chunk in initial)
                assert not main._pending_count_listeners
                main.notify_pending_count_changed()
                with pytest.raises((TimeoutError, StopAsyncIteration)):
                    await _next_or_timeout(stream)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("endpoint", ["multiplexed", "standalone"])
    async def test_revoked_admin_stops_receiving_counts(self, endpoint):
        """Admin rights are re-checked on every notification (#227 security)."""
        pending = ["p1", "p2"]
        event = _PENDING_EVENT[endpoint]
        with _navbar_storage(pending) as main:
            async with _navbar_stream(
                main, endpoint, username="boss", is_admin=True
            ) as stream:
                for _ in range(3):
                    await stream.__anext__()
                listener = next(iter(main._pending_count_listeners))

                with _navbar_storage(pending, role="reviewer"):
                    main.notify_pending_count_changed()
                    assert (
                        await _next_or_timeout(stream) == f"event: {event}\ndata: 0\n\n"
                    )
                assert listener not in main._pending_count_listeners
                pending.clear()
                main.notify_pending_count_changed()
                with pytest.raises((TimeoutError, StopAsyncIteration)):
                    await _next_or_timeout(stream)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("endpoint", ["multiplexed", "standalone"])
    async def test_failed_role_lookup_keeps_listener_and_recovers(self, endpoint):
        """An unverifiable role is not a revocation: emit nothing, stay retryable."""
        pending = ["p1", "p2"]
        fail: dict[str, BaseException] = {}
        event = _PENDING_EVENT[endpoint]
        with (
            _navbar_storage(pending, fail=fail) as main,
            patch.object(main, "_PENDING_RETRY_SECONDS", 0.01),
        ):
            async with _navbar_stream(
                main, endpoint, username="boss", is_admin=True
            ) as stream:
                initial = [await stream.__anext__() for _ in range(3)]
                assert initial[2] == f"event: {event}\ndata: 2\n\n"
                listener = next(iter(main._pending_count_listeners))

                pending.clear()
                fail["role"] = aiosqlite.OperationalError("database is locked")
                main.notify_pending_count_changed()
                nxt = asyncio.create_task(stream.__anext__())
                await asyncio.sleep(0.05)  # several retries, all unverifiable
                assert not nxt.done()
                assert listener in main._pending_count_listeners

                fail.clear()
                pending.append("p3")
                assert await asyncio.wait_for(nxt, 1) == f"event: {event}\ndata: 1\n\n"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("endpoint", ["multiplexed", "standalone"])
    async def test_failed_count_lookup_retries_on_its_own_deadline(self, endpoint):
        """A failed pending lookup emits no zero and retries without a new mutation (#227)."""
        pending = ["p1", "p2"]
        fail: dict[str, BaseException] = {}
        event = _PENDING_EVENT[endpoint]
        with (
            _navbar_storage(pending, fail=fail) as main,
            patch.object(main, "_PENDING_RETRY_SECONDS", 0.01),
        ):
            async with _navbar_stream(
                main, endpoint, username="boss", is_admin=True
            ) as stream:
                for _ in range(3):
                    await stream.__anext__()
                lookup = main.storage.list_pending_users
                seen = lookup.await_count

                fail["count"] = aiosqlite.OperationalError("database is locked")
                pending.clear()
                main.notify_pending_count_changed()
                async with _background(stream.__anext__()) as (nxt,):
                    async with asyncio.timeout(1.0):
                        while lookup.await_count < seen + 1:
                            await asyncio.sleep(0.001)
                    await asyncio.sleep(0.05)
                    assert not nxt.done()

                    fail.clear()
                    pending.append("p3")
                    assert (
                        await asyncio.wait_for(nxt, 2) == f"event: {event}\ndata: 1\n\n"
                    )

    @pytest.mark.asyncio
    async def test_busy_multiplexed_stream_still_retries(self):
        """Other topics firing must not postpone the pending-count retry."""
        pending = ["p1", "p2"]
        fail: dict[str, BaseException] = {}
        event = _PENDING_EVENT["multiplexed"]
        with (
            _navbar_storage(pending, fail=fail) as main,
            patch.object(main, "_PENDING_RETRY_SECONDS", 0.2),
        ):
            async with _navbar_stream(
                main,
                "multiplexed",
                username="boss",
                is_admin=True,
                topics="navbar,dashboard",
            ) as stream:
                for _ in range(3):
                    await stream.__anext__()

                fail["count"] = aiosqlite.OperationalError("database is locked")
                pending.clear()
                main.notify_pending_count_changed()
                chunks: list[str] = []
                busy, retried = asyncio.Event(), asyncio.Event()
                async with _background(
                    _drain_watching(
                        stream, chunks, {"dashboard": busy, event: retried}
                    ),
                    _notify_every(main._dashboard_listeners, 0.05),
                ) as (drain, _):
                    await _wait_for_chunk(busy, drain)
                    assert not any(": keepalive" in chunk for chunk in chunks)

                    fail.clear()
                    pending.append("p3")
                    await _wait_for_chunk(retried, drain)
                    assert f"event: {event}\ndata: 1\n\n" in chunks


class TestPendingCountBroadcast:
    """Endpoints that change the pending list broadcast a refresh (#227)."""

    @pytest.mark.parametrize(
        ("require_approval", "expected_calls"), [("true", 1), ("false", 0)]
    )
    def test_register_broadcast_behavior(
        self, _init_db, temp_db_path, require_approval, expected_calls
    ):
        from rootcoz import main

        with _client(temp_db_path, REQUIRE_APPROVAL=require_approval) as client:
            with patch.object(main, "notify_pending_count_changed") as notify:
                resp = client.post("/api/auth/register", json={"username": "bcast0"})
            assert resp.status_code == 200
            assert notify.call_count == expected_calls

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("POST", "/api/admin/users/bcast1/approve", None),
            ("POST", "/api/admin/users/bcast1/reject", None),
            ("DELETE", "/api/admin/users/bcast1", None),
            ("PUT", "/api/admin/users/bcast1/role", {"role": "admin"}),
        ],
    )
    def test_pending_mutation_broadcasts(self, client_approval_on, method, path, body):
        from rootcoz import main

        client_approval_on.post("/api/auth/register", json={"username": "bcast1"})
        with patch.object(main, "notify_pending_count_changed") as notify:
            resp = client_approval_on.request(
                method, path, json=body, headers=_ADMIN_HEADERS
            )
        assert resp.status_code == 200
        notify.assert_called_once()
