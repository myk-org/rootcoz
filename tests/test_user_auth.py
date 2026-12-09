"""Tests for user API key authentication, registration, rotation, and migrations (issue #30)."""

import asyncio
import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rootcoz import storage
from rootcoz.config import clear_settings_cache

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret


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
            "ADMIN_KEY": _ADMIN_KEY,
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


def _admin_login(client):
    resp = client.post(
        "/api/auth/login", json={"username": "admin", "api_key": _ADMIN_KEY}
    )
    assert resp.status_code == 200
    return resp.cookies


def _register_user(client, username):
    """Register a user and return (cookies, api_key)."""
    resp = client.post("/api/auth/register", json={"username": username})
    assert resp.status_code == 200, resp.text
    session = resp.cookies.get("rootcoz_session", "")
    assert session, "Registration should set rootcoz_session cookie"
    return {"rootcoz_session": session}, resp.json()["api_key"]


async def _seed_pre_sso_users(
    rows: list[tuple[str, str, str | None, str]],
) -> None:
    """Create a pre-SSO users table (no SSO tables) and insert raw rows."""
    async with storage._connect_db() as db:
        await db.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username TEXT UNIQUE NOT NULL, "
            "api_key_hash TEXT UNIQUE, "
            "role TEXT NOT NULL DEFAULT 'reviewer', "
            "status TEXT NOT NULL DEFAULT 'active', "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        await db.executemany(
            "INSERT INTO users (username, role, api_key_hash, created_at) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )
        await db.commit()


class TestUserRegistration:
    """Tests for POST /api/auth/register and username validation."""

    def test_register_new_user_session_and_punctuation(self, client):
        """Public registration returns key, no-store, valid session, and allows _, ., -."""
        resp = client.post("/api/auth/register", json={"username": "newuser"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "newuser"
        assert data["role"] == "reviewer"
        assert data["is_admin"] is False
        assert data["api_key"].startswith("rootcoz_")
        assert "message" in data
        assert resp.headers.get("cache-control") == "no-store"

        session = resp.cookies.get("rootcoz_session")
        assert session
        me = client.get("/api/auth/me", cookies={"rootcoz_session": session})
        assert me.status_code == 200
        assert me.json()["username"] == "newuser"

        # Normal single punctuation characters are accepted (issue #607).
        for username in ("alice_1", "alice.1", "alice-1"):
            r = client.post("/api/auth/register", json={"username": username})
            assert r.status_code == 200, f"failed for {username}: {r.text}"

    @pytest.mark.parametrize(
        ("payload", "expected_substr"),
        [
            ({"username": "admin"}, "reserved"),
            ({"username": "re-analyze"}, "system tag"),
            ({"username": "a"}, "invalid username"),
            ({"username": ""}, "required"),
            ({}, ""),
            ({"username": "alice..1"}, "consecutive dots"),
        ],
    )
    def test_register_rejects_invalid_usernames(self, client, payload, expected_substr):
        resp = client.post("/api/auth/register", json=payload)
        assert resp.status_code == 400
        if expected_substr:
            assert expected_substr in resp.json()["detail"].lower()

        # Issue #607: consecutive dots are also rejected on admin user creation.
        if payload.get("username") == "alice..1":
            admin_cookies = _admin_login(client)
            admin_resp = client.post(
                "/api/admin/users/create",
                json={"username": "alice..1", "role": "reviewer"},
                cookies=admin_cookies,
            )
            assert admin_resp.status_code == 400
            assert "consecutive dots" in admin_resp.json()["detail"].lower()

    def test_register_keyless_anti_takeover_and_anti_enumeration(
        self, client, temp_db_path
    ):
        """Keyless rows cannot be claimed via register, match keyed refusals, and recover via rotate."""
        assert (
            client.post(
                "/api/auth/register", json={"username": "keyedname"}
            ).status_code
            == 200
        )
        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(storage.track_user("legacyuser"))
            asyncio.run(storage.create_keyless_user("keylessname", created_via="proxy"))

        # Legacy tracked keyless row cannot be claimed and stays keyless.
        legacy = client.post("/api/auth/register", json={"username": "legacyuser"})
        assert legacy.status_code == 400
        assert legacy.json()["detail"] == storage._REGISTRATION_NAME_TAKEN.format(
            username="legacyuser"
        )
        with patch.object(storage, "DB_PATH", temp_db_path):
            assert asyncio.run(storage.user_has_key("legacyuser")) is False

        # Keyed duplicate and proxy keyless row get identical refusal text (anti-enumeration).
        keyed = client.post("/api/auth/register", json={"username": "keyedname"})
        keyless = client.post("/api/auth/register", json={"username": "keylessname"})
        assert keyed.status_code == keyless.status_code == 400
        assert "already exists" in keyed.json()["detail"].lower()
        assert keyed.json()["detail"] == keyless.json()["detail"].replace(
            "keylessname", "keyedname"
        )

        # Audited key rotation restores API-key login for the keyless account.
        with patch.object(storage, "DB_PATH", temp_db_path):
            raw_key = asyncio.run(storage.rotate_user_key("keylessname"))
        login = client.post(
            "/api/auth/login", json={"username": "keylessname", "api_key": raw_key}
        )
        assert login.status_code == 200


class TestUserLoginAndNeedsKey:
    """Tests for user API-key login, Bearer auth, and /api/auth/needs-key."""

    def test_user_login_and_bearer_auth(self, client):
        _, api_key = _register_user(client, "loginuser")

        ok = client.post(
            "/api/auth/login", json={"username": "loginuser", "api_key": api_key}
        )
        assert ok.status_code == 200
        data = ok.json()
        assert data["username"] == "loginuser"
        assert data["is_admin"] is False
        assert data["role"] == "reviewer"
        assert "rootcoz_session" in ok.cookies

        bad = client.post(
            "/api/auth/login",
            json={
                "username": "loginuser",
                "api_key": "wrong-key-value",  # pragma: allowlist secret
            },
        )
        assert bad.status_code == 401

        me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {api_key}"})
        assert me.status_code == 200
        assert me.json()["username"] == "loginuser"
        assert me.json()["is_admin"] is False

    def test_needs_key_unauthenticated_and_authenticated(self, client):
        anon = client.get("/api/auth/needs-key")
        assert anon.status_code == 200
        assert anon.json() == {"needs_key": True, "username": ""}

        cookies, _ = _register_user(client, "haskey")
        authed = client.get("/api/auth/needs-key", cookies=cookies)
        assert authed.status_code == 200
        assert authed.json() == {"needs_key": False, "username": "haskey"}


class TestAuthEnforcement:
    """Tests that API endpoints require authentication while public routes stay reachable."""

    @pytest.mark.parametrize(
        ("mode", "expected_status"),
        [
            ("none", 401),
            ("cookie_only", 401),
            ("session", 200),
            ("user_bearer", 200),
            ("admin_bearer", 200),
        ],
    )
    def test_dashboard_auth_enforcement(self, client, mode, expected_status):
        headers = {}
        cookies = {}
        if mode == "cookie_only":
            cookies = {"rootcoz_username": "someone"}
        elif mode == "session":
            cookies, _ = _register_user(client, "dashuser")
        elif mode == "user_bearer":
            _, api_key = _register_user(client, "bearerdash")
            headers = {"Authorization": f"Bearer {api_key}"}
        elif mode == "admin_bearer":
            headers = {"Authorization": f"Bearer {_ADMIN_KEY}"}

        client.cookies.clear()
        resp = client.get("/api/dashboard", headers=headers, cookies=cookies)
        assert resp.status_code == expected_status
        if mode == "none":
            assert "Authentication required" in resp.json()["detail"]

    def test_public_paths_accessible(self, client):
        """Public paths work without auth; /health must strictly return 200."""
        assert client.get("/health").status_code == 200
        assert client.get("/api/health").status_code in (200, 503)
        for path in ("/openapi.json", "/docs", "/redoc"):
            assert client.get(path).status_code == 200, path
        for path in ("/docs/", "/redoc/"):
            resp = client.get(path)
            assert resp.status_code != 401 and resp.status_code < 500, path
        assert client.get("/api/auth/login").status_code in (200, 404, 405)

    def test_html_redirect_without_auth(self, client):
        resp = client.get(
            "/some-page", headers={"accept": "text/html"}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login"


class TestKeyRotation:
    """Tests for admin and self-service API key rotation."""

    def test_admin_rotate_user_key_invalidates_old_key_and_session(self, client):
        old_cookies, old_key = _register_user(client, "rotateworker")
        client.cookies.clear()
        assert client.get("/api/auth/me", cookies=old_cookies).status_code == 200

        resp = client.post(
            "/api/admin/users/rotateworker/rotate-key",
            headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "rotateworker"
        new_key = data["new_api_key"]
        assert new_key != old_key

        client.cookies.clear()
        me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {new_key}"})
        assert me.status_code == 200
        assert me.json()["username"] == "rotateworker"
        assert (
            client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {old_key}"}
            ).status_code
            == 401
        )
        assert client.get("/api/auth/me", cookies=old_cookies).status_code == 401

    @pytest.mark.parametrize(
        ("as_admin", "target", "expected_status"),
        [
            (True, "nonexistent", 404),
            (False, "nonadmin", 403),
        ],
    )
    def test_admin_rotate_key_errors(self, client, as_admin, target, expected_status):
        cookies = (
            _admin_login(client) if as_admin else _register_user(client, "nonadmin")[0]
        )
        resp = client.post(f"/api/admin/users/{target}/rotate-key", cookies=cookies)
        assert resp.status_code == expected_status

    def test_self_service_key_rotation_lifecycle_and_guards(self, client):
        old_cookies, old_key = _register_user(client, "rotateself")

        # Unauthenticated rejected
        client.cookies.clear()
        assert (
            client.post(
                "/api/auth/rotate-key", headers={"Authorization": ""}
            ).status_code
            == 401
        )

        # Bootstrap admin blocked
        admin_resp = client.post(
            "/api/auth/rotate-key", headers={"Authorization": f"Bearer {_ADMIN_KEY}"}
        )
        assert admin_resp.status_code == 400
        assert "admin" in admin_resp.json()["detail"].lower()

        # Regular user rotates own key: gets new key + session + no-store; old creds invalid
        rotate = client.post("/api/auth/rotate-key", cookies=old_cookies)
        assert rotate.status_code == 200
        data = rotate.json()
        assert data["username"] == "rotateself"
        assert data["new_api_key"] != old_key
        assert "rootcoz_session" in rotate.cookies
        assert rotate.headers.get("cache-control") == "no-store"

        client.cookies.clear()
        assert client.get("/api/auth/me", cookies=old_cookies).status_code == 401
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "rotateself", "api_key": old_key},
            ).status_code
            == 401
        )


class TestStorageUsers:
    """Direct storage tests for user creation, rotation, tracking, and keyless safety."""

    def test_storage_create_rotate_and_track_user(self, _init_db, temp_db_path):
        async def run():
            username, old_key = await storage.create_user("testcreate")
            assert username == "testcreate"
            assert old_key.startswith("rootcoz_")
            assert await storage.user_has_key("testcreate") is True

            user = await storage.get_user_by_key(old_key)
            assert user is not None and user["role"] == "reviewer"

            new_key = await storage.rotate_user_key("testcreate")
            assert new_key.startswith("rootcoz_") and new_key != old_key
            assert await storage.get_user_by_key(old_key) is None
            assert (await storage.get_user_by_key(new_key))["username"] == "testcreate"

            with pytest.raises(ValueError, match="not found"):
                await storage.rotate_user_key("nonexistent")

            await storage.track_user("nokey")
            assert await storage.user_has_key("nokey") is False
            assert await storage.user_has_key("ghost") is False

            # System tag names are ignored by track_user
            await storage.track_user("re-analyze")
            assert await storage.get_user_by_username("re-analyze") is None

        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(run())

    @pytest.mark.parametrize(
        ("username", "setup", "match"),
        [
            ("admin", None, "reserved"),
            ("a", None, "Invalid username"),
            ("duptest", "keyed", "already exists"),
            ("tracked_no_key", "tracked", "already exists"),
        ],
    )
    def test_storage_create_user_rejections(
        self, _init_db, temp_db_path, username, setup, match
    ):
        async def run():
            if setup == "keyed":
                await storage.create_user(username)
            elif setup == "tracked":
                await storage.track_user(username)
                assert not await storage.user_has_key(username)

            with pytest.raises(ValueError, match=match):
                await storage.create_user(username)

            if setup == "tracked":
                assert not await storage.user_has_key(username)

        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(run())


class TestCaseInsensitiveUsernames:
    """Tests for case-insensitive username uniqueness and pre-SSO upgrade migration (#125)."""

    def test_case_insensitive_normalization_and_lookup(self, client, temp_db_path):
        reg = client.post("/api/auth/register", json={"username": "Alice"})
        assert reg.status_code == 200
        assert reg.json()["username"] == "alice"
        api_key = reg.json()["api_key"]

        dup = client.post("/api/auth/register", json={"username": "ALICE"})
        assert dup.status_code == 400
        assert "already exists" in dup.json()["detail"].lower()

        login = client.post(
            "/api/auth/login", json={"username": "AlIcE", "api_key": api_key}
        )
        assert login.status_code == 200
        assert login.json()["username"] == "alice"

        async def check_storage():
            await storage.track_user("BobSmith")
            assert (await storage.get_user_by_username("bobsmith"))[
                "username"
            ] == "bobsmith"
            assert (await storage.get_user_by_username("BOBSMITH"))[
                "username"
            ] == "bobsmith"
            admin_name, _ = await storage.create_admin_user("DaveAdmin")
            assert admin_name == "daveadmin"
            assert (await storage.get_user_by_username("daveadmin"))["role"] == "admin"

        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(check_storage())

    @pytest.mark.parametrize(
        ("rows", "expected_username", "expected_role", "expected_key_hash"),
        [
            pytest.param(
                [
                    ("Frank", "operator", None, "2024-01-01 00:00:00"),
                    ("FRANK", "admin", None, "2024-06-01 00:00:00"),
                ],
                "frank",
                "admin",
                None,
                id="preserves-highest-role",
            ),
            pytest.param(
                [
                    ("Heidi", "operator", None, "2024-01-01 00:00:00"),
                    ("HEIDI", "reviewer", None, "2024-06-01 00:00:00"),
                ],
                "heidi",
                "operator",
                None,
                id="pre-sso-tables-created-before-merge",
            ),
            pytest.param(
                [
                    ("Grace", "reviewer", None, "2024-01-01 00:00:00"),
                    (
                        "GRACE",
                        "reviewer",
                        "hash_from_dup",
                        "2024-06-01 00:00:00",
                    ),  # pragma: allowlist secret
                ],
                "grace",
                "reviewer",
                "hash_from_dup",  # pragma: allowlist secret
                id="preserves-api-key-from-duplicate",
            ),
        ],
    )
    def test_pre_sso_upgrade_migration_merges_case_variants(
        self, temp_db_path, rows, expected_username, expected_role, expected_key_hash
    ):
        """init_db creates SSO tables BEFORE merging case-variant rows and preserves role & key."""
        sso_tables = {"user_identities", "sso_device_codes", "sso_link_tickets"}

        async def table_names() -> set[str]:
            async with storage._connect_db() as db:
                cursor = await db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
                return {dict(r)["name"] for r in await cursor.fetchall()}

        async def run():
            await _seed_pre_sso_users(rows)
            # No SSO table exists yet — merge only succeeds if init_db creates them first.
            assert not (sso_tables & await table_names())

            await storage.init_db()

            assert sso_tables <= await table_names()
            async with storage._connect_db() as db:
                cursor = await db.execute(
                    "SELECT username, role, api_key_hash FROM users "
                    "WHERE lower(username) = ?",
                    (expected_username,),
                )
                merged = [dict(r) for r in await cursor.fetchall()]
            assert len(merged) == 1
            assert merged[0] == {
                "username": expected_username,
                "role": expected_role,
                "api_key_hash": expected_key_hash,
            }

        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(run())
